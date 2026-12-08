# Author: xhangge
"""单 agent ReAct 执行：按 XhanggeAgentSpec 用 create_agent 跑一个子 agent。

要点：
- 工具 = ctx.tools_factory(领域, 工具名)；HITL 只拦本次工具里真正存在的高危工具
- middleware = [HITL] + 五状态栏/五层压缩 + [模型并发闸门] + [工具轨迹]
- 系统提示 = agent 人设 + extra_system + 经验教训；Agent State 放在用户消息末尾
- general 领域：历史打包进系统提示词做背景（防止模型照着历史"谎报完成"）
- coding 领域：历史作为真实对话带入，并使用 snowcoding 教学提示词
- astream 循环处理 HITL 中断：逐个 action 请用户确认 → approve / reject 恢复
"""

import sys
import time
import uuid

from langchain.agents.middleware import AgentMiddleware

from agent_runtime.agents import xhangge_get_agent_spec
from agent_runtime.llm import _xhangge_reasoning_of, _xhangge_strip_think
from agent_runtime.tiers import xhangge_cap_tier, xhangge_normalize_tier
from agent_runtime.trace import XhanggeToolTraceMiddleware

# 历史带入的条数 / 字数上限
_XHANGGE_BACKGROUND_MSGS = 10
_XHANGGE_BACKGROUND_CHARS = 4000
_XHANGGE_STEP_BACKGROUND_CHARS = 2000
_XHANGGE_CODING_HISTORY = 20

# 兜底的 HITL 中文标签（正式标签从 worker 类上取）
_XHANGGE_DEFAULT_HITL_LABELS = {
    "xhangge_write_file": "✏️ 写入/修改文件",
    "xhangge_delete_file": "🗑 删除文件",
    "xhangge_run_command": "⌨️ 执行命令",
}


class XhanggeLLMGateMiddleware(AgentMiddleware):
    """模型并发闸门：每次模型调用都先拿 ctx.llm_semaphore（本地模型=1，避免并行步骤挤爆 Ollama）。"""

    def __init__(self, semaphore):
        super().__init__()
        self.semaphore = semaphore

    def wrap_model_call(self, request, handler):
        return handler(request)

    async def awrap_model_call(self, request, handler):
        if self.semaphore is None:
            return await handler(request)
        async with self.semaphore:
            return await handler(request)


def _xhangge_effective_tier(ctx):
    """实际档位：路由给的档位，但不超过用户上限。"""
    cap = xhangge_normalize_tier(getattr(ctx, "tier", "low"))
    route = getattr(ctx, "route", None)
    if route is not None and getattr(route, "tier", None):
        return xhangge_cap_tier(route.tier, cap)
    return cap


def _xhangge_hitl_labels(domain):
    labels = dict(_XHANGGE_DEFAULT_HITL_LABELS)
    try:
        from services.xhangge_agent_service import XhanggeAgentWorker

        labels.update(XhanggeAgentWorker._XHANGGE_HITL_LABELS)
    except Exception:
        pass
    if domain == "coding":
        try:
            from snowcoding.agents.xhangge_coding_agent import XhanggeSnowcodingWorker

            labels.update(XhanggeSnowcodingWorker._XHANGGE_HITL_LABELS)
        except Exception:
            pass
    return labels


def _xhangge_action_view(action, labels):
    """把一个 HITL action_request 变成 (工具名, 中文标签, 目标, 预览)。"""
    name = action.get("name", "未知工具") if isinstance(action, dict) else "未知工具"
    args = (action.get("args") if isinstance(action, dict) else None) or {}
    if name == "xhangge_write_file":
        target, preview = str(args.get("path", "")), str(args.get("content", ""))[:600]
    elif name == "xhangge_delete_file":
        target, preview = str(args.get("path", "")), ""
    elif name == "xhangge_run_command":
        target, preview = str(args.get("command", "")), "将在工作目录里执行喵"
    else:
        target, preview = str(args)[:300], ""
    return name, labels.get(name, name), target, preview


