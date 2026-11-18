# Author: xhangge
"""agent_runtime 核心部分测试（不联网、不连 Ollama、只用临时目录）。

运行：QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest tests.test_agent_runtime_core -v
"""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from agent_runtime import agents as rt_agents
from agent_runtime import reminders as rt_reminders
from agent_runtime import router as rt_router
from agent_runtime import tiers as rt_tiers
from agent_runtime.context import XhanggeRoutePlan, XhanggeRunContext
from agent_runtime.state import XhanggeAgentStateTracker, xhangge_redact, xhangge_redact_obj
from agent_runtime.trace import (
    XhanggeToolTraceMiddleware,
    XhanggeTraceRecorder,
    XhanggeTraceStore,
)

# 所有状态栏 / 压缩开关都关掉：测试只关心运行时本身
_QUIET_SETTINGS = {
    "username": "测试喵",
    "agent_status": {k: False for k in ("timestamp", "tool_counter", "todo",
                                        "detailed_error", "system_state")},
    "agent_compaction": {k: False for k in ("tool_result_budget", "noise_deletion",
                                            "api_layer", "archival_summary",
                                            "full_compression")},
}


# ============================================================
# 桩：模型 / 向量化器 / 轨迹 / 上下文
# ============================================================
class XhanggeStubChatModel(BaseChatModel):
    """桩模型：按消息内容决定返回工具调用还是最终文本。

    - script：可调用 (messages) -> AIMessage；默认"第一次调 tool_name，拿到工具结果后收尾"
    - 每次调用的消息都记在 calls 里，方便断言系统提示词 / 用户消息的内容
    """

    tool_name: str = ""
    tool_args: dict = {}
    final_text: str = "完成啦喵"
    reply_text: str = ""
    calls: list = []

    @property
    def _llm_type(self):
        return "xhangge-stub"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append(list(messages))
        if self.reply_text:
            msg = AIMessage(content=self.reply_text)
        elif self.tool_name and not any(isinstance(m, ToolMessage) for m in messages):
            msg = AIMessage(content="", tool_calls=[{
                "name": self.tool_name, "args": dict(self.tool_args), "id": "call-1"}])
        else:
            tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
            tail = f"（工具说：{tool_msgs[-1].content}）" if tool_msgs else ""
            msg = AIMessage(content=self.final_text + tail)
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _stub_model(**kwargs):
    kwargs.setdefault("calls", [])
    return XhanggeStubChatModel(**kwargs)


class XhanggeListTrace:
    """桩轨迹记录器：事件存在列表里。"""

    def __init__(self):
        self.events = []
        self.lock = threading.Lock()

    def event(self, kind, **data):
        with self.lock:
            self.events.append((kind, data))

    def kinds(self):
        return [k for k, _ in self.events]


def _keyword_embedder(mapping, default=(0.0, 0.0, 1.0)):
    """桩向量化器：文本含某关键词就给对应向量（按 mapping 顺序匹配）。"""

    def embed(texts):
        out = []
        for text in texts:
            vec = list(default)
            for key, value in mapping:
                if key in text:
                    vec = list(value)
                    break
            out.append(vec)
        return out

    return embed


def _make_ctx(goal="你好", *, tier="low", domain="general", collab="auto", model=None,
              tools=None, hitl=(), confirm=None, work_dir=None, history=None,
              memory_context=None):
    ctx = XhanggeRunContext(
        db=None, session_id=1, settings=dict(_QUIET_SETTINGS), goal=goal, run_id="run-test",
        domain=domain, tier=tier, collab_mode=collab, history=history or [],
        work_dir=work_dir, memory_context=memory_context,
    )
    ctx.trace = XhanggeListTrace()
    ctx.state = XhanggeAgentStateTracker(goal, tier, domain, work_dir)
    if model is not None:
        ctx.llm_factory = lambda temperature=0, streaming=False: model
    tool_list = list(tools or [])
    ctx.tools_factory = lambda d, names=None: [
        t for t in tool_list if names is None or t.name in set(names)]
    ctx.hitl_tool_names = set(hitl)
    ctx.confirm = confirm
    return ctx


def _run(coro):
    return asyncio.run(coro)


