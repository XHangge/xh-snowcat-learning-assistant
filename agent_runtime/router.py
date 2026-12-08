# Author: xhangge
"""混合路由：规则 → 向量 → LLM，三层逐级兜底，最后按档位上限裁剪。

① 规则层：关键词命中 7 个静态 workflow；明显简单的问答/短指令直接走 react 单 agent
② 向量层：问题与各 agent / workflow 的职责描述做余弦相似，高置信直接采用
③ LLM 层：前两层都拿不准且档位 >= high 时，让模型输出结构化执行方案
最后：按档位裁剪（low 不能规划/多 agent/反思；high 不能反思；多 agent 看复杂度），
用户在设置里指定了协作模式（非 auto）则覆盖。每一步都记 route 轨迹事件。
"""

import asyncio
import math
import re

from agent_runtime.agents import xhangge_agent_names, xhangge_list_agents
from agent_runtime.context import XhanggeRoutePlan
from agent_runtime.tiers import (
    xhangge_multi_agent_allowed,
    xhangge_normalize_tier,
    xhangge_tier_allows,
)

# 7 个静态 workflow：名字 → (中文名, 职责描述, 主负责 agent)
XHANGGE_WORKFLOWS = {
    "writing": ("写作流程", "写作文、写文章、演讲稿、读后感、文案，润色改写", "writing"),
    "quiz": ("出题测验", "根据知识点出题、做问答题、选择题、小测验，考考我并批改", "tutor"),
    "coding_learning": ("编程学习", "系统学编程：学 Java、Python、前端等，按大纲逐章教学、练习、批改",
                        "coding"),
    "daily_study": ("学科辅导", "英语、数学、语文、物理等学科的日常学习、讲题、背单词、语法", "tutor"),
    "paper_reading": ("论文精读", "读论文、读文献、提炼研究问题、方法、结论与不足", "academic"),
    "exam_review": ("考试复习", "整理错题、考前复习、备考计划、知识点查漏补缺", "tutor"),
    "research_report": ("调研报告", "资料调研、写调研报告、行业或技术综述、对比分析", "research"),
}

# 规则层关键词（顺序即优先级：越具体越靠前）
_XHANGGE_RULES = [
    ("coding_learning", re.compile(
        r"(?i)学(习|一下|会)?\s*(编程|写代码|代码|java|python|c\+\+|cpp|c语言|golang|go语言|"
        r"前端|javascript|js(?![a-z])|typescript|react|vue|sql|数据库|算法|数据结构|spring|"
        r"linux|git)|教我.{0,6}(编程|写代码|java|python|代码)|编程入门|零基础.{0,4}编程")),
    ("quiz", re.compile(r"出.{0,4}题|问答题|测验|小测|考考我|练习题|选择题|填空题")),
    ("exam_review", re.compile(r"错题|复习|考试|备考|期末|期中|模拟考|考前")),
    ("paper_reading", re.compile(r"(?i)论文|文献|(?<![a-z])paper(?![a-z])")),
    ("research_report", re.compile(r"调研|报告|综述|行业分析|市场分析|竞品分析")),
    ("writing", re.compile(r"写作|作文|文章|演讲稿|读后感|观后感|润色|改写|扩写|缩写|文案")),
    ("daily_study", re.compile(
        r"英语|数学|语文|物理|化学|生物|历史题|历史课|地理|政治课|单词|语法|作业|方程|几何|"
        r"古诗|文言文|阅读理解")),
]
# coding 领域里的"教学推进"信号（snowcoding 回合制教学）
_XHANGGE_CODING_LEARN = re.compile(r"学|教|讲|章|练习|大纲|课程|写完了|批改|下一")

# 复杂度信号
_XHANGGE_STEP_MARKERS = re.compile(
    r"首先|然后|接着|最后|并且|同时|另外|以及|第一|第二|①|②|；|\n\s*\d+[.、)]")
_XHANGGE_COMPLEX_WORDS = re.compile(
    r"方案|系统|项目|对比|分析|规划|设计|完整|全面|多个|分别|架构|调研")
_XHANGGE_SIMPLE_MAX_LEN = 40

# 向量层阈值（bge-m3 余弦相似度经验值）
XHANGGE_ROUTE_EMB_THRESHOLD = 0.72
XHANGGE_ROUTE_EMB_MARGIN = 0.04
_XHANGGE_EMBED_TIMEOUT = 10

_XHANGGE_EXECUTIONS = ("react", "workflow", "plan_execute", "hybrid")
_XHANGGE_COLLABS = ("linear", "parallel", "dynamic")