async def _xhangge_decide(ctx, interrupt, labels, agent_name, step_id):
    """对一个中断里的每个 action 逐个请用户确认，返回恢复载荷 {"decisions": [...]}。"""
    value = getattr(interrupt, "value", None)
    actions = (value.get("action_requests") if isinstance(value, dict) else None) or []
    decisions = []
    for action in actions:
        name, label, target, preview = _xhangge_action_view(action, labels)
        approved = False if ctx.is_cancelled() else await ctx.ask(label, target, preview)
        ctx.event("tool_call", agent=agent_name, step_id=step_id, tool=name,
                  hitl=True, approved=bool(approved), target=target)
        try:
            ctx.report_step("hitl_ok" if approved else "hitl_no",
                            f"{label}：用户{'同意' if approved else '拒绝'}了喵")
        except Exception:
            pass
        if approved:
            decisions.append({"type": "approve"})
        else:
            decisions.append({"type": "reject", "message": "用户不同意喵，请换个方案或说明原因"})
    if not decisions:
        decisions = [{"type": "reject", "message": "没法确认喵"}]
    return {"decisions": decisions}


# ============================================================
# 提示词与消息
# ============================================================
def _xhangge_is_coding_main(ctx, spec):
    """coding 领域的主 coding agent：用 snowcoding 教学提示词 + 真实对话历史。"""
    return getattr(ctx, "domain", "general") == "coding" and spec.name == "coding"


def _xhangge_background(history, limit_chars):
    lines = []
    for m in (history or [])[-_XHANGGE_BACKGROUND_MSGS:]:
        who = "用户" if m.get("role") == "user" else "雪花喵"
        lines.append(f"{who}：{m.get('content', '')}")
    return "\n".join(lines)[-limit_chars:]


def _xhangge_system_prompt(ctx, spec, extra_system, top_level):
    settings = ctx.settings or {}
    username = settings.get("username", "")
    parts = []
    if _xhangge_is_coding_main(ctx, spec):
        try:
            from snowcoding.prompts import build_snowcoding_system_prompt
            from snowcoding.skills.registry import xhangge_skills_catalog_text

            parts.append(build_snowcoding_system_prompt(
                username, ctx.course, xhangge_skills_catalog_text(), ctx.work_dir))
        except Exception as e:
            ctx.event("error", where="runner.prompt", message=f"snowcoding 提示词构造失败：{e}")
    elif spec.name == "general" and top_level:
        # 通用主 agent：沿用现有 Agent 模式的人设 + 任务书 + 自进化笔记
        try:
            from config.xhangge_prompts import build_agent_system_prompt
            from services.xhangge_agent_service import xhangge_load_agent_notes

            parts.append(build_agent_system_prompt(
                username, agent_notes=xhangge_load_agent_notes(), max_steps=spec.max_steps))
        except Exception as e:
            ctx.event("error", where="runner.prompt", message=f"Agent 提示词构造失败：{e}")
    elif username:
        parts.append(f"用户的昵称是「{username}」。")
    parts.append(spec.system_prompt)
    if sys.platform == "darwin":
        parts.append("运行环境为 macOS，命令工具使用 /bin/sh（POSIX shell）；路径可能含空格和中文，"
                     "请正确引用；不要假定外部 python/pip 等工具一定存在。")
    if extra_system:
        parts.append(extra_system)
    # 挂着的 skill：说明 + 目录位置（每个 agent 都带上，子步骤也要按 skill 的规矩做事）
    if getattr(ctx, "skill_context", None):
        parts.append(str(ctx.skill_context))
    lessons = (ctx.extra or {}).get("lessons") if isinstance(ctx.extra, dict) else None
    if lessons:
        parts.append("【过往经验教训（参考，情况变了别硬套喵）】\n" + str(lessons))
    # 历史作为背景（coding 主 agent 例外：它走真实对话）
    if ctx.history and not (_xhangge_is_coding_main(ctx, spec) and top_level):
        limit = _XHANGGE_BACKGROUND_CHARS if top_level else _XHANGGE_STEP_BACKGROUND_CHARS
        background = _xhangge_background(ctx.history, limit)
        if background:
            parts.append("【之前的对话记录（只做背景参考，不是让你复述它）】\n" + background)
    return "\n\n".join(p for p in parts if p)