# ============================================================
# 档位 / agent 注册表
# ============================================================
class XhanggeTierAndAgentTests(unittest.TestCase):
    def test_cap_tier(self):
        self.assertEqual(rt_tiers.xhangge_cap_tier("max", "high"), "high")
        self.assertEqual(rt_tiers.xhangge_cap_tier("low", "max"), "low")
        self.assertEqual(rt_tiers.xhangge_cap_tier("乱写", "max"), "low")
        self.assertEqual(rt_tiers.xhangge_cap_tier("max", "乱写"), "low")

    def test_tier_allows(self):
        allows = rt_tiers.xhangge_tier_allows
        self.assertTrue(allows("low", "react") and allows("low", "workflow"))
        self.assertFalse(allows("low", "plan_execute") or allows("low", "multi_agent"))
        self.assertTrue(allows("high", "plan_execute") and allows("high", "dag_parallel"))
        self.assertFalse(allows("high", "reflection") or allows("high", "safety"))
        self.assertTrue(allows("max", "reflection") and allows("max", "safety"))
        self.assertFalse(allows("max", "不存在的能力"))
        self.assertFalse(rt_tiers.xhangge_multi_agent_allowed("high", 1))
        self.assertTrue(rt_tiers.xhangge_multi_agent_allowed("high", 2))
        self.assertTrue(rt_tiers.xhangge_multi_agent_allowed("max", 1))

    def test_agent_specs(self):
        names = {s.name for s in rt_agents.xhangge_list_agents()}
        self.assertEqual(names, {"general", "coding", "writing", "academic", "tutor",
                                 "research", "reviewer", "integrator", "supervisor"})
        low = rt_agents.xhangge_get_agent_spec("academic", "low")
        top = rt_agents.xhangge_get_agent_spec("academic", "max")
        self.assertGreater(top.max_steps, low.max_steps)
        self.assertIn("自检", top.system_prompt)
        self.assertNotIn("自检", low.system_prompt)
        self.assertEqual(top.tier, "max")
        self.assertEqual(rt_agents.xhangge_get_agent_spec("没有这个", "low").name, "general")
        # 返回的是副本：改它不影响注册表
        top.tools.append("x")
        self.assertNotIn("x", rt_agents.xhangge_get_agent_spec("academic", "max").tools)
        self.assertEqual(rt_agents.xhangge_get_agent_spec("integrator", "max").tools, [])


