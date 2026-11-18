# Author: xhangge
"""integrator —— 把各 agent worktree 分支按依赖顺序合回主工作区。

- 逐个 `git merge --no-ff`，每个分支留一个合并提交，方便事后定位/回退；
- 冲突时立即 `git merge --abort` 恢复干净状态，再问 on_conflict(branch, files)
  返回 'skip'（跳过该分支继续）或 'stop'（停止集成），默认 'stop'；
- 全部处理完后若给了 verify_cmd（参数数组）就跑一次验收；
- 同一时间只允许一个集成者：进程内按仓库加锁 + 跨进程 flock（.git 目录下的锁文件）。
验收失败不会自动回滚，报告里的 head_before 可供调用方 `git reset` 决策。
"""
import logging
import os
import subprocess
import threading
from pathlib import Path

from .workspace import xhangge_git_env

try:
    import fcntl  # macOS / Linux 才有；Windows 上只用进程内锁
except ImportError:  # pragma: no cover
    fcntl = None

_log = logging.getLogger("agent_safety")

XHANGGE_VERIFY_TIMEOUT = 600
XHANGGE_OUTPUT_LIMIT = 8000

_XHANGGE_REPO_LOCKS = {}
_XHANGGE_REPO_LOCKS_GUARD = threading.Lock()


def _xhangge_repo_lock(key):
    """同一仓库共用一把进程内锁。"""
    with _XHANGGE_REPO_LOCKS_GUARD:
        return _XHANGGE_REPO_LOCKS.setdefault(key, threading.Lock())


class XhanggeIntegrator:
    """集成者：串行合并分支 + 验收。"""

    def __init__(self, repo_dir, workspace_manager, verify_timeout=XHANGGE_VERIFY_TIMEOUT):
        self.wm = workspace_manager
        self.repo_dir = Path(os.path.realpath(os.fspath(repo_dir)))
        self.verify_timeout = verify_timeout

    # ---------------- 单例保证 ----------------
    def _lock_file_path(self):
        r = self.wm.git("rev-parse", "--git-common-dir", cwd=self.repo_dir)
        if not r.ok or not r.out:
            return None
        common = Path(r.out)
        if not common.is_absolute():
            common = self.repo_dir / common
        return common / "snowcat-integrator.lock"

    def _try_lock(self):
        """拿锁成功返回 (进程锁, 文件描述符或 None)；已有集成者在跑返回 None。"""
        plock = _xhangge_repo_lock(str(self.repo_dir))
        if not plock.acquire(blocking=False):
            return None
        fd = None
        lock_path = self._lock_file_path()
        if fcntl is not None and lock_path is not None:
            try:
                fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if fd is not None:
                    os.close(fd)
                plock.release()
                return None
        return plock, fd

    @staticmethod
    def _unlock(handle):
        plock, fd = handle
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        plock.release()

    # ---------------- 主流程 ----------------
    def integrate(self, branches_in_order, verify_cmd=None, on_conflict=None):
        """按顺序合并分支，返回报告 dict。

        报告字段：merged / conflicts([{branch, files, error}]) / skipped / stopped /
        verify_ok(None 表示没跑) / output / errors / head_before / busy。
        """
        report = {"merged": [], "conflicts": [], "skipped": [], "stopped": False,
                  "verify_ok": None, "output": "", "errors": [], "head_before": None,
                  "busy": False}
        handle = self._try_lock()
        if handle is None:
            report["busy"] = True
            report["errors"].append("已有集成者在运行，本次未执行")
            return report
        try:
            self._integrate(list(branches_in_order or []), verify_cmd, on_conflict, report)
        except Exception as exc:  # noqa: BLE001 —— 集成失败写进报告，不让调用方崩
            _log.warning("集成异常: %s", exc)
            report["errors"].append(f"集成异常: {exc}")
        finally:
            self._unlock(handle)
        return report

    def _git(self, *args, **kw):
        return self.wm.git(*args, cwd=self.repo_dir, **kw)

    def _integrate(self, branches, verify_cmd, on_conflict, report):
        if not self.wm.is_git_repo():
            report["errors"].append("不是 git 仓库")
            return
        dirty = self._git("status", "--porcelain", "--untracked-files=no")
        if not dirty.ok or dirty.out:
            report["errors"].append("主工作区有未提交的改动，拒绝集成")
            return
        report["head_before"] = self.wm.resolve_rev("HEAD")
        identity = self.wm.commit_identity()
        for branch in branches:
            if self.wm.resolve_rev(f"refs/heads/{branch}") is None:
                report["errors"].append(f"分支不存在: {branch}")
                report["skipped"].append(branch)
                continue
            r = self._git("merge", "--no-ff", "--no-edit", "-m",
                          f"snowcat: 集成 {branch}", branch, identity=identity)
            if r.ok:
                report["merged"].append(branch)
                continue
            files = self._conflict_files()
            self._abort_merge()
            report["conflicts"].append({"branch": branch, "files": files,
                                        "error": (r.err or r.out)[-500:]})
            if self._decide(on_conflict, branch, files) == "skip":
                report["skipped"].append(branch)
                continue
            report["stopped"] = True
            break
        if verify_cmd is not None and not report["stopped"]:
            report["verify_ok"], report["output"] = self._run_verify(verify_cmd)

    def _conflict_files(self):
        r = self._git("diff", "--name-only", "--diff-filter=U")
        return [ln for ln in r.out.splitlines() if ln.strip()] if r.ok else []

    def _abort_merge(self):
        """有进行中的合并才 abort，恢复到合并前的干净状态。"""
        if self._git("rev-parse", "-q", "--verify", "MERGE_HEAD").ok:
            if not self._git("merge", "--abort").ok:
                self._git("reset", "--merge")

    @staticmethod
    def _decide(on_conflict, branch, files):
        """冲突处理决策：只认 'skip'，其余（含回调异常、没给回调）一律 'stop'。"""
        if on_conflict is None:
            return "stop"
        try:
            decision = on_conflict(branch, list(files))
        except Exception as exc:  # noqa: BLE001
            _log.warning("on_conflict 回调异常，按 stop 处理: %s", exc)
            return "stop"
        return "skip" if decision == "skip" else "stop"

    def _run_verify(self, verify_cmd):
        """运行验收命令（必须是参数数组，不走 shell），返回 (是否通过, 输出尾部)。"""
        if isinstance(verify_cmd, (str, bytes)) or not verify_cmd:
            return False, "verify_cmd 必须是非空参数数组（list/tuple），出于安全不接受 shell 字符串"
        try:
            p = subprocess.run([str(a) for a in verify_cmd], cwd=str(self.repo_dir),
                               env=xhangge_git_env(), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=self.verify_timeout)
        except subprocess.TimeoutExpired:
            return False, f"验收超时（{self.verify_timeout} 秒）"
        except (OSError, ValueError) as exc:
            return False, f"验收命令无法运行: {exc}"
        output = (p.stdout or "") + (p.stderr or "")
        return p.returncode == 0, output[-XHANGGE_OUTPUT_LIMIT:]
