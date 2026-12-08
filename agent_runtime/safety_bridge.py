# Author: xhangge
"""safety_bridge：max 档并发安全接入（agent_safety 包）。

- xhangge_make_safety：只在 max 档创建安全协调器（导入失败返回 None）；
- xhangge_run_step_safely：一个步骤在"租约 + 心跳 + 检查点 + fencing 提交"中执行；
- xhangge_parallel_code_changes：coding 领域并行改代码时，每步一个 git worktree，
  最后按依赖顺序集成合并（可选验收命令、冲突交给用户决定）；
- xhangge_idempotent_tool_call：带副作用的工具（写文件/跑命令）按 op_id 幂等执行。

协调器的方法都是同步的（SQLite），会阻塞的部分（等待租约、git 操作）放到线程里跑；
需要在线程里问用户时，用 run_coroutine_threadsafe 把 ctx.ask 投回事件循环。
"""

import asyncio
import hashlib
import json
import os
import shlex
import subprocess
import time
from pathlib import Path

from agent_runtime.planning import (
    xhangge_effective_tier,
    xhangge_import,
    xhangge_report,
    xhangge_topological_layers,
)

# 拿不到租约时：轮询间隔 / 最长等待（秒）。测试里可以改小。
XHANGGE_LEASE_POLL_SECONDS = 2.0
XHANGGE_LEASE_WAIT_LIMIT = 600.0
# 线程里等待用户确认的最长时间
XHANGGE_ASK_TIMEOUT = 900.0

# 各类步骤的预计耗时（秒），决定心跳间隔与租期
_XHANGGE_EXPECTED_SECONDS = {
    "coding": 300, "research": 240, "writing": 180, "academic": 180,
    "tutor": 120, "general": 120, "reviewer": 90, "integrator": 120,
}

_XHANGGE_SAFETY_MODULES = ("agent_safety.coordinator", "agent_safety",
                           "agent_safety.workspace", "agent_safety.integrator",
                           "agent_safety.idempotency")


def _xhangge_find(name):
    """在 agent_safety 的几个可能模块里找某个类/函数。"""
    for mod_name in _XHANGGE_SAFETY_MODULES:
        mod = xhangge_import(mod_name)
        obj = getattr(mod, name, None) if mod is not None else None
        if obj is not None:
            return obj
    return None


def xhangge_make_safety(ctx):
    """创建安全协调器：仅 max 档；导入或初始化失败返回 None。"""
    if xhangge_effective_tier(ctx) != "max":
        return None
    try:
        cls = _xhangge_find("XhanggeSafetyCoordinator")
        if cls is None:
            return None
        # 重试上限放宽到 5：梯度 retry → 换工具 → 换 agent → 拆任务 → 降级/人工 都能走到
        policy = None
        policy_cls = _xhangge_find("XhanggeRetryPolicy")
        if policy_cls is not None:
            try:
                policy = policy_cls(max_attempts=5)
            except Exception:
                policy = None
        if policy is not None:
            try:
                return cls(db_path=None, owner_prefix="snowcat", retry_policy=policy)
            except TypeError:
                pass  # 旧版协调器不支持注入重试策略，退回默认
        return cls(db_path=None, owner_prefix="snowcat")
    except Exception as exc:
        try:
            ctx.event("error", where="safety", message=f"安全协调器初始化失败：{exc}")
        except Exception:
            pass
        return None


def xhangge_estimate_seconds(step):
    base = _XHANGGE_EXPECTED_SECONDS.get(getattr(step, "agent", "general"), 120)
    base += 30 * len(getattr(step, "tools", None) or [])
    if getattr(step, "critical", False):
        base = int(base * 1.5)
    return base


def _xhangge_lease_info(lease):
    return {"generation": getattr(lease, "generation", None),
            "owner": getattr(lease, "owner", None),
            "interval": getattr(lease, "interval", None)}


def _xhangge_unwrap_checkpoint(cp):
    """load_checkpoint 可能返回 state 或 (generation, state)。"""
    if isinstance(cp, tuple) and len(cp) == 2 and isinstance(cp[0], int):
        return cp[1]
    return cp