# ============================================================
# 路由
# ============================================================
class XhanggeRouterTests(unittest.TestCase):
    def setUp(self):
        rt_router._XHANGGE_EMB_CACHE.update({"obj": None, "vecs": {}})

    def _route(self, ctx, embedder=False):
        return _run(rt_router.xhangge_route(ctx, embedder=embedder))

    def test_rules_hit_all_workflows(self):
        cases = {
            "帮我写一篇关于秋天的作文": "writing",
            "出几道题考考我牛顿第二定律": "quiz",
            "我想学 java，从零开始": "coding_learning",
            "这道英语语法题为什么选 B": "daily_study",
            "帮我读一下这篇论文的方法部分": "paper_reading",
            "整理一下我的错题，准备期末": "exam_review",
            "做一份新能源汽车行业的调研报告": "research_report",
        }
        for goal, expected in cases.items():
            with self.subTest(goal=goal):
                ctx = _make_ctx(goal, tier="max")
                route = self._route(ctx)
                self.assertEqual(route.execution, "workflow")
                self.assertEqual(route.workflow, expected)
                self.assertEqual(route.source, "rule")
                self.assertFalse(route.multi_agent)
                self.assertIn("route", ctx.trace.kinds())
        # coding 领域的教学推进也走 coding_learning
        route = self._route(_make_ctx("好了，我们开始下一章吧", domain="coding"))
        self.assertEqual(route.workflow, "coding_learning")

    def test_simple_question_goes_react(self):
        ctx = _make_ctx("你好呀，今天星期几", tier="max")
        route = self._route(ctx)
        self.assertEqual((route.execution, route.source), ("react", "rule"))
        self.assertEqual(route.agents, ["general"])
        self.assertFalse(route.multi_agent or route.reflection)
        self.assertEqual(route.tier, "max")
        coding = self._route(_make_ctx("这段代码报错了", domain="coding"))
        self.assertEqual(coding.agents, ["coding"])

    def test_low_tier_never_plans_or_multi(self):
        goal = ("请帮我设计一个完整的家庭理财方案：首先梳理收入支出，然后分别给出储蓄、"
                "保险和投资的配置建议，最后再做一个三年的规划，并且对比几种不同策略的风险。") * 2
        model = _stub_model(reply_text=json.dumps({
            "execution": "plan_execute", "multi_agent": True, "agents": ["research", "writing"],
            "reflection": True, "reason": "复杂"}))
        ctx = _make_ctx(goal, tier="low", model=model)
        route = self._route(ctx)
        self.assertEqual(route.execution, "react")
        self.assertFalse(route.multi_agent)
        self.assertFalse(route.reflection)
        self.assertEqual(model.calls, [])   # low 档不走 LLM 层
        clamped = rt_router.xhangge_clamp_route(
            XhanggeRoutePlan(execution="plan_execute", multi_agent=True, reflection=True,
                             agents=["research", "writing"]), "low", 3)
        self.assertEqual((clamped.execution, clamped.multi_agent, clamped.reflection),
                         ("react", False, False))

    def test_high_and_max_clamp(self):
        plan = lambda: XhanggeRoutePlan(execution="plan_execute", multi_agent=True,
                                        reflection=True, agents=["research", "writing"])
        high = rt_router.xhangge_clamp_route(plan(), "high", 3)
        self.assertEqual((high.execution, high.multi_agent, high.reflection),
                         ("plan_execute", True, False))
        high_simple = rt_router.xhangge_clamp_route(plan(), "high", 1)
        self.assertFalse(high_simple.multi_agent)
        top = rt_router.xhangge_clamp_route(
            XhanggeRoutePlan(execution="plan_execute", agents=["research"]), "max", 2)
        self.assertTrue(top.multi_agent and top.reflection)
        self.assertGreaterEqual(len(top.agents), 2)

    def test_collab_mode_override(self):
        ctx = _make_ctx("你好", tier="high", collab="parallel")
        self.assertEqual(self._route(ctx).collab_mode, "parallel")
        ctx = _make_ctx("你好", tier="high", collab="auto")
        self.assertEqual(self._route(ctx).collab_mode, "linear")

    def test_embedding_layer_high_confidence(self):
        goal = "我想系统地弄明白光合作用和呼吸作用之间到底是什么关系，能不能讲透一点，最好结合生活中的例子"
        embedder = _keyword_embedder([("光合作用", (1, 0, 0)), ("学科辅导喵", (1, 0, 0))])
        ctx = _make_ctx(goal, tier="low")
        route = self._route(ctx, embedder=embedder)
        self.assertEqual(route.source, "embedding")
        self.assertEqual(route.execution, "react")
        self.assertEqual(route.agents, ["tutor"])
        layers = [d.get("layer") for k, d in ctx.trace.events if k == "route"]
        self.assertIn("embedding", layers)
        # 命中 workflow 描述：直接采用 workflow
        rt_router._XHANGGE_EMB_CACHE.update({"obj": None, "vecs": {}})
        embedder = _keyword_embedder([("光合作用", (0, 1, 0)), ("论文精读", (0, 1, 0))])
        route = self._route(_make_ctx(goal, tier="high"), embedder=embedder)
        self.assertEqual((route.source, route.workflow), ("embedding", "paper_reading"))

    def test_embedding_failure_is_skipped(self):
        def broken(texts):
            raise RuntimeError("Ollama 没开")
        goal = "我想系统地弄明白光合作用和呼吸作用之间到底是什么关系，能不能讲透一点，最好结合生活中的例子"
        ctx = _make_ctx(goal, tier="low")
        route = self._route(ctx, embedder=broken)
        self.assertEqual(route.source, "default")
        self.assertEqual(route.execution, "react")

    def test_llm_layer_json_failure_degrades(self):
        goal = "帮我把这个想法梳理一下：如何安排周末的时间，首先要好好休息，然后要去运动，最后还要陪家人"
        model = _stub_model(reply_text="这个嘛……我也说不好喵")
        ctx = _make_ctx(goal, tier="high", model=model)
        route = self._route(ctx, embedder=_keyword_embedder([]))
        self.assertEqual(route.source, "default")
        self.assertIn(route.execution, ("react", "plan_execute"))
        self.assertGreaterEqual(len(model.calls), 2)   # 解析失败会带纠错提示重试一次
        errors = [d for k, d in ctx.trace.events if k == "error"]
        self.assertTrue(any("JSON" in str(d.get("message")) for d in errors))

        # 模型直接抛异常也不崩
        class Boom(XhanggeStubChatModel):
            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                raise ConnectionError("连不上")
        ctx = _make_ctx(goal, tier="high", model=Boom(calls=[]))
        self.assertEqual(self._route(ctx, embedder=False).source, "default")

    def test_llm_layer_success(self):
        goal = ("请帮我做一个完整的考研择校分析：首先对比三所学校的专业排名，然后分别整理历年分数线，"
                "最后给出推荐理由并且写成一页总结。") * 2
        model = _stub_model(reply_text="```json\n" + json.dumps({
            "execution": "plan_execute", "multi_agent": True, "collab_mode": "dynamic",
            "agents": ["research", "writing", "不存在"], "workflow": None,
            "tools": ["xhangge_search_web"], "reflection": True, "reason": "多步骤调研"}) + "\n```")
        ctx = _make_ctx(goal, tier="high", model=model)
        route = self._route(ctx, embedder=False)
        self.assertEqual(route.source, "llm")
        self.assertEqual(route.execution, "plan_execute")
        self.assertTrue(route.multi_agent)
        self.assertFalse(route.reflection)          # high 档不能反思
        self.assertEqual(route.agents, ["research", "writing"])
        self.assertEqual(route.collab_mode, "dynamic")


