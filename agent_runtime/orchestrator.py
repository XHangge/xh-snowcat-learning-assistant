# Author: xhangge
"""orchestrator：中心化多 agent 协作（supervisor 统一调度 worker）。

三种协作模式（route.collab_mode）：
- linear   supervisor 先排好 agent 顺序和各自子任务，逐个执行，
           上一个的输出与运行状态线性传给下一个；
- parallel supervisor 把任务拆成互相独立的子任务，多个 agent 并发执行（受并发上限），
           最后 supervisor 汇总；coding 领域 max 档会走 worktree 并行改代码；
- dynamic  supervisor 循环决策：每轮决定派发什么、是否完成，最多 6 轮。

执行统一复用 planning.XhanggePlanExecutor（步骤事件、失败梯度、emit_plan、max 档安全执行）。
"""

import asyncio
import dataclasses

from agent_runtime.context import XhanggePlanStep
from agent_runtime.llm import xhangge_call_llm_json
from agent_runtime.planning import (
    XHANGGE_DOMAIN_AGENTS,
    XhanggePlanExecutor,
    xhangge_agent_spec,
    xhangge_agent_title,
    xhangge_available_agents,
    xhangge_call_agent,
    xhangge_cancelled,
    xhangge_clip,
    xhangge_effective_tier,
    xhangge_report,
    xhangge_state_call,
    xhangge_truthy,
)
from config import xhangge_settings as xhangge_config

XHANGGE_DYNAMIC_MAX_ROUNDS = 6
XHANGGE_COLLAB_MODES = ("linear", "parallel", "dynamic")

_XHANGGE_SUPERVISOR_FALLBACK = (
    "你是雪花喵团队的主管（supervisor）。你不亲自干活，只负责拆分任务、"
    "决定派给哪个 agent、检查进度并汇总。只输出 JSON。"
)


def _xhangge_supervisor_system(ctx):
    spec = xhangge_agent_spec(ctx, "supervisor")
    prompt = getattr(spec, "system_prompt", "") if spec is not None else ""
    if isinstance(prompt, str) and prompt.strip():
        return prompt + "\n\n本次只输出 JSON。"
    return _XHANGGE_SUPERVISOR_FALLBACK


def _xhangge_route_agents(ctx, route):
    """参与协作的领域 agent；route 没给就用当前领域。"""
    known = xhangge_available_agents(ctx)
    picked = [a for a in (getattr(route, "agents", None) or []) if a in known]
    if not picked:
        domain = getattr(ctx, "domain", "general")
        picked = [domain if domain in known else "general"]
    return picked


def _xhangge_parse_dispatch(items, agents, prefix, limit):
    """[{"agent","task"}] → XhanggePlanStep 列表；agent 不在参与列表里就用第一个。"""
    steps = []
    if not isinstance(items, list):
        return steps
    for item in items:
        if len(steps) >= limit:
            break
        if isinstance(item, str):
            item = {"task": item}
        if not isinstance(item, dict):
            continue
        task = str(item.get("task") or item.get("description") or "").strip()
        if not task:
            continue
        agent = str(item.get("agent") or "").strip().lower()
        if agent not in agents:
            agent = agents[0]
        tools = item.get("tools") if isinstance(item.get("tools"), list) else []
        steps.append(XhanggePlanStep(
            step_id=f"{prefix}{len(steps) + 1}", description=task[:600], agent=agent,
            expected_output=str(item.get("expected_output") or "")[:300],
            critical=xhangge_truthy(item.get("critical"), False),
            tools=[str(t) for t in tools if isinstance(t, str)]))
    return steps


def _xhangge_agents_line(ctx, agents):
    return "、".join(f"{a}（{xhangge_agent_title(ctx, a)}）" for a in agents)


def _xhangge_executor(ctx, goal, steps, reflection, task_builder=None):
    return XhanggePlanExecutor(
        ctx, goal, steps, available=list(XHANGGE_DOMAIN_AGENTS), reflection=reflection,
        allow_replan=False, allow_split=False, task_builder=task_builder, agent_events=True,
        label="multi_agent")


# ============================================================
# linear
# ============================================================
def _xhangge_linear_task(executor, step):
    """线性传递：上一个 agent 的完整产出 + 目前的运行状态。"""
    steps = executor.steps
    index = steps.index(step)
    before = steps[:index]
    prev = next((s for s in reversed(before) if s.status == "done"), None)
    status = "\n".join(
        f"- {s.step_id} {xhangge_agent_title(executor.ctx, s.agent)}：{s.status}"
        + (f"（{s.error[:60]}）" if s.error else "") for s in before) or "（你是第一位）"
    parts = [f"【总目标】{executor.goal}",
             f"【你的子任务】{step.description}",
             f"【运行状态】\n{status}"]
    if prev is not None:
        parts.append(f"【上一位（{xhangge_agent_title(executor.ctx, prev.agent)}）的产出】\n"
                     f"{xhangge_clip(prev.result, 4000)}")
    if step.expected_output:
        parts.append(f"【预期产出】{step.expected_output}")
    parts.append("在上一位的基础上完成你的部分，输出完整结果喵。")
    return "\n\n".join(parts)


