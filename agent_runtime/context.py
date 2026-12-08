# Author: xhangge
"""运行上下文与共享数据结构 —— agent_runtime 各模块之间的公共契约。

任何模块都只通过 XhanggeRunContext 与外界交互：发文本、发步骤卡片、发计划、
记轨迹、请用户确认、调模型、取工具。这样规划/编排/反思等模块可以单独测试
（测试里传一个桩上下文即可）。
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional


# ============================================================
# 路由结果
# ============================================================
@dataclass
class XhanggeRoutePlan:
    """路由器的决定：怎么执行这次任务。"""

    execution: str = "react"          # react / workflow / plan_execute / hybrid
    multi_agent: bool = False         # 是否启用多 agent
    collab_mode: str = "linear"       # linear / parallel / dynamic（multi_agent=True 时有效）
    agents: List[str] = field(default_factory=list)   # 参与的领域 agent 名
    workflow: Optional[str] = None    # execution=workflow 时的 workflow 名
    tools: List[str] = field(default_factory=list)    # 预计需要的工具名
    reflection: bool = False          # 是否在关键步骤启用评估器（仅 max）
    tier: str = "low"                 # 实际使用的档位（≤ 用户选的上限）
    reason: str = ""                  # 路由理由（写入轨迹，界面可见）
    source: str = "rule"              # rule / embedding / llm：哪一层做出的决定

    def to_dict(self):
        return dict(self.__dict__)


# ============================================================
# 计划步骤（plan-and-execute / workflow 共用）
# ============================================================
@dataclass
class XhanggePlanStep:
    step_id: str                      # 稳定编号，如 "s1"
    description: str                  # 这一步要做什么
    agent: str = "general"            # 负责的领域 agent
    depends_on: List[str] = field(default_factory=list)
    expected_output: str = ""         # 预期产出
    critical: bool = False            # 关键步骤：max 档会做评估
    tools: List[str] = field(default_factory=list)   # 允许的工具（空=该 agent 默认）
    status: str = "pending"           # pending / running / done / failed / skipped
    result: str = ""
    attempts: int = 0
    error: str = ""

    def to_dict(self):
        return dict(self.__dict__)


# ============================================================
# 运行上下文
# ============================================================
@dataclass
class XhanggeRunContext:
    """一次 Agent 运行的全部上下文（由 worker 构造，传给所有子模块）。"""

    db: Any
    session_id: int
    settings: Dict[str, Any]
    goal: str                                   # 用户本轮原始请求
    run_id: str
    domain: str = "general"                     # general / coding
    tier: str = "low"                           # 用户选的档位上限
    collab_mode: str = "auto"                   # auto / linear / parallel / dynamic
    history: List[Dict[str, Any]] = field(default_factory=list)  # 近期消息 [{role, content}]
    work_dir: Optional[str] = None              # Agent 工作目录 / snowcoding 项目目录
    course: Any = None                          # snowcoding 课程状态（coding 领域）
    memory_context: Optional[str] = None        # 记忆系统给的上下文（紧邻本轮问题）
    skill_context: Optional[str] = None         # 本会话挂着的 skill 说明（「/skill名」调用后带上）
    route: Optional[XhanggeRoutePlan] = None

    # ---- 与界面 / 外界交互的回调（worker 注入；测试可传桩）----
    emit_text: Callable[[str], None] = lambda text: None          # 流式回答文本
    report_step: Callable[[str, str], None] = lambda icon, text: None  # 步骤卡片
    emit_plan: Callable[[dict], None] = lambda plan: None         # 计划/DAG 状态
    emit_run_info: Callable[[dict], None] = lambda info: None     # 模式/agent 信息
    confirm: Callable[[str, str, str], Awaitable[bool]] = None    # 通用人工确认（串行化）
    is_cancelled: Callable[[], bool] = lambda: False

    # ---- 资源 ----
    trace: Any = None            # agent_runtime.trace.XhanggeTraceRecorder
    state: Any = None            # agent_runtime.state.XhanggeAgentStateTracker
    safety: Any = None           # agent_safety 协调器（仅 max 档）
    llm_factory: Callable[..., Any] = None      # llm_factory(temperature=0, streaming=False) -> ChatModel
    tools_factory: Callable[..., list] = None   # tools_factory(domain, tool_names=None) -> [BaseTool]
    hitl_tool_names: set = field(default_factory=set)
    llm_semaphore: Optional[asyncio.Semaphore] = None   # 并发模型调用闸门（本地=1）
    extra: Dict[str, Any] = field(default_factory=dict)  # 模块间临时共享

    def event(self, kind, **data):
        """记一条轨迹事件（trace 不存在时静默）。"""
        if self.trace is not None:
            try:
                self.trace.event(kind, **data)
            except Exception:
                pass

    async def ask(self, label, target, preview=""):
        """请用户确认；无确认通道时默认拒绝（安全优先）。"""
        if self.confirm is None:
            return False
        try:
            return bool(await self.confirm(label, target, preview))
        except Exception:
            return False