# ============================================================
# Agent State
# ============================================================
class XhanggeStateTests(unittest.TestCase):
    def test_snapshot_is_realtime(self):
        clock = [1_700_000_000.0]
        state = XhanggeAgentStateTracker("学二次函数", "high", "general", "/tmp/work",
                                         now=lambda: clock[0])
        first = state.snapshot_text()
        self.assertTrue(first.startswith("【Agent State】"))
        self.assertIn("已用时长 0 秒", first)
        self.assertIn("最近工具调用：暂无", first)
        clock[0] += 125
        state.set_plan_progress(1, 3, "讲解顶点式")
        state.set_mode("plan_execute")
        state.record_tool("xhangge_search_web", {"query": "二次函数"}, "找到 5 条", 1.234)
        second = state.snapshot_text()
        self.assertIn("已用时长 2 分 5 秒", second)
        self.assertIn("计划进度：1/3", second)
        self.assertIn("xhangge_search_web", second)
        self.assertIn("plan_execute", second)
        for key in ("系统环境", "Python", "Shell", "工作目录：/tmp/work", "当前时间", "会话开始"):
            self.assertIn(key, second)
        state.set_mode("multi_agent:parallel")
        self.assertIn("多 agent·parallel", state.snapshot_text())

    def test_redaction(self):
        state = XhanggeAgentStateTracker("g", "low", "general", "")
        state.record_tool("xhangge_run_command",
                          {"command": "curl -H 'Authorization: Bearer abcDEF123456789xyz' x",
                           "api_key": "sk-abcdef1234567890"},
                          "password=hunter2 token=tok_998877 sk-zzzzzzzzzz12", 0.1)
        text = state.snapshot_text()
        for secret in ("abcDEF123456789xyz", "sk-abcdef1234567890", "hunter2", "tok_998877",
                       "zzzzzzzzzz12"):
            self.assertNotIn(secret, text)
        self.assertIn("***", text)
        self.assertEqual(xhangge_redact('{"api_key": "abc123"}'), '{"api_key": "***"}')
        self.assertNotIn("0123456789abcdef0123456789abcdef",
                         xhangge_redact("key 0123456789abcdef0123456789abcdef end"))
        self.assertNotIn("Ab3dEf5GhI7jKlMn9OpQrStUvWxYz0123",
                         xhangge_redact("x Ab3dEf5GhI7jKlMn9OpQrStUvWxYz0123 y"))
        # 普通路径不能被误伤
        path = "/Users/someone/Desktop/xh-snowcat-learning-assistant-main/agent_runtime"
        self.assertEqual(xhangge_redact(path), path)
        self.assertEqual(xhangge_redact_obj({"password": "p", "n": 1})["password"], "***")

    def test_concurrent_record_tool(self):
        state = XhanggeAgentStateTracker("g", "max", "general", "")
        errors = []

        def worker(i):
            try:
                for j in range(200):
                    state.record_tool(f"tool_{i}", {"j": j}, "ok", 0.01)
                    if j % 20 == 0:
                        state.snapshot_text()
            except Exception as e:   # pragma: no cover - 只在出错时触发
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(state.recent_tools()), XhanggeAgentStateTracker.MAX_TOOLS)