def _xhangge_unwrap_result(res):
    """get_result 返回 (generation, result) 或 None；result 可能是 {"text": ...}。"""
    if res is None:
        return None, None
    if isinstance(res, tuple) and len(res) == 2:
        gen, value = res
    else:
        gen, value = None, res
    if isinstance(value, dict) and "text" in value:
        value = value["text"]
    return gen, value


def xhangge_make_ask_sync(ctx, loop):
    """给同步代码（在工作线程里运行）用的人工确认：把 ctx.ask 投回事件循环等待结果。"""

    def ask_sync(label="需要你确认喵", target="", preview="", *args, **kwargs):
        # agent_safety 只传一句完整的问题：放进 target 里展示，标题用固定文案
        if not target and not preview:
            label, target = "需要你确认喵", label
        try:
            fut = asyncio.run_coroutine_threadsafe(
                ctx.ask(str(label), str(target), str(preview)), loop)
            return bool(fut.result(timeout=XHANGGE_ASK_TIMEOUT))
        except Exception:
            return False

    return ask_sync


# ============================================================
# 单步安全执行：租约 / 心跳 / 检查点 / fencing
# ============================================================
async def _xhangge_acquire_with_wait(ctx, coord, task_id, step_id, expected):
    """获取租约；被他人持有时等待到过期后接管。

    返回 ("lease", lease) / ("result", 他人已提交的结果) / ("none", None)（超时或出错）。
    """
    deadline = time.monotonic() + XHANGGE_LEASE_WAIT_LIMIT
    waiting_reported = False
    while True:
        try:
            lease = coord.acquire(task_id, step_id, expected, owner=None)
        except Exception as exc:
            ctx.event("lease", action="acquire_error", step_id=step_id, message=str(exc)[:300])
            return "none", None
        if lease is not None:
            return "lease", lease
        try:
            _, value = _xhangge_unwrap_result(coord.get_result(task_id, step_id))
        except Exception:
            value = None
        if value is not None:
            ctx.event("lease", action="reuse_result", step_id=step_id, reason="等待期间他人已提交")
            return "result", str(value)
        if not waiting_reported:
            waiting_reported = True
            ctx.event("lease", action="wait", step_id=step_id)
            xhangge_report(ctx, "command", f"{step_id} 正被另一个执行者占用，等它的租约过期后接管喵")
        if time.monotonic() >= deadline:
            ctx.event("lease", action="wait_timeout", step_id=step_id)
            return "none", None
        await asyncio.sleep(XHANGGE_LEASE_POLL_SECONDS)


