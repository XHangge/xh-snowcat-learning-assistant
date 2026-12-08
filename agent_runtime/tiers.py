# Author: xhangge
"""档位能力表：low / high / max 三档各自能用哪些执行方式与能力。

- low ：单 agent，ReAct 或静态 workflow（最省、最稳，本地小模型首选）
- high：+ plan_execute（动态 replan、DAG 并发），部分复杂任务可以多 agent
- max ：+ reflection 评估器，大多数复杂任务多 agent，启用并发安全（租约/检查点）

用户在设置里选的是"档位上限"，路由器最终决定的档位不会超过它。
"""

XHANGGE_TIER_ORDER = ("low", "high", "max")

# 能力名一览（供 xhangge_tier_allows 查询）
XHANGGE_TIER_FEATURES = (
    "react",          # 单 agent ReAct
    "workflow",       # 静态 workflow
    "plan_execute",   # 规划-执行
    "replan",         # 动态重规划
    "dag_parallel",   # 计划步骤 DAG 并发
    "multi_agent",    # 多 agent 协作
    "llm_route",      # 路由第三层：让模型判断执行方式
    "reflection",     # 关键步骤评估器
    "safety",         # 并发安全（agent_safety）
)

# 每档的完整能力描述
XHANGGE_TIER_CAPS = {
    "low": {
        "features": {"react", "workflow"},
        # 多 agent 策略：none=不允许 / complex_some=仅明显复杂任务 / complex_most=大多数复杂任务
        "multi_agent_policy": "none",
        "max_steps_scale": 1.0,
        "label": "low 喵（单 agent，省电模式）",
    },
    "high": {
        "features": {"react", "workflow", "plan_execute", "replan", "dag_parallel",
                     "multi_agent", "llm_route"},
        "multi_agent_policy": "complex_some",
        "max_steps_scale": 1.5,
        "label": "high 喵（规划执行 + 部分多 agent）",
    },
    "max": {
        "features": set(XHANGGE_TIER_FEATURES),
        "multi_agent_policy": "complex_most",
        "max_steps_scale": 2.0,
        "label": "max 喵（反思评估 + 多 agent + 并发安全）",
    },
}


def xhangge_normalize_tier(tier):
    """把任意输入规整成合法档位名；认不出来一律当 low（安全优先）。"""
    value = str(tier or "").strip().lower()
    return value if value in XHANGGE_TIER_ORDER else "low"


def xhangge_tier_rank(tier):
    """档位序号：low=0 / high=1 / max=2。"""
    return XHANGGE_TIER_ORDER.index(xhangge_normalize_tier(tier))


def xhangge_cap_tier(requested, user_cap):
    """取 requested 与 user_cap 中较低的一档（实际档位不能超过用户上限）。"""
    req = xhangge_normalize_tier(requested)
    cap = xhangge_normalize_tier(user_cap)
    return req if xhangge_tier_rank(req) <= xhangge_tier_rank(cap) else cap


def xhangge_tier_allows(tier, feature):
    """某档位是否具备某项能力（未知能力名返回 False）。"""
    caps = XHANGGE_TIER_CAPS[xhangge_normalize_tier(tier)]
    return feature in caps["features"]


def xhangge_tier_caps(tier):
    """返回档位能力字典的副本（调用方随便改不会污染全局表）。"""
    caps = XHANGGE_TIER_CAPS[xhangge_normalize_tier(tier)]
    return {**caps, "features": set(caps["features"])}


def xhangge_multi_agent_allowed(tier, complexity):
    """按档位策略判断这次能不能开多 agent。

    complexity：任务复杂度评分（0=简单，1=有点复杂，2+=明显复杂），由路由器估算。
    - low ：永远不行
    - high：只有明显复杂（>=2）才行
    - max ：有点复杂（>=1）就行
    """
    policy = XHANGGE_TIER_CAPS[xhangge_normalize_tier(tier)]["multi_agent_policy"]
    if policy == "complex_some":
        return complexity >= 2
    if policy == "complex_most":
        return complexity >= 1
    return False