class _TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xhangge_rt_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ============================================================
# 执行轨迹
# ============================================================
class XhanggeTraceTests(_TempDirCase):
    def test_store_search_export_delete(self):
        store = XhanggeTraceStore(os.path.join(self.tmp, "trace.db"))
        received = []
        store.start_run("r1", 7, "调研新能源 api_key=sk-secret123456", "general", "high")
        rec = XhanggeTraceRecorder(store, "r1", on_event=received.append)
        rec.event("route", execution="react", reason="简单")
        rec.event("tool_call", agent="research", tool="xhangge_search_web", step_id="s1",
                  args={"query": "电池", "password": "p@ss"})
        rec.event("tool_result", agent="research", tool="xhangge_search_web", step_id="s1",
                  preview="x" * 10000, error=None)
        rec.event("error", where="runner", message="模型超时")
        store.finish_run("r1", "done", "完成", {"execution": "react", "source": "rule"})
        store.start_run("r2", 8, "别的会话", "coding", "low")
        XhanggeTraceRecorder(store, "r2").event("tool_result", tool="xhangge_run_command",
                                                error="退出码 1")

        self.assertEqual(len(received), 4)
        self.assertEqual(received[0]["kind"], "route")
        run = store.get_run("r1")
        self.assertEqual((run["status"], run["route"]["source"]), ("done", "rule"))
        self.assertNotIn("sk-secret123456", run["goal"])
        events = store.get_events("r1")
        self.assertEqual([e["kind"] for e in events],
                         ["route", "tool_call", "tool_result", "error"])
        self.assertEqual(events[1]["data"]["args"]["password"], "***")
        self.assertLess(len(events[2]["data"]["preview"]), 4100)   # 大字段被截断
        self.assertEqual(len(store.get_events("r1", kinds=["tool_call", "tool_result"])), 2)

        self.assertEqual(len(store.search("电池")), 1)
        self.assertEqual(len(store.search(tool="xhangge_search_web")), 2)
        self.assertEqual(len(store.search(agent="research", kind="tool_call")), 1)
        errors = store.search(errors_only=True)
        self.assertEqual(len(errors), 2)
        self.assertEqual(len(store.search(errors_only=True, session_id=7)), 1)
        self.assertEqual(len(store.list_runs()), 2)
        self.assertEqual([r["run_id"] for r in store.list_runs(session_id=8)], ["r2"])

        exported = json.loads(store.export_json("r1"))
        self.assertEqual(exported["run"]["run_id"], "r1")
        self.assertEqual(len(exported["events"]), 4)

        store.link_message("r1", 42)
        self.assertEqual(store.run_for_message(42)["run_id"], "r1")
        self.assertIsNone(store.run_for_message(43))

        self.assertEqual(store.delete_session(7), 1)
        self.assertIsNone(store.get_run("r1"))
        self.assertEqual(store.get_events("r1"), [])
        self.assertIsNone(store.run_for_message(42))
        self.assertIsNotNone(store.get_run("r2"))
        store.close()

    def test_recorder_survives_broken_store(self):
        class Broken:
            def add_event(self, *a, **k):
                raise RuntimeError("磁盘满了")
        got = []
        rec = XhanggeTraceRecorder(Broken(), "r", on_event=got.append)
        rec.event("error", message="x")
        self.assertEqual(len(got), 1)

    def test_tool_trace_middleware_async(self):
        from langchain.agents import create_agent

        calls = []

        @tool
        def xhangge_search_kb(query: str) -> str:
            """查知识库。"""
            calls.append(query)
            return f"知识库结果：{query}"

        model = _stub_model(tool_name="xhangge_search_kb", tool_args={"query": "token=abc12345"})
        ctx = _make_ctx("查资料")
        agent = create_agent(model, [xhangge_search_kb],
                             middleware=[XhanggeToolTraceMiddleware(ctx, "research", "s2")])

        async def go():
            async for _ in agent.astream({"messages": [HumanMessage(content="查")]},
                                         stream_mode=["messages", "updates"]):
                pass

        _run(go())
        self.assertEqual(len(calls), 1)
        kinds = ctx.trace.kinds()
        self.assertIn("tool_call", kinds)
        self.assertIn("tool_result", kinds)
        result = [d for k, d in ctx.trace.events if k == "tool_result"][0]
        self.assertEqual((result["agent"], result["step_id"], result["tool"]),
                         ("research", "s2", "xhangge_search_kb"))
        self.assertIn("知识库结果", result["preview"])
        self.assertIsNone(result["error"])
        recent = ctx.state.recent_tools()
        self.assertEqual(recent[-1]["name"], "xhangge_search_kb")
        self.assertNotIn("abc12345", recent[-1]["args"])