async def _xhangge_run_linear(ctx, agents, reflection):
    prompt = (
        "【任务：线性编排】\n"
        f"用户目标：{ctx.goal}\n参与的 agent：{_xhangge_agents_line(ctx, agents)}\n"
        "请排好执行顺序：每个 agent 做什么子任务，后一个会拿到前一个的完整产出继续做。\n"
        '输出：{"steps": [{"agent": "research", "task": "..."}, {"agent": "writing", "task": "..."}]}'
    )
    data = await xhangge_call_llm_json(ctx, "supervisor", prompt,
                                       system=_xhangge_supervisor_system(ctx), default=None)
    items = data.get("steps") if isinstance(data, dict) else data
    steps = _xhangge_parse_dispatch(items, agents, "a", xhangge_config.XHANGGE_PLAN_MAX_STEPS)
    if not steps:
        steps = [XhanggePlanStep(step_id=f"a{i + 1}", description=ctx.goal, agent=a)
                 for i, a in enumerate(agents)]
    for i, s in enumerate(steps):
        s.depends_on = [steps[i - 1].step_id] if i else []
    ctx.event("plan", mode="linear", goal=ctx.goal, version=1, steps=[s.to_dict() for s in steps])
    xhangge_report(ctx, "plan", f"主管排好了接力顺序喵：{' → '.join(xhangge_agent_title(ctx, s.agent) for s in steps)}")
    ex = _xhangge_executor(ctx, ctx.goal, steps, reflection, task_builder=_xhangge_linear_task)
    await ex.run()
    last = next((s for s in reversed(ex.steps) if s.status == "done"), None)
    if last is not None and last is ex.steps[-1]:
        return last.result + ex.skipped_note()
    return await ex.summarize()


# ============================================================
# parallel
# ============================================================
def _xhangge_parallel_task(executor, step):
    return (f"【总目标】{executor.goal}\n\n【你的子任务】{step.description}\n\n"
            + (f"【预期产出】{step.expected_output}\n\n" if step.expected_output else "")
            + "其他 agent 正在并行处理别的子任务，你只需完成自己这一部分，直接给出完整产出喵。")


def _xhangge_use_worktrees(ctx, steps):
    return (getattr(ctx, "domain", "") == "coding" and xhangge_effective_tier(ctx) == "max"
            and getattr(ctx, "safety", None) is not None and bool(getattr(ctx, "work_dir", None))
            and len(steps) > 1)


async def _xhangge_run_parallel(ctx, agents, reflection):
    limit = max(1, xhangge_config.XHANGGE_PLAN_MAX_STEPS)
    prompt = (
        "【任务：并行拆分】\n"
        f"用户目标：{ctx.goal}\n参与的 agent：{_xhangge_agents_line(ctx, agents)}\n"
        "请把目标拆成互相独立、可以同时进行的子任务（子任务之间不能互相依赖），分给合适的 agent。\n"
        '输出：{"subtasks": [{"agent": "writing", "task": "..."}]}'
    )
    data = await xhangge_call_llm_json(ctx, "supervisor", prompt,
                                       system=_xhangge_supervisor_system(ctx), default=None)
    items = None
    if isinstance(data, dict):
        items = data.get("subtasks") or data.get("steps")
    elif isinstance(data, list):
        items = data
    steps = _xhangge_parse_dispatch(items, agents, "p", limit)
    if not steps:
        steps = [XhanggePlanStep(step_id=f"p{i + 1}", description=ctx.goal, agent=a)
                 for i, a in enumerate(agents)]
    ctx.event("plan", mode="parallel", goal=ctx.goal, version=1, steps=[s.to_dict() for s in steps])
    xhangge_report(ctx, "plan", f"主管把任务拆成了 {len(steps)} 个并行子任务喵")
    ex = _xhangge_executor(ctx, ctx.goal, steps, reflection, task_builder=_xhangge_parallel_task)
    extra = ""
    if _xhangge_use_worktrees(ctx, steps):
        from agent_runtime import safety_bridge

        async def run_one(step, worktree_path):
            sub_ctx = dataclasses.replace(ctx, work_dir=str(worktree_path))
            task = _xhangge_parallel_task(ex, step) + f"\n\n（你的工作目录是独立的 git 工作树：{worktree_path}）"
            ctx.event("agent_input", agent=step.agent, step_id=step.step_id,
                      task_preview=xhangge_clip(task, 600))
            xhangge_report(ctx, "agent", f"派发给 {xhangge_agent_title(ctx, step.agent)}：{xhangge_clip(step.description, 40)}")
            out = await xhangge_call_agent(sub_ctx, step.agent, task,
                                           tool_names=step.tools or None, step_id=step.step_id)
            ctx.event("agent_output", agent=step.agent, step_id=step.step_id,
                      output_preview=xhangge_clip(out, 600))
            return out

        report = await safety_bridge.xhangge_parallel_code_changes(ctx, steps, run_one,
                                                                   on_change=ex.emit)
        if report.get("mode") == "parallel":
            ex.emit()
            extra = f"代码集成结果：{xhangge_clip(report.get('integration'), 1500)}"
        else:
            # 退回串行：每步依赖上一步，避免同时改同一批文件
            for i, s in enumerate(steps):
                s.depends_on = [steps[i - 1].step_id] if i else []
            await ex.run()
    else:
        await ex.run()
    return await ex.summarize(extra_context=extra)