# ============================================================
# 复杂度与规则
# ============================================================
def xhangge_task_complexity(text):
    """粗估任务复杂度：0 简单 / 1 有点复杂 / 2+ 明显复杂（最大 3）。"""
    text = text or ""
    score = 0
    if len(text) > 120:
        score += 1
    if len(text) > 300:
        score += 1
    if len(_XHANGGE_STEP_MARKERS.findall(text)) >= 2:
        score += 1
    if _XHANGGE_COMPLEX_WORDS.search(text):
        score += 1
    return min(score, 3)


def xhangge_rule_workflow(text, domain="general"):
    """规则层：返回命中的 workflow 名，没命中返回 None。"""
    text = text or ""
    if domain == "coding" and _XHANGGE_CODING_LEARN.search(text):
        return "coding_learning"
    for name, pattern in _XHANGGE_RULES:
        if pattern.search(text):
            return name
    return None


def _default_agent(domain):
    return "coding" if domain == "coding" else "general"


# ============================================================
# 向量层
# ============================================================
_XHANGGE_EMB_CACHE = {"obj": None, "vecs": {}}


def _xhangge_default_embedder():
    """默认向量化器（本地 bge-m3）；Ollama 不在就返回 None（跳过向量层）。"""
    from services import xhangge_kb_service as kb

    if not kb._xhangge_ollama_alive():
        return None
    return kb._xhangge_make_embedding()


def _xhangge_embed_texts(embedder, texts):
    """兼容三种向量化器：get_text_embedding_batch / get_text_embedding / 可调用对象。"""
    if hasattr(embedder, "get_text_embedding_batch"):
        return list(embedder.get_text_embedding_batch(list(texts)))
    if hasattr(embedder, "get_text_embedding"):
        return [embedder.get_text_embedding(t) for t in texts]
    if callable(embedder):
        return list(embedder(list(texts)))
    raise TypeError("embedder 不支持的类型")


def _xhangge_cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _xhangge_candidates():
    """向量层候选：("workflow"|"agent", 名字, 描述文本)。"""
    items = [("workflow", name, f"{title}：{desc}")
             for name, (title, desc, _agent) in XHANGGE_WORKFLOWS.items()]
    items += [("agent", spec.name, f"{spec.title}：{spec.description}")
              for spec in xhangge_list_agents(include_roles=False)]
    return items


def _xhangge_vector_scores(embedder, goal):
    """同步计算：返回按相似度降序的 [(score, kind, name)]。候选向量按向量化器缓存。"""
    cands = _xhangge_candidates()
    cache = _XHANGGE_EMB_CACHE
    if cache["obj"] is not embedder:
        cache["obj"], cache["vecs"] = embedder, {}
    missing = [c[2] for c in cands if c[2] not in cache["vecs"]]
    vectors = _xhangge_embed_texts(embedder, [goal] + missing)
    for text, vec in zip(missing, vectors[1:]):
        cache["vecs"][text] = vec
    goal_vec = vectors[0]
    scored = [(_xhangge_cosine(goal_vec, cache["vecs"][text]), kind, name)
              for kind, name, text in cands]
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


async def _xhangge_vector_layer(ctx, goal, embedder):
    """向量层：返回 (top3 列表, 是否高置信)；任何失败返回 (None, False)。"""
    loop = asyncio.get_running_loop()
    try:
        if embedder is None:
            embedder = await asyncio.wait_for(
                loop.run_in_executor(None, _xhangge_default_embedder), _XHANGGE_EMBED_TIMEOUT)
        if embedder is None:
            ctx.event("route", layer="embedding", skipped=True,
                      reason="向量化器不可用（Ollama 没开？）喵")
            return None, False
        scored = await asyncio.wait_for(
            loop.run_in_executor(None, _xhangge_vector_scores, embedder, goal),
            _XHANGGE_EMBED_TIMEOUT)
    except Exception as e:
        ctx.event("route", layer="embedding", skipped=True,
                  reason=f"向量匹配失败喵：{type(e).__name__}")
        return None, False
    top = scored[:3]
    second = top[1][0] if len(top) > 1 else 0.0
    confident = bool(top) and top[0][0] >= XHANGGE_ROUTE_EMB_THRESHOLD and \
        top[0][0] - second >= XHANGGE_ROUTE_EMB_MARGIN
    ctx.event("route", layer="embedding", confident=confident,
              top=[{"kind": k, "name": n, "score": round(s, 4)} for s, k, n in top])
    return top, confident


# ============================================================
# LLM 层
# ============================================================
_XHANGGE_ROUTER_SYSTEM = "你是雪花喵 Agent 的任务路由器。只输出一个 JSON 对象，不要任何解释。"