# ============================================================
# runner：ReAct + HITL
# ============================================================
class XhanggeRunnerTests(_TempDirCase):
    def _setup(self, approve):
        from agent_runtime.runner import xhangge_run_agent

        written = []

        @tool
        def xhangge_write_file(path: str, content: str) -> str:
            """写文件（高危，要确认）。"""
            written.append((path, content))
            return f"已写入「{path}」喵"

        asked = []

        async def confirm(label, target, preview):
            asked.append((label, target, preview))
            return approve

        model = _stub_model(tool_name="xhangge_write_file",
                            tool_args={"path": "a.txt", "content": "喵喵"})
        streamed = []
        ctx = _make_ctx("写个文件", model=model, tools=[xhangge_write_file],
                        hitl={"xhangge_write_file", "xhangge_run_command"}, confirm=confirm,
                        work_dir=self.tmp, memory_context="【记忆】用户喜欢简洁回答",
                        history=[{"role": "user", "content": "上一轮的问题"},
                                 {"role": "assistant", "content": "上一轮已经创建了 b.txt"}])
        ctx.emit_text = streamed.append
        answer = _run(xhangge_run_agent(ctx, "general", "帮我在 a.txt 里写喵喵", stream=True))
        return ctx, model, answer, written, asked, streamed

    def test_react_with_hitl_approve(self):
        ctx, model, answer, written, asked, streamed = self._setup(approve=True)
        self.assertEqual(written, [("a.txt", "喵喵")])
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0][0], "✏️ 写入/修改文件")
        self.assertEqual(asked[0][1], "a.txt")
        self.assertIn("完成啦喵", answer)
        self.assertEqual("".join(streamed), answer)
        kinds = ctx.trace.kinds()
        for kind in ("agent_input", "tool_call", "tool_result", "agent_output"):
            self.assertIn(kind, kinds)
        # 提示词结构：历史在系统提示词里当背景；Agent State 在用户消息末尾
        first_call = model.calls[0]
        system = [m for m in first_call if isinstance(m, SystemMessage)][0].content
        human = [m for m in first_call if isinstance(m, HumanMessage)][-1].content
        self.assertIn("之前的对话记录", system)
        self.assertIn("上一轮已经创建了 b.txt", system)
        self.assertNotIn("- 当前目标：", system)   # 状态快照不进系统提示词
        self.assertTrue(human.startswith("帮我在 a.txt 里写喵喵"))
        self.assertLess(human.index("【记忆】"), human.index("【Agent State】"))
        self.assertEqual(len([m for m in first_call if isinstance(m, HumanMessage)]), 1)

    def test_react_with_hitl_reject(self):
        ctx, model, answer, written, asked, streamed = self._setup(approve=False)
        self.assertEqual(written, [])
        self.assertEqual(len(asked), 1)
        self.assertIn("不同意", answer)   # 拒绝理由作为工具结果回到模型
        self.assertTrue(any(k == "tool_call" and d.get("hitl") and d.get("approved") is False
                            for k, d in ctx.trace.events))

    def test_coding_domain_uses_real_history(self):
        from agent_runtime.runner import xhangge_run_agent

        model = _stub_model(final_text="我们开始第 1 章喵")
        ctx = _make_ctx("开始吧", domain="coding", model=model, work_dir=self.tmp,
                        history=[{"role": "user", "content": "我想学 python"},
                                 {"role": "assistant", "content": "好的喵"}])
        answer = _run(xhangge_run_agent(ctx, "coding", "开始吧"))
        self.assertEqual(answer, "我们开始第 1 章喵")
        msgs = model.calls[0]
        self.assertIsInstance(msgs[1], HumanMessage)
        self.assertEqual(msgs[1].content, "我想学 python")
        self.assertIsInstance(msgs[2], AIMessage)
        system = msgs[0].content
        self.assertIn("snowcoding", system)
        self.assertNotIn("之前的对话记录", system)


