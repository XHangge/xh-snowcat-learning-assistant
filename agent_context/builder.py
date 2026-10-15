# Author: xhangge
"""把五状态栏 + 五层压缩按设置里的开关，组装成 LangChain middleware 列表。"""

from agent_context import status as st
from agent_context.compaction import build_compaction_middlewares


def xhangge_decorate_user_text(text, settings, work_dir=None):
    """构造 Agent 的用户消息时调用：按开关加时间戳前缀 / 追加系统状态。

    放在消息构造处而非 middleware：一次运行的多轮工具调用里前缀稳定，不反复击穿 KV Cache。
    """
    status = settings.get("agent_status", {}) or {}
    parts = []
    if status.get("timestamp", True):
        parts.append(st.xhangge_now_prefix())
    parts.append(text or "")
    body = " ".join(p for p in parts if p)
    if status.get("system_state", True):
        body = body + "\n\n" + st.xhangge_build_system_state(work_dir)
    return body


def build_agent_middlewares(settings, model=None, work_dir=None):
    """按开关返回状态栏 + 压缩的 middleware 列表（不含 HITL，调用方自己加）。

    参数：
        settings —— 完整设置字典
        model    —— 摘要压缩用的 ChatModel（可为 None，则不启用摘要）
        work_dir —— 工作目录
    """
    status = settings.get("agent_status", {}) or {}
    mws = []

    # 状态栏（工具侧）：详细错误要放在最外层，先于计数/时间戳捕获异常
    if status.get("detailed_error", True):
        mws.append(st.XhanggeDetailedErrorMiddleware())
    if status.get("tool_counter", True):
        mws.append(st.XhanggeToolCounterMiddleware())
    if status.get("timestamp", True):
        mws.append(st.XhanggeTimestampMiddleware())

    # TODO 列表：直接用 LangChain 内置（提供 write_todos 工具 + 外部记忆）
    if status.get("todo", True):
        try:
            from langchain.agents.middleware import TodoListMiddleware

            mws.append(TodoListMiddleware())
        except Exception:
            pass

    # 压缩层
    mws.extend(build_compaction_middlewares(settings, model, work_dir))
    return mws
