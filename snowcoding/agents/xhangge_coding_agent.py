# Author: xhangge
"""snowcoding 回合制教学 agent。

复用现有 Agent 的 Qt 信号、人机确认（HITL）等待机制（继承 XhanggeAgentWorker），
只替换三样东西：教学系统提示词、snowcoding 工具集、HITL 工具集合。

回合制（像 Claude Code）：每条用户消息触发一次 agent run，其中可多次调用工具
（读/写文件、按需加载脚手架、跑测试），产出最终回答后停下，等用户下一条消息。
教学对话历史作为真实上下文带入（教学需要记住讲过什么），由系统提示词的
"真实为王"规则约束不许谎报工具结果。
"""

from PySide6.QtCore import Signal

from services.xhangge_agent_service import XhanggeAgentWorker
from snowcoding.prompts import build_snowcoding_system_prompt
from snowcoding.skills.registry import xhangge_skills_catalog_text
from snowcoding.tools.builder import (
    XHANGGE_SNOWCODING_HITL_TOOLS,
    xhangge_build_coding_tools,
)

# 教学对话最多带入多少条历史（控制上下文长度）
_XHANGGE_SNOWCODING_CONTEXT = 20


class XhanggeSnowcodingWorker(XhanggeAgentWorker):
    """在后台线程里跑一轮 snowcoding 教学。"""

    # 进度（大纲/章节）变化：界面据此刷新进度条
    course_updated = Signal()

    # 复用父类的 HITL 弹窗标签，补上本模式工具的中文名
    _XHANGGE_HITL_LABELS = {
        "xhangge_delete_file": "🗑 删除文件",
        "xhangge_run_command": "⌨️ 编译/跑测试",
    }

    def __init__(self, db, session_id, api_messages, settings, course, project_dir,
                 parent=None):
        super().__init__(db, session_id, api_messages, settings, parent)
        self.course = course
        self.project_dir = project_dir

    # ---------------- 进度回写回调（工具里调） ----------------
    def _save_outline(self, title, chapters):
        self.db.xhangge_save_course_outline(self.session_id, title, chapters)
        self.course_updated.emit()

    def _set_chapter(self, index):
        ok = self.db.xhangge_set_course_chapter(self.session_id, index)
        if ok:
            self.course_updated.emit()
        return ok

    # ---------------- 线程主体（覆盖父类，换提示词/工具/HITL） ----------------
    async def _xhangge_run_agent(self):
        from langchain.agents import create_agent
        from langchain.agents.middleware import HumanInTheLoopMiddleware
        from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command
        from services.xhangge_llm_router import xhangge_get_llm

        from agent_context.builder import (
            build_agent_middlewares,
            xhangge_decorate_user_text,
        )

        system_prompt = build_snowcoding_system_prompt(
            self.settings.get("username", ""),
            self.course,
            xhangge_skills_catalog_text(),
            self.project_dir,
        )

        # 教学需要连贯记忆：把最近若干条历史作为真实对话带入
        recent = self.api_messages[-_XHANGGE_SNOWCODING_CONTEXT:]
        lc_messages = []
        for i, m in enumerate(recent):
            content = m.get("content", "")
            if m.get("role") == "user":
                # 只给最后一条（本轮）加时间戳/系统状态，历史保持原样稳定缓存
                if i == len(recent) - 1:
                    content = xhangge_decorate_user_text(
                        content, self.settings, self.project_dir or None
                    )
                lc_messages.append(HumanMessage(content=content))
            else:
                lc_messages.append(AIMessage(content=content))
        if not lc_messages:
            lc_messages = [HumanMessage(content="你好喵")]

        # temperature=0.2：教学要稳，但不要像批改那样完全死板
        llm = xhangge_get_llm(self.db, fresh=True, temperature=0.2)
        tools = xhangge_build_coding_tools(
            self.settings,
            self.project_dir,
            self._xhangge_report_step,
            self._save_outline,
            self._set_chapter,
        )
        hitl = HumanInTheLoopMiddleware(
            {name: True for name in XHANGGE_SNOWCODING_HITL_TOOLS}
        )
        middleware = [hitl] + build_agent_middlewares(
            self.settings, model=llm, work_dir=self.project_dir or None
        )
        agent = create_agent(
            llm,
            tools,
            system_prompt=system_prompt,
            middleware=middleware,
            checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": f"xhangge-snowcoding-{self.session_id}"}}

        inputs = {"messages": lc_messages}
        answer_text = ""
        while True:
            interrupt_info = None
            async for mode, chunk in agent.astream(
                inputs, config, stream_mode=["messages", "updates"]
            ):
                if mode == "messages":
                    msg, _meta = chunk
                    if isinstance(msg, AIMessageChunk):
                        content = getattr(msg, "content", "")
                        if isinstance(content, str) and content:
                            if not getattr(msg, "tool_call_chunks", None):
                                answer_text += content
                                self.chunk_received.emit(content)
                elif mode == "updates":
                    if isinstance(chunk, dict) and "__interrupt__" in chunk:
                        for intr in chunk["__interrupt__"]:
                            interrupt_info = intr

            if self._stop_requested:
                break

            if interrupt_info is not None:
                decision = await self._xhangge_ask_human(interrupt_info)
                if decision is None:
                    decision = {
                        "decisions": [{"type": "reject", "message": "用户没有确认喵"}]
                    }
                inputs = Command(resume=decision)
                continue

            break

        self.stream_finished.emit(answer_text)