def _xhangge_user_text(ctx, task_text):
    """本轮任务文本 + 记忆上下文（紧邻的独立段落）+ 实时 Agent State（放最后）。"""
    parts = [task_text or ""]
    if ctx.memory_context:
        parts.append(str(ctx.memory_context))
    state = getattr(ctx, "state", None)
    if state is not None:
        try:
            parts.append(state.snapshot_text())
        except Exception:
            pass
    return "\n\n".join(p for p in parts if p)


def _xhangge_messages(ctx, spec, task_text, top_level):
    from langchain_core.messages import AIMessage, HumanMessage

    messages = []
    if _xhangge_is_coding_main(ctx, spec) and top_level:
        for m in (ctx.history or [])[-(_XHANGGE_CODING_HISTORY - 1):]:
            content = m.get("content", "")
            if not content:
                continue
            if m.get("role") == "user":
                messages.append(HumanMessage(content=content))
            else:
                messages.append(AIMessage(content=content))
    messages.append(HumanMessage(content=_xhangge_user_text(ctx, task_text)))
    return messages


def _xhangge_tools(ctx, tool_names, spec):
    names = tool_names if tool_names else spec.tools
    if ctx.tools_factory is None:
        return []
    try:
        return list(ctx.tools_factory(ctx.domain, names) or [])
    except Exception as e:
        ctx.event("error", where="runner.tools", agent=spec.name,
                  message=f"工具构造失败喵：{type(e).__name__}: {e}")
        return []