async def xhangge_run_step_safely(ctx, step, coro_factory):
    """在租约保护下执行一步，返回结果文本。

    顺序：复用已提交结果 → 获取租约（必要时等待接管）→ 启动心跳 →
    复用检查点 / 执行 → 存检查点 → fencing 提交（被拒则采用新代次结果）→ 释放。
    """
    coord = getattr(ctx, "safety", None)
    if coord is None:
        return await coro_factory()
    task_id = str(ctx.run_id)
    sid = step.step_id
    try:
        _, value = _xhangge_unwrap_result(coord.get_result(task_id, sid))
    except Exception:
        value = None
    if value is not None:
        ctx.event("lease", action="reuse_result", step_id=sid)
        xhangge_report(ctx, "note", f"{sid} 之前已经完成过，直接复用结果喵")
        return str(value)

    kind, got = await _xhangge_acquire_with_wait(ctx, coord, task_id, sid,
                                                 xhangge_estimate_seconds(step))
    if kind == "result":
        return got
    if kind == "none":
        # 等到超时仍拿不到租约：不擅自无保护执行（可能与另一执行者重复），请用户决定
        ctx.event("lease", action="wait_timeout_ask", step_id=sid)
        if not await ctx.ask(
            "⏳ 步骤一直被占用",
            f"{sid}：等了很久仍拿不到执行租约喵",
            "另一个执行者可能卡住了。继续执行可能重复做同一件事；不同意则跳过这一步。",
        ):
            raise RuntimeError(f"{sid} 拿不到执行租约，用户选择不无保护执行")
        ctx.event("lease", action="degraded", step_id=sid, reason="用户同意无租约执行")
        return await coro_factory()
    lease = got
    ctx.event("lease", action="acquired", step_id=sid,
              takeover=bool(getattr(lease, "takeover", False)), **_xhangge_lease_info(lease))

    def on_lost(*args, **kwargs):
        # 不立即重试：只标记疑似断连，提交时 fencing 会决定结果归属
        ctx.event("lease", action="lost", step_id=sid, **_xhangge_lease_info(lease))
        step.error = "疑似断连：租约心跳丢失"

    heartbeat = None
    try:
        heartbeat = coord.start_heartbeat(lease, on_lost)
    except Exception as exc:
        ctx.event("lease", action="heartbeat_error", step_id=sid, message=str(exc)[:200])
    try:
        try:
            cp = _xhangge_unwrap_checkpoint(coord.load_checkpoint(task_id, sid))
        except Exception:
            cp = None
        if isinstance(cp, dict) and cp.get("phase") == "done" and cp.get("result") is not None:
            result = str(cp["result"])
            ctx.event("lease", action="resume_checkpoint", step_id=sid)
            xhangge_report(ctx, "note", f"{sid} 从检查点续跑，复用上次的结果喵")
        else:
            try:
                coord.save_checkpoint(lease, {"phase": "running", "started": time.time()})
            except Exception:
                pass
            result = await coro_factory()
            result = "" if result is None else str(result)
            try:
                coord.save_checkpoint(lease, {"phase": "done", "result": result,
                                              "status": step.status})
            except Exception:
                pass
        try:
            accepted = coord.commit_result(lease, result)
        except Exception as exc:
            ctx.event("lease", action="commit_error", step_id=sid, message=str(exc)[:200])
            accepted = True
        if accepted is False:
            try:
                _, newer = _xhangge_unwrap_result(coord.get_result(task_id, sid))
            except Exception:
                newer = None
            ctx.event("lease", action="commit_rejected", step_id=sid,
                      reason="旧代次提交被拒，采用新代次结果", **_xhangge_lease_info(lease))
            xhangge_report(ctx, "note", f"{sid} 已被新的执行者接管，采用新代次的结果喵")
            if newer is not None:
                result = str(newer)
                step.result = result
                step.status = "done"
        else:
            ctx.event("lease", action="committed", step_id=sid, **_xhangge_lease_info(lease))
        return result
    finally:
        if heartbeat is not None:
            try:
                heartbeat.stop()
            except Exception:
                pass
        try:
            coord.release(lease)
            ctx.event("lease", action="released", step_id=sid)
        except Exception:
            pass