def _xhangge_router_prompt(ctx, goal, tier, complexity, hint):
    agents = "\n".join(f"- {s.name}：{s.description}" for s in xhangge_list_agents())
    flows = "\n".join(f"- {n}：{d}" for n, (_t, d, _a) in XHANGGE_WORKFLOWS.items())
    return (
        f"用户请求：{goal}\n领域：{ctx.domain}；档位：{tier}；粗估复杂度：{complexity}（0-3）\n"
        f"{('向量匹配提示：' + hint) if hint else ''}\n\n"
        f"可用 agent：\n{agents}\n\n可用 workflow：\n{flows}\n\n"
        "请决定执行方式，输出 JSON：\n"
        '{"execution": "react|workflow|plan_execute|hybrid", "multi_agent": true/false, '
        '"collab_mode": "linear|parallel|dynamic", "agents": ["agent 名"], '
        '"workflow": "workflow 名或 null", "tools": ["预计用到的工具名"], '
        '"reflection": true/false, "reason": "一句中文理由"}\n'
        "原则：简单问题用 react 单 agent；匹配某个 workflow 的用 workflow；"
        "需要多步且步骤间有依赖的用 plan_execute；只有确实需要多种专长协作时才 multi_agent。"
    )


def _xhangge_plan_from_llm(data, domain):
    """把模型输出的 JSON 规整成 XhanggeRoutePlan（字段不合法就用默认值；非 dict 返回 None）。"""
    if not isinstance(data, dict):
        return None
    valid_agents = set(xhangge_agent_names())
    execution = str(data.get("execution") or "react").strip().lower()
    if execution not in _XHANGGE_EXECUTIONS:
        execution = "react"
    workflow = data.get("workflow")
    workflow = workflow if isinstance(workflow, str) and workflow in XHANGGE_WORKFLOWS else None
    if execution == "workflow" and workflow is None:
        execution = "react"
    raw_agents = data.get("agents") if isinstance(data.get("agents"), list) else []
    agents = [a for a in raw_agents if isinstance(a, str) and a in valid_agents]
    raw_tools = data.get("tools") if isinstance(data.get("tools"), list) else []
    collab = str(data.get("collab_mode") or "linear").strip().lower()
    return XhanggeRoutePlan(
        execution=execution,
        multi_agent=data.get("multi_agent") is True,
        collab_mode=collab if collab in _XHANGGE_COLLABS else "linear",
        agents=agents or [_default_agent(domain)],
        workflow=workflow if execution == "workflow" else None,
        tools=[t for t in raw_tools if isinstance(t, str)],
        reflection=data.get("reflection") is True,
        reason=str(data.get("reason") or "模型判断喵")[:300],
        source="llm",
    )


# ============================================================
# 档位裁剪
# ============================================================
def xhangge_clamp_route(route, tier, complexity, user_collab="auto", domain="general"):
    """按档位上限裁剪路由结果，并应用用户指定的协作模式。原地修改并返回同一个对象。"""
    tier = xhangge_normalize_tier(tier)
    notes = []
    route.tier = tier
    if route.execution not in _XHANGGE_EXECUTIONS:
        route.execution = "react"
    if route.execution == "workflow" and route.workflow not in XHANGGE_WORKFLOWS:
        route.execution, route.workflow = "react", None
    if route.execution != "workflow":
        route.workflow = None
    if route.execution in ("plan_execute", "hybrid") and \
            not xhangge_tier_allows(tier, "plan_execute"):
        route.execution = "react"
        notes.append(f"{tier} 档不支持规划执行，改为 react")

    valid = set(xhangge_agent_names())
    route.agents = [a for a in (route.agents or []) if a in valid] or [_default_agent(domain)]

    # 多 agent：档位能力 + 复杂度策略；workflow 是静态流程，不开多 agent
    want_multi = bool(route.multi_agent)
    if tier == "max" and complexity >= 2 and route.execution != "workflow":
        want_multi = True   # max 档：大多数复杂任务多 agent
    allowed = (xhangge_tier_allows(tier, "multi_agent")
               and xhangge_multi_agent_allowed(tier, complexity)
               and route.execution != "workflow")
    if want_multi and not allowed:
        notes.append(f"{tier} 档 / 复杂度 {complexity} 不开多 agent")
    route.multi_agent = bool(want_multi and allowed)
    if route.multi_agent and len(route.agents) < 2:
        route.agents = route.agents + ["reviewer"]

    # 反思：只有 max；max 档规划 / 多 agent 默认开
    if xhangge_tier_allows(tier, "reflection"):
        if route.execution in ("plan_execute", "hybrid") or route.multi_agent:
            route.reflection = True
    else:
        if route.reflection:
            notes.append(f"{tier} 档不启用反思")
        route.reflection = False

    if route.collab_mode not in _XHANGGE_COLLABS:
        route.collab_mode = "linear"
    if user_collab in _XHANGGE_COLLABS:
        route.collab_mode = user_collab
        notes.append(f"协作模式按用户设置：{user_collab}")
    if notes:
        route.reason = (route.reason + "；" if route.reason else "") + "；".join(notes)
    return route


