# Author: xhangge
"""workspace —— 并发 agent 的工作区隔离（git worktree）。

每个并发步骤在 repo 同级的隐藏目录 .snowcat_worktrees/ 下拿到一个独立 worktree
和独立分支 snowcat/<task>/<step>，互不踩文件；最后由 XhanggeIntegrator 统一合并。

安全约定：
- 所有 git 调用都用参数数组（不经过 shell），用户输入不会被当成命令解析；
- 设置 GIT_TERMINAL_PROMPT=0，git 想要交互式输入密码时直接失败而不是卡死；
- 每次调用都有超时；任何失败都返回结果对象/None，不抛异常。
"""
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import NamedTuple

_log = logging.getLogger("agent_safety")

XHANGGE_WORKTREE_DIRNAME = ".snowcat_worktrees"
XHANGGE_BRANCH_PREFIX = "snowcat"
XHANGGE_GIT_TIMEOUT = 60
# 仓库没配置身份时，初始化提交用的兜底身份（只通过 -c 传入，不改任何 git 配置）
XHANGGE_FALLBACK_IDENTITY = ("snowcat", "snowcat@localhost")


class XhanggeGitResult(NamedTuple):
    """一次 git 调用的结果。code=-1 表示没跑起来（找不到 git / 超时）。"""
    code: int
    out: str
    err: str

    @property
    def ok(self):
        return self.code == 0


def xhangge_git_env():
    """git 子进程环境：禁止终端交互式提示。"""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def xhangge_ref_part(text):
    """把任意 task/step 名转成合法的 git 引用片段（防注入、防非法 ref）。"""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text))
    s = re.sub(r"\.{2,}", ".", s).strip(".-")
    if s.endswith(".lock"):
        s = s[:-5]
    return s or "x"