# ============================================================
# 入口
# ============================================================
async def xhangge_run_agent(ctx, agent_name, task_text, *, tool_names=None, extra_system="",
                            step_id=None, stream=False):
    """跑一个 ReAct 子 agent，返回最终回答文本。

    stream=True：模型吐出的文字经 ctx.emit_text 实时流出（返回值即已流出的文本）；
    stream=False：不流出，只返回最终回答（供规划/编排汇总）。
    异常会记 error 轨迹后向上抛（交给调用方的失败处理）。
    """
    from langchain.agents import create_agent
    from langchain.agents.middleware import HumanInTheLoopMiddleware
    from langchain_core.messages import AIMessage, AIMessageChunk
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    spec = xhangge_get_agent_spec(agent_name, _xhangge_effective_tier(ctx))
    name = spec.name
    top_level = step_id is None
    if ctx.is_cancelled():
        return ""
    started = time.time()

    model = ctx.llm_factory(temperature=spec.temperature, streaming=bool(stream))
    tools = _xhangge_tools(ctx, tool_names, spec)
    tool_set = {getattr(t, "name", "") for t in tools}
    hitl_names = sorted(n for n in (ctx.hitl_tool_names or ()) if n in tool_set)

    middleware = []
    if hitl_names:
        middleware.append(HumanInTheLoopMiddleware({n: True for n in hitl_names}))
    try:
        from agent_context.builder import build_agent_middlewares

        middleware += build_agent_middlewares(ctx.settings or {}, model=model,
                                              work_dir=ctx.work_dir or None)
    except Exception as e:
        ctx.event("error", where="runner.middleware", agent=name,
                  message=f"上下文管理中间件不可用，跳过喵：{type(e).__name__}: {e}")
    middleware.append(XhanggeLLMGateMiddleware(ctx.llm_semaphore))
    middleware.append(XhanggeToolTraceMiddleware(ctx, name, step_id))

    system_prompt = _xhangge_system_prompt(ctx, spec, extra_system, top_level)
    messages = _xhangge_messages(ctx, spec, task_text, top_level)
    agent = create_agent(model, tools, system_prompt=system_prompt,
                         middleware=middleware, checkpointer=InMemorySaver())
    config = {
        "configurable": {"thread_id": f"xhangge-rt-{ctx.run_id}-{step_id or 'main'}-"
                                      f"{name}-{uuid.uuid4().hex[:8]}"},
        "recursion_limit": spec.max_steps * 4 + 20,
    }
    ctx.event("agent_input", agent=name, step_id=step_id, task=task_text,
              tools=sorted(tool_set), hitl=hitl_names, tier=spec.tier,
              system_preview=system_prompt[:1500], user_text=messages[-1].content)

    labels = _xhangge_hitl_labels(ctx.domain)
    inputs = {"messages": messages}
    streamed, chunk_reasoning, msg_reasoning = [], [], []
    final_text = ""
    interrupts_total = 0
    cancelled = False
    try:
        while True:
            interrupts = []
            async for mode, chunk in agent.astream(inputs, config,
                                                   stream_mode=["messages", "updates"]):
                if ctx.is_cancelled():
                    cancelled = True
                    break
                if mode == "messages":
                    msg, meta = chunk
                    node = (meta or {}).get("langgraph_node") if isinstance(meta, dict) else None
                    if node not in (None, "model"):
                        continue   # 压缩摘要等中间件内部的模型调用不流给用户
                    if isinstance(msg, AIMessageChunk):
                        extra = getattr(msg, "additional_kwargs", None) or {}
                        if isinstance(extra.get("reasoning_content"), str):
                            chunk_reasoning.append(extra["reasoning_content"])
                        content = msg.content
                        if isinstance(content, str) and content and not msg.tool_call_chunks:
                            streamed.append(content)
                            if stream:
                                ctx.emit_text(content)
                    elif isinstance(msg, AIMessage) and not msg.tool_calls:
                        # 不支持流式的模型：整条消息一次性到达
                        content = _xhangge_strip_think(msg.content) \
                            if isinstance(msg.content, str) else ""
                        if content:
                            streamed.append(content)
                            if stream:
                                ctx.emit_text(content)
                elif mode == "updates" and isinstance(chunk, dict):
                    if "__interrupt__" in chunk:
                        interrupts.extend(chunk["__interrupt__"] or [])
                        continue
                    for node_name, update in chunk.items():
                        msgs = update.get("messages") if isinstance(update, dict) else None
                        for m in msgs or []:
                            if not isinstance(m, AIMessage) or node_name != "model":
                                continue
                            reasoning = _xhangge_reasoning_of(m)
                            if reasoning:
                                msg_reasoning.append(reasoning)
                            if not m.tool_calls and isinstance(m.content, str):
                                final_text = _xhangge_strip_think(m.content)
            if cancelled or ctx.is_cancelled():
                cancelled = True
                break
            if not interrupts:
                break
            interrupts_total += len(interrupts)
            payloads = [await _xhangge_decide(ctx, i, labels, name, step_id) for i in interrupts]
            if ctx.is_cancelled():
                cancelled = True
                break
            if len(interrupts) == 1:
                inputs = Command(resume=payloads[0])
            else:
                inputs = Command(resume={i.id: p for i, p in zip(interrupts, payloads)})
    except Exception as e:
        ctx.event("error", where="runner", agent=name, step_id=step_id,
                  message=f"{type(e).__name__}: {e}")
        raise

    reasoning = "".join(chunk_reasoning).strip() or "\n\n".join(msg_reasoning).strip()
    if reasoning:
        ctx.event("reasoning", agent=name, step_id=step_id, purpose=f"agent:{name}",
                  text=reasoning)

    streamed_text = _xhangge_strip_think("".join(streamed))
    if stream:
        answer = streamed_text or final_text
        if not streamed_text and final_text:
            ctx.emit_text(final_text)   # 兜底：什么都没流出时把最终回答补发出去
    else:
        answer = final_text or streamed_text
    ctx.event("agent_output", agent=name, step_id=step_id, text=answer,
              seconds=round(time.time() - started, 2), interrupts=interrupts_total,
              cancelled=cancelled)
    return answer