# ============================================================
# 入口
# ============================================================
async def xhangge_route(ctx, *, embedder=None):
    """决定本次任务怎么执行，返回 XhanggeRoutePlan（任何一层失败都降级，不抛异常）。

    embedder：可注入向量化器；None 时取 ctx.extra['embedder']，再没有就用本地 bge-m3；
    ctx.extra['embedder'] 为 False 表示跳过向量层。
    """
    goal = (ctx.goal or "").strip()
    domain = ctx.domain or "general"
    tier = xhangge_normalize_tier(ctx.tier)
    complexity = xhangge_task_complexity(goal)
    route = None
    top = None
    hint = ""

    # ① 规则层
    workflow = xhangge_rule_workflow(goal, domain)
    if workflow:
        route = XhanggeRoutePlan(
            execution="workflow", workflow=workflow, agents=[XHANGGE_WORKFLOWS[workflow][2]],
            reason=f"关键词命中「{XHANGGE_WORKFLOWS[workflow][0]}」流程喵", source="rule")
    elif len(goal) <= _XHANGGE_SIMPLE_MAX_LEN and complexity == 0:
        route = XhanggeRoutePlan(
            execution="react", agents=[_default_agent(domain)],
            reason="简单问答/短指令，单 agent 直接处理喵", source="rule")
    ctx.event("route", layer="rule", hit=route is not None, complexity=complexity,
              workflow=workflow)

    # ② 向量层
    if route is None:
        if embedder is None and isinstance(ctx.extra, dict):
            embedder = ctx.extra.get("embedder")
        if embedder is False:
            ctx.event("route", layer="embedding", skipped=True, reason="向量层已禁用喵")
            confident = False
        else:
            top, confident = await _xhangge_vector_layer(ctx, goal, embedder)
        if top:
            hint = f"最像 {top[0][1]}:{top[0][2]}（相似度 {top[0][0]:.2f}）"
        if confident:
            _score, kind, name = top[0]
            if kind == "workflow":
                route = XhanggeRoutePlan(
                    execution="workflow", workflow=name, agents=[XHANGGE_WORKFLOWS[name][2]],
                    reason=f"语义最接近「{XHANGGE_WORKFLOWS[name][0]}」流程喵",
                    source="embedding")
            elif not (complexity >= 1 and xhangge_tier_allows(tier, "llm_route")):
                # 复杂任务且档位够：留给 LLM 层决定要不要规划 / 多 agent
                route = XhanggeRoutePlan(
                    execution="react", agents=[name],
                    reason=f"语义最接近 {name} agent 喵", source="embedding")

    # ③ LLM 层（仅 high / max）
    if route is None and xhangge_tier_allows(tier, "llm_route") and ctx.llm_factory is not None:
        from agent_runtime.llm import xhangge_call_llm_json

        try:
            data = await xhangge_call_llm_json(
                ctx, "router", _xhangge_router_prompt(ctx, goal, tier, complexity, hint),
                system=_XHANGGE_ROUTER_SYSTEM, default=None)
        except Exception as e:
            ctx.event("error", where="router",
                      message=f"路由模型调用失败喵：{type(e).__name__}: {e}")
            data = None
        route = _xhangge_plan_from_llm(data, domain)
        ctx.event("route", layer="llm", ok=route is not None,
                  raw=data if isinstance(data, dict) else None)

    # 兜底：按复杂度给个稳妥方案
    if route is None:
        agent = _default_agent(domain)
        if top and top[0][1] == "agent":
            agent = top[0][2]
        execution = "plan_execute" if complexity >= 2 and \
            xhangge_tier_allows(tier, "plan_execute") else "react"
        route = XhanggeRoutePlan(execution=execution, agents=[agent],
                                 reason="前几层都拿不准，按复杂度兜底喵", source="default")

    xhangge_clamp_route(route, tier, complexity, ctx.collab_mode, domain)
    ctx.event("route", layer="final", **route.to_dict())
    return route