class XhanggeWorkspaceManager:
    """管理 repo_dir 对应仓库的 worktree。"""

    def __init__(self, repo_dir, git_identity=None, timeout=XHANGGE_GIT_TIMEOUT, git_bin="git"):
        self.repo_dir = Path(os.path.realpath(os.fspath(repo_dir)))
        self.git_identity = tuple(git_identity) if git_identity else None
        self.timeout = timeout
        self.git_bin = git_bin
        self.last_error = ""
        # 同一进程内串行化 worktree 增删：并发 git worktree add 会争抢 .git 里的锁文件
        self._wt_lock = threading.Lock()

    # ---------------- git 调用 ----------------
    def git(self, *args, cwd=None, timeout=None, identity=None):
        """以参数数组调用 git，返回 XhanggeGitResult，永不抛异常。"""
        ident = identity or self.git_identity
        cmd = [self.git_bin]
        if ident:
            cmd += ["-c", f"user.name={ident[0]}", "-c", f"user.email={ident[1]}"]
        cmd += [str(a) for a in args]
        try:
            p = subprocess.run(cmd, cwd=str(cwd or self.repo_dir), env=xhangge_git_env(),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=timeout or self.timeout)
            res = XhanggeGitResult(p.returncode, p.stdout.strip(), p.stderr.strip())
        except subprocess.TimeoutExpired:
            res = XhanggeGitResult(-1, "", f"git 超时: {' '.join(cmd[1:4])}")
        except (OSError, ValueError) as exc:
            res = XhanggeGitResult(-1, "", f"git 无法运行: {exc}")
        if not res.ok:
            self.last_error = res.err or res.out
        return res

    def is_git_repo(self):
        """repo_dir 本身是否就是一个 git 工作区的顶层。

        只在外层仓库的子目录里时不算：否则后续的提交、合并会作用到外层仓库上。
        """
        if not self.repo_dir.is_dir():
            return False
        r = self.git("rev-parse", "--is-inside-work-tree")
        if not (r.ok and r.out == "true"):
            return False
        top = self.git("rev-parse", "--show-toplevel")
        return top.ok and os.path.realpath(top.out) == os.path.realpath(str(self.repo_dir))

    def repo_root(self):
        """仓库顶层目录（解析符号链接后的真实路径）。"""
        r = self.git("rev-parse", "--show-toplevel")
        return Path(os.path.realpath(r.out)) if r.ok and r.out else self.repo_dir

    def has_commits(self):
        return self.git("rev-parse", "--verify", "--quiet", "HEAD^{commit}").ok

    def resolve_rev(self, rev="HEAD"):
        """把分支名/HEAD 解析成提交 sha，失败返回 None。"""
        if not rev or str(rev).startswith("-"):   # 防止被当成 git 选项
            return None
        r = self.git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
        return r.out if r.ok and r.out else None

    def commit_identity(self):
        """提交用身份：显式传入 > 仓库/全局已有配置 > 兜底身份。"""
        if self.git_identity:
            return self.git_identity
        has_email = self.git("config", "user.email").ok
        has_name = self.git("config", "user.name").ok
        return None if (has_email and has_name) else XHANGGE_FALLBACK_IDENTITY

    # ---------------- 仓库准备 ----------------
    def ensure_repo(self, ask_human=None):
        """确保 repo_dir 是有提交的 git 仓库。

        非仓库（或空仓库）时先问用户：同意才 git init + 首次提交；
        不同意 / 没人可问 / 初始化失败都返回 False，调用方应退回串行执行。
        """
        try:
            if self.is_git_repo() and self.has_commits():
                return True
            if not self.repo_dir.is_dir() or ask_human is None:
                return False
            question = (f"目录 {self.repo_dir} 还不是有提交记录的 git 仓库。并发执行需要用 git worktree "
                        "隔离各 agent 的改动，是否初始化为 git 仓库并把现有文件做一次首次提交？"
                        "会先写一份忽略 .env、密钥、虚拟环境等文件的 .gitignore（已有则不改），"
                        "但请确认目录里没有其他不该提交的敏感文件。（不同意将改为串行执行）")
            try:
                if not ask_human(question):
                    return False
            except Exception as exc:  # noqa: BLE001
                _log.warning("ensure_repo 询问用户失败: %s", exc)
                return False
            if not self.is_git_repo() and not self.git("init").ok:
                return False
            self._ensure_default_gitignore()
            if not self.git("add", "-A").ok:
                return False
            return self.git("commit", "--allow-empty", "-q", "-m", "snowcat: 初始化仓库",
                            identity=self.commit_identity()).ok
        except Exception as exc:  # noqa: BLE001 —— 兜底，绝不让调用方崩溃
            self.last_error = str(exc)
            return False

    def _ensure_default_gitignore(self):
        """首次提交前补一份默认忽略规则，避免把密钥、环境文件提交进仓库。"""
        path = self.repo_dir / ".gitignore"
        if path.exists():
            return
        path.write_text(
            "# snowcat 初始化仓库时生成：不提交密钥、环境与构建产物\n"
            ".env\n.env.*\n*.pem\n*.key\nid_rsa*\n*.p12\ncredentials*.json\n"
            ".venv/\nvenv/\nnode_modules/\n__pycache__/\n*.pyc\n.DS_Store\n"
            "build/\ndist/\n.snowcat_context/\n",
            encoding="utf-8",
        )

    # ---------------- worktree ----------------
    def worktree_root(self):
        """repo 同级的隐藏目录 .snowcat_worktrees/。"""
        return self.repo_root().parent / XHANGGE_WORKTREE_DIRNAME

    def branch_name(self, task_id, step_id):
        return f"{XHANGGE_BRANCH_PREFIX}/{xhangge_ref_part(task_id)}/{xhangge_ref_part(step_id)}"

    def _worktree_of(self, branch):
        """查找某分支已挂载的 worktree 路径。"""
        r = self.git("worktree", "list", "--porcelain")
        if not r.ok:
            return None
        path = None
        for line in r.out.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):]
            elif line == f"branch refs/heads/{branch}" and path:
                return path
        return None

    def create_worktree(self, task_id, step_id, base_rev=None):
        """创建隔离 worktree，返回 (path, branch, base_sha)；失败返回 None（原因见 last_error）。

        同名分支已存在（例如接管了上一代次的步骤）时复用该分支继续干活。
        """
        with self._wt_lock:
            return self._create_worktree(task_id, step_id, base_rev)

    def _create_worktree(self, task_id, step_id, base_rev):
        try:
            if not self.is_git_repo():
                self.last_error = "不是 git 仓库"
                return None
            base_sha = self.resolve_rev(base_rev or "HEAD")
            if base_sha is None:
                self.last_error = f"无法解析基线版本: {base_rev or 'HEAD'}"
                return None
            root = self.repo_root()
            branch = self.branch_name(task_id, step_id)
            path = self.worktree_root() / (f"{xhangge_ref_part(root.name)}__"
                                           f"{xhangge_ref_part(task_id)}__{xhangge_ref_part(step_id)}")
            path.parent.mkdir(parents=True, exist_ok=True)
            if self.resolve_rev(f"refs/heads/{branch}") is not None:
                existing = self._worktree_of(branch)
                if existing:
                    mb = self.git("merge-base", branch, base_sha)
                    return existing, branch, (mb.out if mb.ok else base_sha)
                self.git("worktree", "prune")
                r = self.git("worktree", "add", str(path), branch)
            else:
                r = self.git("worktree", "add", "-b", branch, str(path), base_sha)
            if not r.ok:
                return None
            return str(path), branch, base_sha
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return None

    def remove_worktree(self, path, branch, delete_branch=True):
        """移除 worktree（--force：未提交改动会被丢弃），可选删除分支。全部成功返回 True。"""
        with self._wt_lock:
            return self._remove_worktree(path, branch, delete_branch)

    def _remove_worktree(self, path, branch, delete_branch):
        try:
            ok = True
            if path and Path(path).exists():
                ok = self.git("worktree", "remove", "--force", str(path)).ok and ok
            self.git("worktree", "prune")
            if delete_branch and branch and not str(branch).startswith("-"):
                if self.resolve_rev(f"refs/heads/{branch}") is not None:
                    ok = self.git("branch", "-D", branch).ok and ok
            return ok
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return False
