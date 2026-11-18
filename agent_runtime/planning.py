# Author: xhangge
"""plan-and-execute：规划与执行完全解耦。

流程：
1. 规划器（xhangge_make_plan）：一次 LLM 调用产出 JSON 计划，经过"清洗 → DAG 校验/修复"，
   失败就降级为单步计划；
2. 执行器（XhanggePlanExecutor）：按拓扑层并发跑依赖已满足的步骤（Semaphore 限流），
   每步交给领域子 agent（runner.xhangge_run_agent）；
3. 动态 replan：只在"步骤失败 / 结果明显不对 / 计划 >= 3 步"时调用重规划器，
   只替换还没开始的步骤，偏离原目标的新计划会被拒绝；
4. 失败梯度：retry → switch_tool → switch_agent → split → degrade → human；
5. 汇总：把各步结果汇总成给用户的最终回答（只返回文本，由 worker 统一输出）。

执行器同时被 orchestrator（多 agent）与 workflows（静态 workflow）复用。
"""

import asyncio
import importlib
import json
import re

import networkx as nx

from agent_runtime.context import XhanggePlanStep
from agent_runtime.llm import xhangge_call_llm, xhangge_call_llm_json
from config import xhangge_settings as xhangge_config

# ============================================================
# 常量
# ============================================================
XHANGGE_DOMAIN_AGENTS = ("general", "coding", "writing", "academic", "tutor", "research")
XHANGGE_ROLE_AGENTS = ("reviewer", "integrator", "supervisor")

# 同事的 agents.py 不可用时的兜底说明（给规划器看）
XHANGGE_AGENT_FALLBACK_INFO = {
    "general": ("通用agent", "通用问答、整理信息、兜底处理各种任务"),
    "coding": ("编程agent", "写代码、读改项目文件、编译运行测试、讲解代码"),
    "writing": ("写作agent", "写文章/报告/文案，列大纲、扩写、润色"),
    "academic": ("学术agent", "论文研读、学术概念解释、严谨推导"),
    "tutor": ("辅导agent", "学科辅导、分步讲解、出题与批改"),
    "research": ("调研agent", "联网搜索与知识库检索、交叉核对、整理带引用的资料"),
    "reviewer": ("评审agent", "按标准评审产出并给出修改意见"),
    "integrator": ("集成agent", "合并多方产出、解决冲突"),
    "supervisor": ("主管agent", "拆分任务、派发给各 agent 并汇总"),
}

# switch_agent 时的"相近 agent"
_XHANGGE_NEAR_AGENT = {
    "coding": "general",
    "writing": "general",
    "academic": "research",
    "research": "academic",
    "tutor": "general",
    "reviewer": "general",
    "general": "tutor",
}

# 内置失败梯度（attempt 从 1 开始）；之后非关键步骤 degrade、关键步骤 human
XHANGGE_FAIL_LADDER = ("retry", "switch_tool", "switch_agent", "split")
XHANGGE_FAIL_ACTIONS = XHANGGE_FAIL_LADDER + ("degrade", "human")
XHANGGE_ACTION_LABELS = {
    "retry": "原样重试",
    "switch_tool": "换掉出错的工具再试",
    "switch_agent": "换一个 agent 来做",
    "split": "把这一步拆小",
    "degrade": "降级跳过",
    "human": "请你来决定",
}

_XHANGGE_DEP_PREVIEW = 1500          # 依赖步骤结果塞进任务文本时的截断长度
_XHANGGE_PLAN_RESULT_PREVIEW = 2000  # emit_plan 推送时结果的截断长度


# ============================================================
# 小工具
# ============================================================
def xhangge_import(name):
    """按全名导入模块；失败返回 None（同事的模块可能还没写好）。

    用 importlib 而不是 from-import：测试里可以直接替换 sys.modules 里的条目。
    """
    try:
        return importlib.import_module(name)
    except Exception:
        return None


def xhangge_effective_tier(ctx):
    """实际档位：路由结果里的 tier 优先，否则用 ctx.tier。"""
    route = getattr(ctx, "route", None)
    tier = getattr(route, "tier", None) if route is not None else None
    return str(tier or getattr(ctx, "tier", None) or "low").lower()