# ============================================================
# 复习提醒
# ============================================================
class XhanggeReminderTests(_TempDirCase):
    def test_schedule_reviews(self):
        path = os.path.join(self.tmp, "reminders.db")
        day = 86400
        ids = rt_reminders.xhangge_schedule_reviews(3, "二次函数", 1000.0, db_path=path)
        self.assertEqual(len(ids), 5)
        items = rt_reminders.xhangge_list_reminders(3, db_path=path)
        self.assertEqual([round((r["due_ts"] - 1000.0) / day) for r in items], [1, 2, 4, 7, 15])
        self.assertEqual(items[0]["payload"]["round"], 1)
        due = rt_reminders.xhangge_due_reminders(1000.0 + 3 * day, db_path=path)
        self.assertEqual(len(due), 2)
        self.assertTrue(rt_reminders.xhangge_mark_reminder_done(due[0]["id"], db_path=path))
        self.assertEqual(len(rt_reminders.xhangge_due_reminders(1000.0 + 3 * day, db_path=path)), 1)
        extra = rt_reminders.xhangge_add_reminder(4, "单词", 500.0, {"k": 1}, db_path=path)
        self.assertIsInstance(extra, int)
        self.assertEqual(len(rt_reminders.xhangge_list_reminders(db_path=path)), 6)
        self.assertEqual(rt_reminders.xhangge_list_reminders(99, db_path=path), [])


# ============================================================
# worker：PySide6 offscreen 下直接调 run()
# ============================================================
class _XhanggeStubDb:
    def xhangge_get_active_model_config(self):
        return None   # 本地模型 → 并发闸门为 1

    def xhangge_get_session_kb_ids(self, session_id):
        return []


class XhanggeWorkerTests(_TempDirCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _run_worker(self, text, model, blocked=("agent_runtime.reflection",
                                                "agent_runtime.safety_bridge",
                                                "agent_runtime.workflows")):
        from agent_runtime import worker as rt_worker

        real_import = rt_worker._xhangge_import

        def fake_import(name):
            if name in blocked:
                return None, "测试里屏蔽喵"
            return real_import(name)

        store = XhanggeTraceStore(os.path.join(self.tmp, "trace.db"))
        settings = dict(_QUIET_SETTINGS, agent_work_dir=self.tmp)
        w = rt_worker.XhanggeAgentRuntimeWorker(
            _XhanggeStubDb(), 5, [{"role": "user", "content": "之前的问题"},
                                  {"role": "assistant", "content": "之前的回答"},
                                  {"role": "user", "content": text}],
            settings, tier="low", trace_store=store, embedder=False)
        got = {"info": [], "trace": [], "finished": [], "chunks": [], "errors": []}
        w.run_info.connect(got["info"].append)
        w.trace_event.connect(got["trace"].append)
        w.stream_finished.connect(got["finished"].append)
        w.chunk_received.connect(got["chunks"].append)
        w.stream_error.connect(got["errors"].append)
        with patch("services.xhangge_llm_router.xhangge_get_llm",
                   lambda db, streaming=True, fresh=False, temperature=0.7: model), \
                patch.object(rt_worker, "_xhangge_import", fake_import):
            w.run()
        return w, store, got

    def test_react_run(self):
        model = _stub_model(final_text="你好呀喵～")
        w, store, got = self._run_worker("你好", model)
        self.assertEqual(got["errors"], [])
        self.assertEqual(got["finished"], ["你好呀喵～"])
        self.assertEqual("".join(got["chunks"]), "你好呀喵～")
        self.assertEqual(len(got["info"]), 1)
        info = got["info"][0]
        self.assertEqual((info["execution"], info["source"], info["run_id"]),
                         ("react", "rule", w.run_id))
        kinds = [e["kind"] for e in got["trace"]]
        for kind in ("run_start", "route", "agent_input", "agent_output", "run_end"):
            self.assertIn(kind, kinds)
        run = store.get_run(w.run_id)
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["route"]["execution"], "react")
        self.assertEqual(run["session_id"], 5)

    def test_missing_module_degrades_to_react(self):
        model = _stub_model(final_text="作文写好啦喵")
        w, store, got = self._run_worker("帮我写一篇关于春天的作文", model)
        self.assertEqual(got["errors"], [])
        self.assertEqual(got["info"][0]["workflow"], "writing")
        self.assertEqual(got["finished"], ["作文写好啦喵"])
        self.assertEqual("".join(got["chunks"]), "作文写好啦喵")   # 只流出一次
        errors = [e for e in got["trace"] if e["kind"] == "error"]
        self.assertTrue(any("降级" in str(e.get("message")) for e in errors))
        self.assertEqual(store.get_run(w.run_id)["status"], "done")


if __name__ == "__main__":
    unittest.main()