# ============================================================
# 并行改代码：每步一个 worktree，最后按依赖顺序集成
# ============================================================
def _xhangge_git_commit(path, message):
    """在 worktree 里提交本步改动（没有改动就什么都不做）。不改 git 配置。

    安全：只在 path 恰好是某个 git 工作树的顶层时才提交。否则 git 会向上找到
    外层仓库，`git add -A` 会把外层仓库的全部改动一起提交（真实踩过的坑）。
    """
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(path),
                             capture_output=True, text=True, timeout=30)
        if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != os.path.realpath(str(path)):
            return False
        subprocess.run(["git", "add", "-A"], cwd=str(path), capture_output=True,
                       text=True, timeout=60)
        proc = subprocess.run(["git", "commit", "-m", message], cwd=str(path),
                              capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 and "tell me who you are" in (proc.stderr or "").lower():
            # 用户没配置身份：只对这一条命令临时指定（-c 不会写入配置）
            proc = subprocess.run(
                ["git", "-c", "user.name=snowcat", "-c", "user.email=snowcat@localhost",
                 "commit", "-m", message],
                cwd=str(path), capture_output=True, text=True, timeout=120)
        return proc.returncode == 0
    except Exception:
        return False


def _xhangge_remove_worktree(wm, path, branch, delete_branch):
    """移除 worktree；只有已合并的分支才删除（没合并的保留，改动不会丢）。"""
    try:
        return bool(wm.remove_worktree(path, branch, delete_branch=delete_branch))
    except Exception:
        return False


def _xhangge_verify_argv(cmd):
    """验收命令转成参数数组（集成器出于安全只接受数组，不走 shell）。"""
    if not cmd:
        return None
    if isinstance(cmd, (list, tuple)):
        return [str(a) for a in cmd] or None
    try:
        return shlex.split(str(cmd)) or None
    except ValueError:
        return None


async def xhangge_parallel_code_changes(ctx, steps, run_one, on_change=None):
    """coding 领域并行改代码。

    run_one(step, worktree_path) -> str：在指定 worktree 里执行这一步。
    返回 {"mode": "parallel", "results", "errors", "integration", "branches"}；
    无法并行（用户拒绝初始化 git、组件缺失等）返回 {"mode": "serial", "reason"} 让调用方退回串行。
    """
    from config import xhangge_settings as xhangge_config

    def changed():
        if on_change is not None:
            try:
                on_change()
            except Exception:
                pass

    repo = getattr(ctx, "work_dir", None)
    wm_cls = _xhangge_find("XhanggeWorkspaceManager")
    int_cls = _xhangge_find("XhanggeIntegrator")
    if not repo or wm_cls is None or int_cls is None:
        reason = "没有项目目录" if not repo else "agent_safety 工作区组件不可用"
        ctx.event("lease", action="parallel_code", mode="serial", reason=reason)
        return {"mode": "serial", "reason": reason}
    loop = asyncio.get_running_loop()
    ask_sync = xhangge_make_ask_sync(ctx, loop)
    try:
        wm = wm_cls(repo)
        ready = await asyncio.to_thread(wm.ensure_repo, ask_sync)
    except Exception as exc:
        ctx.event("lease", action="parallel_code", mode="serial", reason=f"准备仓库失败：{exc}")
        return {"mode": "serial", "reason": f"准备 git 仓库失败：{exc}"}
    if not ready:
        ctx.event("lease", action="parallel_code", mode="serial", reason="用户拒绝初始化 git")
        xhangge_report(ctx, "note", "没有 git 仓库就不能安全地并行改代码，改为一步一步来喵")
        return {"mode": "serial", "reason": "用户不同意初始化 git 仓库喵"}

    worktrees = {}
    try:
        for step in steps:
            created = await asyncio.to_thread(wm.create_worktree, str(ctx.run_id), step.step_id)
            if not created:
                raise RuntimeError(getattr(wm, "last_error", "") or "create_worktree 返回空")
            path, branch, base = created
            worktrees[step.step_id] = (path, branch, base)
            ctx.event("lease", action="worktree_created", step_id=step.step_id,
                      path=str(path), branch=branch, base_rev=base)
    except Exception as exc:
        for path, branch, _ in worktrees.values():
            await asyncio.to_thread(_xhangge_remove_worktree, wm, path, branch, True)
        ctx.event("lease", action="parallel_code", mode="serial", reason=f"创建 worktree 失败：{exc}")
        return {"mode": "serial", "reason": f"创建工作树失败：{exc}"}

    results, errors = {}, {}
    branches, integration = [], {}
    sem = asyncio.Semaphore(max(1, int(xhangge_config.XHANGGE_PARALLEL_LIMIT)))

    async def one(step):
        path = worktrees[step.step_id][0]
        async with sem:
            step.status = "running"
            ctx.event("step_start", step_id=step.step_id, agent=step.agent, worktree=str(path))
            changed()
            try:
                text = await run_one(step, path)
                results[step.step_id] = "" if text is None else str(text)
                step.result = results[step.step_id]
                step.status = "done"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors[step.step_id] = f"{type(exc).__name__}: {exc}"[:500]
                step.status = "failed"
                step.error = errors[step.step_id]
            committed = await asyncio.to_thread(
                _xhangge_git_commit, path, f"snowcat {ctx.run_id} {step.step_id}: {step.description[:60]}")
            ctx.event("step_end", step_id=step.step_id, status=step.status, committed=committed)
            changed()

    try:
        await asyncio.gather(*(one(s) for s in steps))
        by_id = {s.step_id: s for s in steps}
        branches = [worktrees[sid][1] for layer in xhangge_topological_layers(steps)
                    for sid in layer if by_id[sid].status == "done"]
        verify_cmd = _xhangge_verify_argv((getattr(ctx, "extra", None) or {}).get("verify_cmd"))
        if verify_cmd and not await ctx.ask("合并后运行验收命令喵", " ".join(verify_cmd),
                                            "在主仓库里运行，用来确认合并结果没问题"):
            verify_cmd = None

        def on_conflict(*args, **kwargs):
            branch = args[0] if args else kwargs.get("branch", "")
            detail = args[1] if len(args) > 1 else kwargs.get("files", "")
            ok = ask_sync("合并冲突喵", f"分支 {branch} 和已合并的改动冲突了",
                          f"冲突：{detail}\n确认 = 跳过这个分支继续合并；拒绝 = 停止合并")
            ctx.event("lease", action="merge_conflict", branch=str(branch),
                      decision="skip" if ok else "stop")
            return "skip" if ok else "stop"

        try:
            integrator = int_cls(repo, wm)
            integration = await asyncio.to_thread(
                integrator.integrate, branches, verify_cmd=verify_cmd, on_conflict=on_conflict)
        except Exception as exc:
            integration = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        merged = set((integration or {}).get("merged") or []) if isinstance(integration, dict) else set()
        for path, branch, _ in worktrees.values():
            await asyncio.to_thread(_xhangge_remove_worktree, wm, path, branch, branch in merged)
    report = {"mode": "parallel", "results": results, "errors": errors,
              "integration": integration, "branches": branches}
    ctx.event("lease", action="parallel_code", mode="parallel", branches=branches,
              errors=errors, integration=str(integration)[:800])
    return report


# ============================================================
# 工具副作用幂等
# ============================================================
def _xhangge_fallback_op_id(tool_name, args, step_id):
    payload = json.dumps({"tool": tool_name, "args": args, "step": step_id},
                         ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _xhangge_make_verify(ctx, tool_name, args):
    """写文件：比较目标文件内容哈希（一致=已生效，不存在=未生效，不一致=不确定）。
    其他工具无法判断，返回 None（交给 ask_human）。"""
    if tool_name != "xhangge_write_file" or not isinstance(args, dict):
        return None
    raw = str(args.get("path") or "")
    content = str(args.get("content") or "")
    base = getattr(ctx, "work_dir", None)
    target = Path(raw) if Path(raw).is_absolute() or not base else Path(base) / raw
    want = hashlib.sha256(content.encode("utf-8")).hexdigest()

    def verify(*_args, **_kwargs):
        try:
            if not target.is_file():
                return False
            have = hashlib.sha256(target.read_bytes()).hexdigest()
        except OSError:
            return None
        return True if have == want else None

    return verify


async def xhangge_idempotent_tool_call(ctx, step, tool_name, args, fn):
    """按 op_id 幂等执行带副作用的工具调用；没有安全协调器时直接执行。

    fn 可以是同步函数或返回协程的函数。
    """
    async def direct():
        res = fn()
        if asyncio.iscoroutine(res):
            res = await res
        return res

    coord = getattr(ctx, "safety", None)
    if coord is None or not hasattr(coord, "run_idempotent"):
        return await direct()
    op_fn = _xhangge_find("xhangge_op_id")
    try:
        op_id = op_fn(tool_name, args, step.step_id) if op_fn else None
    except Exception:
        op_id = None
    op_id = op_id or _xhangge_fallback_op_id(tool_name, args, step.step_id)
    loop = asyncio.get_running_loop()
    holder = {"called": False, "error": None}

    def sync_fn(*_a, **_k):
        holder["called"] = True
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = asyncio.run_coroutine_threadsafe(res, loop).result(timeout=XHANGGE_ASK_TIMEOUT)
        except Exception as exc:
            holder["error"] = exc
            raise
        return res

    try:
        result = await asyncio.to_thread(
            coord.run_idempotent, str(ctx.run_id), step.step_id, op_id, sync_fn,
            verify=_xhangge_make_verify(ctx, tool_name, args),
            ask_human=xhangge_make_ask_sync(ctx, loop))
    except Exception as exc:
        ctx.event("lease", action="idempotent_error", step_id=step.step_id,
                  tool=tool_name, message=str(exc)[:200])
        if holder["error"] is exc:
            raise  # 工具自身的错误原样上抛，交给调用方 / 失败梯度
        # 安全层无法确认操作状态（幂等日志坏了、用户也没法确认）：宁可不做，也不重复做
        return f"雪花喵没法确认「{tool_name}」之前是否已经执行过，为了不重复执行先跳过喵：{exc}"
    ctx.event("lease", action="idempotent_call", step_id=step.step_id, tool=tool_name, op_id=op_id)
    return result