def xhangge_truthy(value, default=False):
    """宽松的布尔解析（模型常把 true 写成 "true"/"是"）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("true", "yes", "y", "1", "是", "对", "需要"):
        return True
    if text in ("false", "no", "n", "0", "否", "不", "不需要"):
        return False
    return default


def xhangge_clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…（已截断）"


def xhangge_report(ctx, icon, text):
    """发步骤卡片（失败静默）。"""
    try:
        ctx.report_step(icon, text)
    except Exception:
        pass


def xhangge_cancelled(ctx):
    try:
        return bool(ctx.is_cancelled())
    except Exception:
        return False


def xhangge_state_call(ctx, method, *args):
    """调 ctx.state 上的方法（state 可能为 None 或方法不存在）。"""
    state = getattr(ctx, "state", None)
    fn = getattr(state, method, None) if state is not None else None
    if fn is None:
        return
    try:
        fn(*args)
    except Exception:
        pass


def xhangge_agent_spec(ctx, name):
    """取 agent 规格对象；agents.py 不可用时返回 None。"""
    mod = xhangge_import("agent_runtime.agents")
    fn = getattr(mod, "xhangge_get_agent_spec", None) if mod else None
    if fn is None:
        return None
    try:
        return fn(name, xhangge_effective_tier(ctx))
    except Exception:
        return None


def xhangge_agent_title(ctx, name):
    spec = xhangge_agent_spec(ctx, name)
    title = getattr(spec, "title", "") if spec is not None else ""
    if isinstance(title, str) and title:
        return title
    return XHANGGE_AGENT_FALLBACK_INFO.get(name, (f"{name}agent", ""))[0]


def xhangge_agent_description(ctx, name):
    spec = xhangge_agent_spec(ctx, name)
    desc = getattr(spec, "description", "") if spec is not None else ""
    if isinstance(desc, str) and desc:
        return desc
    return XHANGGE_AGENT_FALLBACK_INFO.get(name, ("", "通用处理"))[1]


def xhangge_available_agents(ctx, agents=None):
    """可用的领域 agent 名列表（不含 reviewer/integrator/supervisor 等角色）。

    agents 参数（通常是 route.agents）非空时只在其中挑选。
    """
    names = []
    mod = xhangge_import("agent_runtime.agents")
    lister = getattr(mod, "xhangge_list_agents", None) if mod else None
    if lister is not None:
        try:
            for item in lister() or []:
                if isinstance(item, str):
                    name = item
                elif isinstance(item, dict):
                    name = item.get("name")
                else:
                    name = getattr(item, "name", None)
                if name and str(name) not in names:
                    names.append(str(name))
        except Exception:
            names = []
    if not names:
        names = list(XHANGGE_DOMAIN_AGENTS)
    names = [n for n in names if n not in XHANGGE_ROLE_AGENTS]
    if agents:
        picked = [a for a in agents if a in names]
        if picked:
            return picked
    return names


def xhangge_fallback_agent(ctx, available):
    """非法 agent 的替代：当前领域（如 coding）优先，其次 general。"""
    domain = getattr(ctx, "domain", "general") or "general"
    if domain in available:
        return domain
    if "general" in available:
        return "general"
    return available[0] if available else "general"


async def xhangge_call_agent(ctx, agent, task, *, tool_names=None, extra_system="",
                             step_id=None):
    """调领域子 agent；runner 不可用时降级为一次普通模型调用。异常向上抛（交给失败梯度）。"""
    runner = xhangge_import("agent_runtime.runner")
    fn = getattr(runner, "xhangge_run_agent", None) if runner else None
    if fn is None:
        return await xhangge_call_llm(ctx, f"agent:{agent}", task,
                                      system=extra_system or None)
    return await fn(ctx, agent, task, tool_names=tool_names,
                    extra_system=extra_system, step_id=step_id)


def xhangge_lessons_text(ctx, task):
    """规划前参考的经验教训：ctx.extra["lessons"] 优先，否则查记忆库。"""
    lessons = (getattr(ctx, "extra", None) or {}).get("lessons")
    if isinstance(lessons, (list, tuple)) and lessons:
        return "【以往的经验教训】\n" + "\n".join(f"- {x}" for x in lessons)
    if isinstance(lessons, str) and lessons.strip():
        return lessons.strip()
    try:
        from agent_runtime import reflection
        return reflection.xhangge_lessons_context(ctx, task)
    except Exception:
        return ""


def xhangge_record_lesson(ctx, scene, error, fix=""):
    """记录失败教训（转调 reflection 的同步版本；任何异常静默）。"""
    try:
        from agent_runtime import reflection
        reflection.xhangge_record_failure_lesson(ctx, scene, error, fix)
    except Exception:
        pass


# ============================================================
# 计划清洗与 DAG 校验
# ============================================================
def _xhangge_as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p for p in re.split(r"[,，、\s]+", str(value)) if p]


def xhangge_parse_steps(raw_steps, available, fallback_agent, *, reserved_ids=(),
                        id_prefix="s", max_steps=None):
    """把模型给的步骤列表清洗成 XhanggePlanStep 列表。

    - 步数截到 max_steps（默认 XHANGGE_PLAN_MAX_STEPS）；
    - id 缺失/重复/与 reserved_ids（已完成步骤）冲突时重新编号，依赖同步改写；
    - agent 不在 available 里改为 fallback_agent。
    """
    max_steps = max_steps or xhangge_config.XHANGGE_PLAN_MAX_STEPS
    if not isinstance(raw_steps, (list, tuple)):
        return []
    used = set(reserved_ids)
    id_map = {}
    counter = [0]

    def new_id():
        while True:
            counter[0] += 1
            cand = f"{id_prefix}{counter[0]}"
            if cand not in used:
                return cand

    steps = []
    for item in raw_steps:
        if len(steps) >= max_steps:
            break
        if isinstance(item, str):
            item = {"description": item}
        if not isinstance(item, dict):
            continue
        desc = str(item.get("description") or item.get("task") or item.get("step") or "").strip()
        if not desc:
            continue
        raw_id = str(item.get("id") or item.get("step_id") or "").strip()
        if raw_id and raw_id not in used and re.fullmatch(r"[\w\-]{1,32}", raw_id):
            sid = raw_id
        else:
            sid = new_id()
        used.add(sid)
        if raw_id:
            id_map.setdefault(raw_id, sid)
        agent = str(item.get("agent") or "").strip().lower()
        if agent not in available:
            agent = fallback_agent
        tools = [t for t in _xhangge_as_list(item.get("tools")) if re.fullmatch(r"[\w\-]+", t)]
        steps.append(XhanggePlanStep(
            step_id=sid,
            description=desc[:600],
            agent=agent,
            depends_on=_xhangge_as_list(item.get("depends_on")),
            expected_output=str(item.get("expected_output") or "")[:400],
            critical=xhangge_truthy(item.get("critical"), False),
            tools=tools,
        ))
    reserved = set(reserved_ids)
    for st in steps:
        deps = []
        for d in st.depends_on:
            # 指向已完成步骤的依赖保持原样；其余按重新编号的映射改写
            real = d if d in reserved else id_map.get(d, d)
            if real != st.step_id and real not in deps:
                deps.append(real)
        st.depends_on = deps
    return steps


def xhangge_validate_dag(steps, done_ids=()):
    """校验并修复依赖图（原地修改 steps），返回 (steps, fixes 说明列表)。

    - 指向不存在步骤的依赖直接删掉（done_ids 里的已完成步骤算存在）；
    - 有环：每次删掉环上一条"从后往前"的回边，直到无环；
    - 仍修不好（理论上不会）：退化为按列表顺序执行。
    """
    fixes = []
    ids = {s.step_id for s in steps}
    done = set(done_ids)
    by_id = {s.step_id: s for s in steps}
    order = {s.step_id: i for i, s in enumerate(steps)}
    for s in steps:
        kept = []
        for d in s.depends_on:
            if d in ids or d in done:
                kept.append(d)
            else:
                fixes.append(f"{s.step_id} 依赖的 {d} 不存在，已删除这条依赖")
        s.depends_on = kept

    graph = nx.DiGraph()
    graph.add_nodes_from(ids)
    for s in steps:
        for d in s.depends_on:
            if d in ids:
                graph.add_edge(d, s.step_id)
    for _ in range(len(steps) * len(steps) + 1):
        try:
            cycle = nx.find_cycle(graph)
        except nx.NetworkXNoCycle:
            break
        edges = [(e[0], e[1]) for e in cycle]
        back = [(u, v) for u, v in edges if order[u] >= order[v]] or edges[-1:]
        u, v = back[0]
        graph.remove_edge(u, v)
        if u in by_id[v].depends_on:
            by_id[v].depends_on.remove(u)
        fixes.append(f"发现循环依赖，删掉了 {v} 对 {u} 的依赖")
    if not nx.is_directed_acyclic_graph(graph):
        for i, s in enumerate(steps):
            s.depends_on = [steps[i - 1].step_id] if i else []
        fixes.append("依赖图无法修复，退化为顺序执行")
    return steps, fixes


def xhangge_topological_layers(steps):
    """按拓扑层分组（只看列表内部依赖），返回 [[step_id, ...], ...]。"""
    ids = {s.step_id for s in steps}
    graph = nx.DiGraph()
    graph.add_nodes_from(s.step_id for s in steps)
    for s in steps:
        for d in s.depends_on:
            if d in ids:
                graph.add_edge(d, s.step_id)
    try:
        return [sorted(layer) for layer in nx.topological_generations(graph)]
    except nx.NetworkXUnfeasible:
        return [[s.step_id] for s in steps]


def xhangge_builtin_next_action(attempt, error, critical):
    """内置失败梯度（与 agent_safety 的 retry_policy 同样的梯度）。"""
    if 1 <= attempt <= len(XHANGGE_FAIL_LADDER):
        return XHANGGE_FAIL_LADDER[attempt - 1]
    return "human" if critical else "degrade"


# ============================================================
# 规划器
# ============================================================
_XHANGGE_PLANNER_SYSTEM = (
    "你是雪花喵的任务规划器。你只负责把用户目标拆成可执行的步骤，不负责执行。"
    "只输出 JSON，不要任何解释。"
)


def _xhangge_history_text(ctx, limit=4):
    lines = []
    for msg in (getattr(ctx, "history", None) or [])[-limit:]:
        try:
            lines.append(f"{msg.get('role')}: {xhangge_clip(msg.get('content'), 300)}")
        except Exception:
            continue
    return "\n".join(lines)


def _xhangge_agents_block(ctx, available):
    return "\n".join(f"- {n}：{xhangge_agent_description(ctx, n)}" for n in available)


async def xhangge_make_plan(ctx, available):
    """调规划器得到 (goal, steps, fixes)；解析失败降级为单步计划。"""
    fallback = xhangge_fallback_agent(ctx, available)
    lessons = xhangge_lessons_text(ctx, ctx.goal)
    history = _xhangge_history_text(ctx)
    max_steps = xhangge_config.XHANGGE_PLAN_MAX_STEPS
    prompt = (
        "【任务：规划】\n"
        f"用户目标：{ctx.goal}\n"
        + (f"\n最近对话：\n{history}\n" if history else "")
        + (f"\n{ctx.memory_context}\n" if getattr(ctx, "memory_context", None) else "")
        + (f"\n{lessons}\n" if lessons else "")
        + f"\n可用的 agent：\n{_xhangge_agents_block(ctx, available)}\n\n"
        f"要求：\n1. 最多 {max_steps} 步，能少则少，每步是一个完整可交付的子任务；\n"
        "2. depends_on 写依赖的步骤 id，互不依赖的步骤会并发执行，不要有循环依赖；\n"
        "3. agent 只能从上面的列表里选；critical 表示关键步骤（结果直接决定最终质量）；\n"
        "4. tools 可留空（使用该 agent 默认工具）。\n"
        '输出格式：{"goal": "一句话目标", "steps": [{"id": "s1", "description": "...", '
        '"agent": "general", "depends_on": [], "expected_output": "...", '
        '"critical": false, "tools": []}]}'
    )
    data = await xhangge_call_llm_json(ctx, "planner", prompt,
                                       system=_XHANGGE_PLANNER_SYSTEM, default=None)
    raw_steps = None
    goal = ctx.goal
    if isinstance(data, dict):
        raw_steps = data.get("steps")
        goal = str(data.get("goal") or ctx.goal).strip() or ctx.goal
    elif isinstance(data, list):
        raw_steps = data
    steps = xhangge_parse_steps(raw_steps, available, fallback)
    if not steps:
        steps = [XhanggePlanStep(step_id="s1", description=ctx.goal, agent=fallback,
                                 expected_output="直接完成用户的请求", critical=True)]
        return ctx.goal, steps, ["规划结果无法解析，降级为单步计划"]
    steps, fixes = xhangge_validate_dag(steps)
    return goal, steps, fixes


# ============================================================
# 执行器
# ============================================================
class XhanggePlanExecutor:
    """DAG 执行器：拓扑层并发 + 失败梯度 + 可选 reflection / replan / 安全执行。

    参数：
        task_builder(executor, step) -> str   自定义每步的任务文本（默认 build_task）
        local_runners{step_id: async fn(step, task, agent, tools, extra) -> str}
                                              某些步骤不走子 agent，而是本地代码执行
        agent_events                           多 agent 编排时额外记 agent_input/agent_output
        step_extra{step_id: str}               每步额外的 system 提示
    """

    def __init__(self, ctx, goal, steps, *, available=None, reflection=False,
                 allow_replan=True, allow_split=True, task_builder=None,
                 local_runners=None, agent_events=False, extra_system="",
                 step_extra=None, label="plan"):
        self.ctx = ctx
        self.goal = goal or ctx.goal
        self.steps = list(steps or [])
        self.available = list(available or XHANGGE_DOMAIN_AGENTS)
        self.reflection = bool(reflection)
        self.allow_replan = allow_replan
        self.allow_split = allow_split
        self.task_builder = task_builder
        self.local_runners = dict(local_runners or {})
        self.agent_events = agent_events
        self.extra_system = extra_system or ""
        self.step_extra = dict(step_extra or {})
        self.label = label
        self.version = 1
        self.replans = 0
        self.aborted = False
        self._no_split = set()
        self._sem = asyncio.Semaphore(max(1, int(xhangge_config.XHANGGE_PARALLEL_LIMIT)))
        self.safe = (xhangge_effective_tier(ctx) == "max"
                     and getattr(ctx, "safety", None) is not None)

    # ---------------- 状态推送 ----------------
    def by_id(self):
        return {s.step_id: s for s in self.steps}

    def snapshot(self):
        steps = []
        for s in self.steps:
            d = s.to_dict()
            d["result"] = xhangge_clip(d.get("result"), _XHANGGE_PLAN_RESULT_PREVIEW)
            steps.append(d)
        return {"run_id": self.ctx.run_id, "goal": self.goal, "steps": steps,
                "version": self.version}

    def emit(self, current=""):
        try:
            self.ctx.emit_plan(self.snapshot())
        except Exception:
            pass
        finished = sum(1 for s in self.steps if s.status in ("done", "skipped", "failed"))
        xhangge_state_call(self.ctx, "set_plan_progress", finished, len(self.steps), current)

    def _step_end(self, step):
        self.ctx.event("step_end", step_id=step.step_id, status=step.status,
                       agent=step.agent, attempts=step.attempts, error=step.error[:300],
                       output_preview=xhangge_clip(step.result, 400))

    def _skip_pending(self, reason):
        for s in self.steps:
            if s.status == "pending":
                s.status = "skipped"
                s.error = reason
                self._step_end(s)

    # ---------------- 主循环 ----------------
    def _ready(self):
        """返回 (可执行步骤, 因依赖失败而必须跳过的步骤)。"""
        by_id = self.by_id()
        ready, blocked = [], []
        for s in self.steps:
            if s.status != "pending":
                continue
            states = [by_id[d].status for d in s.depends_on if d in by_id]
            if any(st == "failed" for st in states):
                blocked.append(s)
            elif all(st in ("done", "skipped") for st in states):
                ready.append(s)
        return ready, blocked

    async def run(self):
        """跑完所有可跑的步骤（可重复调用：只处理 pending 步骤）。"""
        self.emit()
        while not self.aborted:
            if xhangge_cancelled(self.ctx):
                self._skip_pending("用户取消了喵")
                break
            ready, blocked = self._ready()
            for s in blocked:
                s.status = "skipped"
                s.error = "依赖的步骤失败了，只好跳过喵"
                self._step_end(s)
            if blocked:
                self.emit()
            if not ready:
                if any(s.status == "pending" for s in self.steps) and not blocked:
                    self._skip_pending("依赖无法满足，跳过喵")
                    break
                if not blocked:
                    break
                continue
            # 同一拓扑层并发执行（Semaphore 限制并发度）
            await asyncio.gather(*(self._guarded(s) for s in ready))
            if self.allow_replan and not self.aborted:
                for s in ready:
                    if await self._maybe_replan(s):
                        break
        if self.aborted:
            self._skip_pending("用户选择终止计划喵")
        self.emit()
        return self.steps

    async def _guarded(self, step):
        async with self._sem:
            try:
                await self._run_step(step)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 兜底：任何意外都不让整个计划崩
                step.status = "failed"
                step.error = f"{type(exc).__name__}: {exc}"[:500]
                self.ctx.event("error", where="executor", step_id=step.step_id,
                               message=step.error)
                self._step_end(step)
                self.emit()

    async def _run_step(self, step):
        step.status = "running"
        self.ctx.event("step_start", step_id=step.step_id, agent=step.agent,
                       description=step.description[:300], depends_on=list(step.depends_on))
        xhangge_report(self.ctx, "plan", f"开始 {step.step_id}：{xhangge_clip(step.description, 60)}")
        self.emit(current=step.description[:80])
        if self.safe:
            from agent_runtime import safety_bridge
            text = await safety_bridge.xhangge_run_step_safely(
                self.ctx, step, lambda: self._execute(step))
        else:
            text = await self._execute(step)
        if step.status == "running":  # 安全层复用了已有结果，核心逻辑没跑
            step.status = "done"
            step.result = str(text or "")
        self._step_end(step)
        icon = "note" if step.status == "done" else "command"
        xhangge_report(self.ctx, icon, f"{step.step_id} {self._status_label(step.status)}")
        self.emit()

    @staticmethod
    def _status_label(status):
        return {"done": "完成啦喵", "skipped": "被跳过了喵", "failed": "失败了喵"}.get(status, status)

    # ---------------- 任务文本 ----------------
    def dependency_summary(self, step, limit=_XHANGGE_DEP_PREVIEW):
        by_id = self.by_id()
        lines = []
        for d in step.depends_on:
            dep = by_id.get(d)
            if dep is None:
                continue
            if dep.status == "done":
                lines.append(f"- {d}（{xhangge_clip(dep.description, 40)}）：\n{xhangge_clip(dep.result, limit)}")
            elif dep.status == "skipped":
                lines.append(f"- {d}（{xhangge_clip(dep.description, 40)}）：该步骤已跳过（{dep.error[:80]}）")
        return "\n".join(lines)

    def build_task(self, step, instruction=None):
        """默认任务文本：总目标 + 这一步说明 + 依赖结果摘要 + 预期产出。"""
        parts = [f"【总目标】{self.goal}",
                 f"【你负责的这一步】({step.step_id}) {instruction or step.description}"]
        deps = self.dependency_summary(step)
        if deps:
            parts.append(f"【前置步骤的结果】\n{deps}")
        if step.expected_output:
            parts.append(f"【预期产出】{step.expected_output}")
        parts.append("只完成这一步，直接给出这一步的完整产出喵。")
        return "\n\n".join(parts)

    async def _call(self, step, agent, tools, hint):
        """真正执行一次：本地 runner 或领域子 agent。"""
        task = self.task_builder(self, step) if self.task_builder else self.build_task(step)
        extra = "\n".join(x for x in (self.extra_system, self.step_extra.get(step.step_id, ""),
                                      hint) if x)
        if self.agent_events:
            self.ctx.event("agent_input", agent=agent, step_id=step.step_id,
                           task_preview=xhangge_clip(task, 600))
            xhangge_report(self.ctx, "agent",
                           f"派发给 {xhangge_agent_title(self.ctx, agent)}：{xhangge_clip(step.description, 40)}")
        local = self.local_runners.get(step.step_id)
        if local is not None:
            out = await local(step, task, agent, tools, extra)
        else:
            out = await xhangge_call_agent(self.ctx, agent, task, tool_names=tools or None,
                                           extra_system=extra, step_id=step.step_id)
        out = "" if out is None else str(out)
        if self.agent_events:
            self.ctx.event("agent_output", agent=agent, step_id=step.step_id,
                           output_preview=xhangge_clip(out, 600))
        return out

    # ---------------- 失败梯度 ----------------
    def _next_action(self, step, attempt, error, exc=None):
        action = None
        policy = getattr(getattr(self.ctx, "safety", None), "retry_policy", None)
        if policy is not None:
            try:
                # 传异常对象（没有就传错误文本）：策略据此判断是否可重试
                action = policy.next_action(attempt, exc if exc is not None else error,
                                            step.critical)
            except Exception:
                action = None
        if action not in XHANGGE_FAIL_ACTIONS:
            action = xhangge_builtin_next_action(attempt, error, step.critical)
        # 原地重试类动作的总次数受 XHANGGE_STEP_RETRY_LIMIT 限制，超过就继续升级
        if action in ("retry", "switch_tool", "switch_agent") and \
                attempt > xhangge_config.XHANGGE_STEP_RETRY_LIMIT:
            action = "split"
        if action == "split" and (not self.allow_split or step.step_id in self._no_split
                                  or len(self.steps) >= xhangge_config.XHANGGE_PLAN_MAX_STEPS * 2):
            action = "degrade"
        if action == "degrade" and step.critical:
            action = "human"
        return action

    def _drop_tool(self, agent, tools, error):
        """switch_tool：去掉报错的工具；找不到具体工具就保持原样。"""
        current = list(tools)
        if not current:
            spec = xhangge_agent_spec(self.ctx, agent)
            current = [str(t) for t in (getattr(spec, "tools", None) or [])
                       if isinstance(t, str)]
        bad = [t for t in current if t and t in error]
        if not bad:
            mentioned = re.findall(r"xhangge_\w+", error)
            bad = [t for t in current if t in mentioned]
        if not bad and current:
            bad = [current[-1]]
        kept = [t for t in current if t not in bad]
        return kept, bad

    def _near_agent(self, agent):
        cand = _XHANGGE_NEAR_AGENT.get(agent, "general")
        if cand == agent:
            cand = "general" if agent != "general" else "tutor"
        return cand

    async def _execute(self, step):
        """一步的核心逻辑：执行 → 失败梯度 → reflection。返回最终文本并写好 step 状态。"""
        agent = step.agent
        tools = list(step.tools)
        hint = ""
        attempt = 0
        while True:
            if xhangge_cancelled(self.ctx):
                step.status = "skipped"
                step.error = "用户取消了喵"
                return ""
            try:
                out = await self._call(step, agent, tools, hint)
                if not out.strip():
                    raise RuntimeError("子 agent 返回了空结果")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                step.attempts = attempt
                err = f"{type(exc).__name__}: {exc}"[:500]
                step.error = err
                xhangge_record_lesson(self.ctx, f"执行步骤「{xhangge_clip(step.description, 80)}」（{agent}）", err)
                action = self._next_action(step, attempt, err, exc)
                self.ctx.event("error", where="step", step_id=step.step_id, action=action,
                               attempt=attempt, agent=agent, message=err)
                xhangge_report(self.ctx, "note",
                               f"{step.step_id} 出错了喵（第 {attempt} 次），策略：{XHANGGE_ACTION_LABELS.get(action, action)}")
                if action == "retry":
                    hint = f"【上一次失败】{err}\n请换个思路重新完成这一步喵。"
                    continue
                if action == "switch_tool":
                    tools, bad = self._drop_tool(agent, tools, err)
                    hint = (f"【上一次失败】{err}\n" + (f"已停用工具：{'、'.join(bad)}，请用其他办法完成喵。" if bad else "请换一种做法喵。"))
                    continue
                if action == "switch_agent":
                    agent = self._near_agent(agent)
                    step.agent = agent
                    tools = []
                    hint = f"【上一次失败】{err}\n前一位 agent 没做成，现在由你来完成喵。"
                    self.emit()
                    continue
                if action == "split":
                    if await self._split(step, err):
                        return step.result
                    action = "human" if step.critical else "degrade"
                    self.ctx.event("error", where="step", step_id=step.step_id, action=action,
                                   attempt=attempt, agent=agent, message="拆分失败，继续升级")
                if action == "degrade":
                    step.status = "skipped"
                    step.result = ""
                    step.error = f"多次失败已降级跳过：{err}"[:500]
                    return ""
                # human：请用户决定继续（跳过本步）还是终止
                ok = await self.ctx.ask(
                    "步骤多次失败，要继续吗喵？", step.description[:200],
                    f"错误：{err}\n确认 = 跳过这一步继续执行剩下的计划；拒绝 = 终止整个计划")
                if ok:
                    step.status = "skipped"
                    step.error = f"用户选择跳过：{err}"[:500]
                else:
                    step.status = "failed"
                    self.aborted = True
                return ""
            out = await self._reflect(step, agent, tools, out)
            step.status = "done"
            step.result = out
            step.error = "" if not step.error.startswith("评估") else step.error
            return out

    async def _split(self, step, error):
        """split：让规划器把失败步骤拆成 2-3 个顺序子步骤插回计划。"""
        prompt = (
            "【任务：拆分步骤】\n"
            f"总目标：{self.goal}\n失败的步骤：{step.description}\n"
            f"预期产出：{step.expected_output or '（未说明）'}\n失败原因：{error}\n"
            f"可用 agent：{', '.join(self.available)}\n"
            "请把这一步拆成 2-3 个更小、更容易成功的子步骤，按执行顺序排列。\n"
            '输出格式：{"steps": [{"description": "...", "agent": "general", '
            '"expected_output": "...", "tools": []}]}'
        )
        data = await xhangge_call_llm_json(self.ctx, "splitter", prompt,
                                           system=_XHANGGE_PLANNER_SYSTEM, default=None)
        raw = data.get("steps") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return False
        fallback = xhangge_fallback_agent(self.ctx, self.available)
        for item in raw:
            if isinstance(item, dict):
                item.pop("id", None)
                item.pop("depends_on", None)
        subs = xhangge_parse_steps(raw[:3], self.available, fallback,
                                   reserved_ids=[s.step_id for s in self.steps],
                                   id_prefix=f"{step.step_id}_", max_steps=3)
        if len(subs) < 2:
            return False
        for i, sub in enumerate(subs):
            sub.depends_on = list(step.depends_on) if i == 0 else [subs[i - 1].step_id]
            sub.tools = sub.tools or list(step.tools)
            sub.critical = step.critical
            self._no_split.add(sub.step_id)
        last_id = subs[-1].step_id
        for s in self.steps:
            if step.step_id in s.depends_on:
                s.depends_on = [last_id if d == step.step_id else d for d in s.depends_on]
        index = self.steps.index(step)
        self.steps[index + 1:index + 1] = subs
        sub_ids = [s.step_id for s in subs]
        step.status = "skipped"
        step.result = f"已拆分为子步骤：{'、'.join(sub_ids)}"
        step.error = "已拆分"
        self.version += 1
        self.ctx.event("replan", reason="split", step_id=step.step_id, added=sub_ids,
                       version=self.version)
        xhangge_report(self.ctx, "plan", f"把 {step.step_id} 拆成了 {len(subs)} 个小步骤喵")
        self.emit()
        return True

    # ---------------- reflection ----------------
    async def _reflect(self, step, agent, tools, out):
        """关键步骤评估：不通过就带评估意见重做，最多 XHANGGE_REFLECTION_RETRIES 次。"""
        if not (self.reflection and step.critical):
            return out
        from agent_runtime import reflection as refl
        retries = int(xhangge_config.XHANGGE_REFLECTION_RETRIES)
        verdict = {}
        for i in range(retries + 1):
            try:
                verdict = await refl.xhangge_evaluate_step(self.ctx, step, out)
            except Exception:
                return out
            if verdict.get("passed"):
                return out
            if i >= retries:
                break
            feedback = verdict.get("feedback", "")
            xhangge_report(self.ctx, "note",
                           f"{step.step_id} 评估没通过喵（{verdict.get('score', 0)} 分），按意见重做")
            hint = (f"【评审意见】{feedback}\n【上一版产出】\n{xhangge_clip(out, 1500)}\n"
                    "请根据意见修改，给出完整的新版本喵。")
            try:
                new = await self._call(step, agent, tools, hint)
            except Exception as exc:
                xhangge_record_lesson(self.ctx, f"按评估意见重做「{step.description[:60]}」",
                                      f"{type(exc).__name__}: {exc}")
                break
            if new.strip():
                out = new
        feedback = str(verdict.get("feedback", ""))
        step.error = f"评估未完全通过：{feedback}"[:300]
        xhangge_record_lesson(self.ctx, f"关键步骤「{step.description[:60]}」评估多次不通过",
                              feedback or "产出质量不达标")
        return out

    # ---------------- 动态 replan ----------------
    @staticmethod
    def _looks_off(step):
        if step.status != "done":
            return False
        text = (step.result or "").strip()
        if len(text) < 10:
            return True
        return bool(re.search(r"无法完成|做不到|失败了|出错了|Traceback|\berror\b", text[:300], re.I))

    async def _maybe_replan(self, step):
        if (not self.allow_replan or self.aborted
                or self.replans >= xhangge_config.XHANGGE_REPLAN_LIMIT):
            return False
        pending = [s for s in self.steps if s.status == "pending"]
        triggered = (step.status in ("failed", "skipped") or self._looks_off(step)
                     or len(self.steps) >= 3)
        if not triggered or (not pending and step.status == "done"):
            return False
        finished = [s for s in self.steps if s.status != "pending"]
        done_lines = "\n".join(
            f"- {s.step_id} [{s.status}] {xhangge_clip(s.description, 60)}：{xhangge_clip(s.result or s.error, 500)}"
            for s in finished)
        remain = json.dumps([{"id": s.step_id, "description": s.description, "agent": s.agent,
                              "depends_on": s.depends_on} for s in pending], ensure_ascii=False)
        prompt = (
            "【任务：重规划】\n"
            f"原目标：{self.goal}\n已完成/已结束的步骤：\n{done_lines}\n剩余计划：{remain}\n"
            f"可用 agent：{', '.join(self.available)}\n"
            "判断剩余计划是否还合适。合适就输出 {\"keep\": true}；"
            "需要调整就输出 {\"keep\": false, \"on_goal\": true, \"reason\": \"...\", "
            "\"steps\": [新的剩余步骤，格式同规划，可依赖已完成步骤的 id]}。"
            "on_goal 表示新计划是否仍然服务于原目标（偏离原目标请如实写 false）。"
        )
        data = await xhangge_call_llm_json(self.ctx, "replanner", prompt,
                                           system=_XHANGGE_PLANNER_SYSTEM,
                                           default={"keep": True})
        if not isinstance(data, dict) or xhangge_truthy(data.get("keep"), True):
            return False
        reason = str(data.get("reason") or "")[:300]
        if not xhangge_truthy(data.get("on_goal"), True):
            self.ctx.event("replan", accepted=False, reason=f"偏离原目标：{reason}",
                           version=self.version)
            xhangge_report(self.ctx, "plan", "重规划的新计划偏离了原目标，雪花喵没有采纳")
            return False
        done_ids = [s.step_id for s in finished]
        budget = max(1, xhangge_config.XHANGGE_PLAN_MAX_STEPS - len(done_ids))
        new = xhangge_parse_steps(data.get("steps"), self.available,
                                  xhangge_fallback_agent(self.ctx, self.available),
                                  reserved_ids=done_ids, id_prefix=f"r{self.replans + 1}_",
                                  max_steps=budget)
        if not new:
            return False
        new, fixes = xhangge_validate_dag(new, done_ids=done_ids)
        self.steps = finished + new
        self.replans += 1
        self.version += 1
        self.ctx.event("replan", accepted=True, reason=reason, fixes=fixes,
                       removed=[s.step_id for s in pending], added=[s.step_id for s in new],
                       count=self.replans, version=self.version)
        xhangge_report(self.ctx, "plan", f"根据进展调整了剩余计划喵（第 {self.replans} 次）：{reason[:60]}")
        self.emit()
        return True

    # ---------------- 汇总 ----------------
    def skipped_note(self):
        """确定性的"跳过/失败"说明（拆分出的原步骤不算跳过）。"""
        lines = []
        for s in self.steps:
            if s.status == "skipped" and s.error != "已拆分":
                lines.append(f"- {s.step_id} {xhangge_clip(s.description, 40)}：跳过（{s.error[:80]}）")
            elif s.status == "failed":
                lines.append(f"- {s.step_id} {xhangge_clip(s.description, 40)}：失败（{s.error[:80]}）")
        if not lines:
            return ""
        return "\n\n> 喵注：以下步骤没有完成——\n" + "\n".join(f"> {x}" for x in lines)

    def template_summary(self):
        parts = ["这次的任务雪花喵是这样完成的喵："]
        for s in self.steps:
            if s.status == "done":
                parts.append(f"### {s.step_id} {xhangge_clip(s.description, 60)}\n{s.result}")
        return "\n\n".join(parts) + self.skipped_note()

    async def summarize(self, extra_context=""):
        """把各步结果汇总成给用户的最终回答。"""
        done = [s for s in self.steps if s.status == "done"]
        others = [s for s in self.steps if s.status in ("skipped", "failed") and s.error != "已拆分"]
        if len(done) == 1 and not others and not extra_context:
            return done[0].result
        if not done:
            return ("这次的计划没能完成喵……" + self.skipped_note()).strip()
        blocks = "\n\n".join(
            f"[{s.step_id}] {s.description}\n{xhangge_clip(s.result, 3000)}" for s in done)
        skipped = "\n".join(f"- {s.step_id} {s.description}（{s.error[:100]}）" for s in others)
        prompt = (
            "【任务：汇总】\n"
            f"用户的目标：{self.goal}\n\n各步骤的结果：\n{blocks}\n\n"
            + (f"被跳过或失败的步骤：\n{skipped}\n\n" if skipped else "")
            + (f"补充信息：\n{extra_context}\n\n" if extra_context else "")
            + "请把以上结果整合成给用户的最终回答：用中文、带雪花喵的可爱语气（句尾可以带喵），"
            "内容完整准确，先给结论/成品，再简要说明完成了哪些步骤、哪些被跳过。"
        )
        try:
            text = await xhangge_call_llm(self.ctx, "summarizer", prompt)
        except Exception as exc:
            self.ctx.event("error", where="summarizer", message=f"{type(exc).__name__}: {exc}")
            text = ""
        if not (text or "").strip():
            return self.template_summary()
        return text.strip() + self.skipped_note()


# ============================================================
# 入口
# ============================================================
async def xhangge_plan_and_execute(ctx, *, reflection=False, agents=None):
    """plan-and-execute 入口：规划 → DAG 执行（含 replan/失败梯度/评估）→ 汇总。只返回文本。"""
    executor = None
    try:
        xhangge_state_call(ctx, "set_mode", "plan_execute")
        available = xhangge_available_agents(ctx, agents)
        xhangge_report(ctx, "plan", "雪花喵在拆解任务、制定计划喵…")
        goal, steps, fixes = await xhangge_make_plan(ctx, available)
        ctx.event("plan", goal=goal, version=1, fixes=fixes,
                  steps=[s.to_dict() for s in steps])
        xhangge_report(ctx, "plan", f"计划好啦喵，一共 {len(steps)} 步")
        executor = XhanggePlanExecutor(ctx, goal, steps, available=available,
                                       reflection=reflection)
        await executor.run()
        return await executor.summarize()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        ctx.event("error", where="plan_and_execute", message=f"{type(exc).__name__}: {exc}")
        if executor is not None and any(s.status == "done" for s in executor.steps):
            return executor.template_summary()
        return f"雪花喵在执行计划时摔了一跤喵：{type(exc).__name__}: {exc}"