# ============================================================
# dynamic
# ============================================================
def _xhangge_dynamic_task(executor, step):
    done = [s for s in executor.steps if s.status == "done" and s is not step]
    history = "\n".join(f"- {xhangge_agent_title(executor.ctx, s.agent)}：{xhangge_clip(s.result, 800)}"
                        for s in done[-6:])
    return (f"【总目标】{executor.goal}\n\n【主管派给你的任务】{step.description}\n\n"
            + (f"【团队目前的成果】\n{history}\n\n" if history else "")
            + "完成你的任务，直接给出完整产出喵。")


async def _xhangge_run_dynamic(ctx, agents, reflection):
    ex = _xhangge_executor(ctx, ctx.goal, [], reflection, task_builder=_xhangge_dynamic_task)
    per_round = max(1, int(xhangge_config.XHANGGE_PARALLEL_LIMIT))
    finished = False
    rounds = 0
    for rnd in range(1, XHANGGE_DYNAMIC_MAX_ROUNDS + 1):
        if xhangge_cancelled(ctx):
            break
        results = "\n".join(
            f"- [{s.step_id}] {xhangge_agent_title(ctx, s.agent)}（{s.status}）任务：{xhangge_clip(s.description, 60)}"
            f"\n  产出：{xhangge_clip(s.result or s.error, 600)}" for s in ex.steps) or "（还没有派发过任务）"
        prompt = (
            "【任务：动态派发】\n"
            f"用户目标：{ctx.goal}\n第 {rnd}/{XHANGGE_DYNAMIC_MAX_ROUNDS} 轮\n"
            f"参与的 agent：{_xhangge_agents_line(ctx, agents)}\n目前的结果：\n{results}\n"
            f"判断目标是否已经完成；没完成就决定这一轮派发哪些任务（最多 {per_round} 个，同一轮的任务会并发执行）。\n"
            '输出：{"done": false, "dispatch": [{"agent": "research", "task": "..."}], "reason": "..."}'
        )
        default = {"done": rnd > 1,
                   "dispatch": [{"agent": a, "task": ctx.goal} for a in agents] if rnd == 1 else []}
        data = await xhangge_call_llm_json(ctx, "supervisor", prompt,
                                           system=_xhangge_supervisor_system(ctx), default=default)
        if not isinstance(data, dict):
            data = default
        rounds = rnd
        done = xhangge_truthy(data.get("done"), False)
        new = [] if done else _xhangge_parse_dispatch(data.get("dispatch"), agents, f"d{rnd}_", per_round)
        ctx.event("plan", mode="dynamic", round=rnd, done=done, reason=str(data.get("reason") or "")[:300],
                  dispatch=[s.to_dict() for s in new], version=ex.version)
        if done or not new:
            finished = True
            xhangge_report(ctx, "plan", f"主管判断任务完成啦喵（共 {rnd} 轮）")
            break
        xhangge_report(ctx, "plan", f"第 {rnd} 轮：主管派发了 {len(new)} 个任务喵")
        ex.steps.extend(new)
        ex.version += 1
        await ex.run()
        if ex.aborted:
            break
    if not finished:
        ctx.event("plan", mode="dynamic", round=rounds, done=False, reason="达到最大轮数",
                  version=ex.version)
        xhangge_report(ctx, "note", f"已经协作了 {rounds} 轮（上限），雪花喵来收尾汇总喵")
    return await ex.summarize()


# ============================================================
# 入口
# ============================================================
async def xhangge_run_multi_agent(ctx, route):
    """多 agent 协作入口：按 route.collab_mode 分派到 linear/parallel/dynamic。只返回文本。"""
    try:
        mode = str(getattr(route, "collab_mode", "") or "linear").lower()
        if mode not in XHANGGE_COLLAB_MODES:
            mode = "linear"
        agents = _xhangge_route_agents(ctx, route)
        reflection = bool(getattr(route, "reflection", False)) and xhangge_effective_tier(ctx) == "max"
        xhangge_state_call(ctx, "set_mode", f"multi_agent:{mode}")
        xhangge_report(ctx, "agent", f"多 agent 协作（{mode}）：{_xhangge_agents_line(ctx, agents)}")
        if mode == "parallel":
            return await _xhangge_run_parallel(ctx, agents, reflection)
        if mode == "dynamic":
            return await _xhangge_run_dynamic(ctx, agents, reflection)
        return await _xhangge_run_linear(ctx, agents, reflection)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        ctx.event("error", where="orchestrator", message=f"{type(exc).__name__}: {exc}")
        return f"多 agent 协作时出了点问题喵：{type(exc).__name__}: {exc}"
