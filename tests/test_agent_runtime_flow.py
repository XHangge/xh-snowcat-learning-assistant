# Author: xhangge
"""agent_runtime "流程"部分测试：planning / reflection / orchestrator / workflows / safety_bridge。

不联网、不连 Ollama：
- llm_factory 返回桩 ChatModel，按提示里的【任务：xxx】标记返回固定 JSON/文本；
- runner / agents / reminders / memory.service / agent_safety.coordinator 全部用 sys.modules 桩替换，
  避免触碰真实的用户数据目录；
- 需要落盘的（coding_learning 的课程库、章节笔记）都在临时目录里。
"""

import asyncio
import inspect
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_runtime import orchestrator, planning, reflection, safety_bridge, workflows  # noqa: E402
from agent_runtime.context import XhanggePlanStep, XhanggeRoutePlan, XhanggeRunContext  # noqa: E402
from config import xhangge_settings as xhangge_config  # noqa: E402

ALL_AGENTS = planning.XHANGGE_DOMAIN_AGENTS + planning.XHANGGE_ROLE_AGENTS


# ============================================================
# 桩
# ============================================================
class XhStubLLM:
    """桩 ChatModel：handler(prompt, system) -> str|dict|list。"""

    def __init__(self, handler, calls):
        self.handler = handler
        self.calls = calls

    async def ainvoke(self, messages):
        system, prompt = "", ""
        for m in messages:
            if getattr(m, "type", "") == "system":
                system = m.content
            else:
                prompt = m.content
        self.calls.append(prompt)
        out = self.handler(prompt, system)
        if not isinstance(out, str):
            out = json.dumps(out, ensure_ascii=False)
        return SimpleNamespace(content=out, additional_kwargs={})


class XhTrace:
    def __init__(self):
        self.events = []

    def event(self, kind, **data):
        self.events.append((kind, data))

    def of(self, kind):
        return [d for k, d in self.events if k == kind]


def xh_default_handler(prompt, system):
    if "【任务：汇总】" in prompt:
        return "汇总喵：全部完成"
    if "【任务：评估】" in prompt:
        return {"score": 8, "passed": True, "feedback": "很好"}
    if "【任务：重规划】" in prompt:
        return {"keep": True}
    if "【任务：规划】" in prompt:
        return {"goal": "目标", "steps": [
            {"id": "s1", "description": "第一步", "agent": "research"},
            {"id": "s2", "description": "第二步", "agent": "writing", "depends_on": ["s1"]}]}
    if "【任务：识别科目】" in prompt:
        return {"subject": "其他"}
    if "【任务：线性编排】" in prompt:
        return {"steps": [{"agent": "research", "task": "查资料"},
                          {"agent": "writing", "task": "写成文章"}]}
    if "【任务：并行拆分】" in prompt:
        return {"subtasks": [{"agent": "research", "task": "子任务A"},
                             {"agent": "writing", "task": "子任务B"},
                             {"agent": "research", "task": "子任务C"}]}
    if "【任务：动态派发】" in prompt:
        return {"done": False, "dispatch": [{"agent": "research", "task": "继续调研"}],
                "reason": "还没完"}
    if "【任务：拆分步骤】" in prompt:
        return {"steps": [{"description": "子步骤一"}, {"description": "子步骤二"}]}
    if "【任务：总结教训】" in prompt:
        return {"scene": "场景X", "error": "错误X", "fix": "正确做法X", "scope": "范围X"}
    return "好的喵"


class XhFakeRunner:
    """替代 runner.xhangge_run_agent：记录调用、统计并发度、按 behavior 返回或抛错。"""

    def __init__(self, behavior=None, delay=0.0):
        self.behavior = behavior
        self.delay = delay
        self.calls = []
        self.active = 0
        self.max_active = 0

    async def __call__(self, ctx, agent_name, task_text, *, tool_names=None, extra_system="",
                       step_id=None, stream=False):
        call = {"agent": agent_name, "task": task_text, "tools": tool_names,
                "extra": extra_system, "step_id": step_id, "ctx": ctx}
        self.calls.append(call)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.behavior is not None:
                res = self.behavior(call)
                if isinstance(res, Exception):
                    raise res
                if res is not None:
                    return res
            return f"结果:{task_text}"
        finally:
            self.active -= 1

    def for_step(self, prefix):
        return [c for c in self.calls if str(c["step_id"] or "").startswith(prefix)]


class XhFakeCoordinator:
    """agent_safety 协调器的假实现（内存版）。"""

    def __init__(self, reject_commit=False, checkpoint=None, existing=None, deny_times=0):
        self.reject = reject_commit
        self.checkpoint = checkpoint
        self.results = dict(existing or {})
        self.deny = deny_times
        self.calls = []
        self.saved = []
        self.released = []
        self.committed = []
        self.gen = 0
        self.ops = {}
        self.retry_policy = None
        self.on_lost = None

    def acquire(self, task_id, step_id, expected_seconds, owner=None):
        self.calls.append(("acquire", step_id))
        if self.deny > 0:
            self.deny -= 1
            return None
        self.gen += 1
        return SimpleNamespace(task_id=task_id, step_id=step_id, generation=self.gen,
                               owner="snowcat-test", interval=1.0, takeover=False)

    def start_heartbeat(self, lease, on_lost):
        self.on_lost = on_lost
        return SimpleNamespace(stop=lambda: self.calls.append(("hb_stop", lease.step_id)))

    def release(self, lease):
        self.released.append(lease.step_id)

    def commit_result(self, lease, result):
        self.committed.append((lease.step_id, result))
        if self.reject:
            self.results[(lease.task_id, lease.step_id)] = (lease.generation + 1, "新代次结果")
            return False
        self.results[(lease.task_id, lease.step_id)] = (lease.generation, result)
        return True

    def get_result(self, task_id, step_id):
        return self.results.get((task_id, step_id))

    def save_checkpoint(self, lease, state):
        self.saved.append(dict(state))

    def load_checkpoint(self, task_id, step_id):
        return self.checkpoint

    def run_idempotent(self, task_id, step_id, op_id, fn, verify=None, ask_human=None):
        if op_id in self.ops:
            return self.ops[op_id]
        res = fn()
        self.ops[op_id] = res
        return res


def xh_module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


def xh_agents_module():
    def get_spec(name, tier):
        return SimpleNamespace(name=name, title=f"{name}agent", description=f"{name} 的描述",
                               system_prompt=f"你是 {name}", tools=["xhangge_search_web"],
                               temperature=0, max_steps=5)
    return xh_module("agent_runtime.agents", xhangge_get_agent_spec=get_spec,
                     xhangge_list_agents=lambda: list(ALL_AGENTS))


def xh_run(coro):
    return asyncio.run(coro)


class XhFlowTestCase(unittest.TestCase):
    """每个用例都替换掉同事模块与记忆/提醒服务，保证不碰真实数据。"""

    def setUp(self):
        self.runner = XhFakeRunner()
        self.memory = mock.MagicMock()
        self.memory.search_lessons.return_value = []
        self.reminders = mock.MagicMock(return_value=[1, 2, 3, 4, 5])
        modules = {
            "agent_runtime.runner": xh_module("agent_runtime.runner", xhangge_run_agent=self.runner),
            "agent_runtime.agents": xh_agents_module(),
            "agent_runtime.reminders": xh_module("agent_runtime.reminders",
                                                 xhangge_schedule_reviews=self.reminders),
            "memory": xh_module("memory"),
            "memory.service": xh_module("memory.service",
                                        xhangge_get_memory_service=lambda: self.memory),
        }
        self._patcher = mock.patch.dict(sys.modules, modules)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def set_runner(self, runner):
        self.runner = runner
        sys.modules["agent_runtime.runner"] = xh_module("agent_runtime.runner",
                                                        xhangge_run_agent=runner)

    def make_ctx(self, handler=None, *, confirm=None, **kw):
        self.trace = XhTrace()
        self.llm_calls = []
        self.plans = []
        self.cards = []
        self.confirms = []
        handler = handler or xh_default_handler

        async def default_confirm(label, target, preview):
            self.confirms.append((label, target, preview))
            return True if confirm is None else confirm(label, target, preview)

        params = dict(db=None, session_id=1, settings={}, goal="帮我完成任务", run_id="run-test")
        params.update(kw)
        ctx = XhanggeRunContext(
            trace=self.trace, state=mock.MagicMock(), confirm=default_confirm,
            llm_factory=lambda **_: XhStubLLM(handler, self.llm_calls),
            emit_plan=self.plans.append,
            report_step=lambda icon, text: self.cards.append((icon, text)),
            **params)
        return ctx

    def llm_calls_with(self, marker):
        return [p for p in self.llm_calls if marker in p]

    def actions(self, step_prefix=None):
        return [d["action"] for d in self.trace.of("error")
                if d.get("where") == "step"
                and (step_prefix is None or str(d.get("step_id")).startswith(step_prefix))]


# ============================================================
# planning
# ============================================================
class XhPlanningTests(XhFlowTestCase):

    def test_plan_normal_and_invalid_agent(self):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return {"goal": "写调研", "steps": [
                    {"id": "s1", "description": "查资料", "agent": "research"},
                    {"id": "s2", "description": "写报告", "agent": "writing", "depends_on": ["s1"]},
                    {"id": "s3", "description": "收尾", "agent": "hacker", "depends_on": "s2"}]}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler)
        text = xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertIn("汇总喵", text)
        self.assertEqual([c["agent"] for c in self.runner.calls], ["research", "writing", "general"])
        # 依赖步骤的结果摘要传给了下一步
        self.assertIn("结果:", self.runner.calls[1]["task"])
        self.assertIn("【总目标】写调研", self.runner.calls[1]["task"])
        self.assertEqual(len(self.trace.of("plan")), 1)
        self.assertEqual(len(self.trace.of("step_start")), 3)
        self.assertEqual(len(self.trace.of("step_end")), 3)
        self.assertTrue(self.plans)
        last = self.plans[-1]
        self.assertEqual(set(last), {"run_id", "goal", "steps", "version"})
        self.assertTrue(all(s["status"] == "done" for s in last["steps"]))
        ctx.state.set_plan_progress.assert_called()
        # 3 步计划会调用重规划器（默认 keep）
        self.assertTrue(self.llm_calls_with("【任务：重规划】"))

    def test_bad_json_degrades_to_single_step(self):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return "我不会输出 JSON 喵"
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler, goal="解释量子纠缠")
        text = xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIn("解释量子纠缠", self.runner.calls[0]["task"])
        self.assertTrue(text.startswith("结果:"))  # 单步计划直接返回结果，不再汇总
        self.assertIn("降级为单步计划", json.dumps(self.trace.of("plan")[0], ensure_ascii=False))

    def test_cycle_and_missing_dependency_repair(self):
        raw = [{"id": "a", "description": "A", "depends_on": ["c"]},
               {"id": "b", "description": "B", "depends_on": ["a"]},
               {"id": "c", "description": "C", "depends_on": ["b", "zz"]}]
        steps = planning.xhangge_parse_steps(raw, list(planning.XHANGGE_DOMAIN_AGENTS), "general")
        steps, fixes = planning.xhangge_validate_dag(steps)
        self.assertTrue(any("不存在" in f for f in fixes))
        self.assertTrue(any("循环" in f for f in fixes))
        layers = planning.xhangge_topological_layers(steps)
        self.assertEqual(sum(len(x) for x in layers), 3)
        import networkx as nx
        g = nx.DiGraph([(d, s.step_id) for s in steps for d in s.depends_on])
        self.assertTrue(nx.is_directed_acyclic_graph(g))

    def test_parse_limits_and_id_conflicts(self):
        raw = [{"id": "s1", "description": f"步骤{i}"} for i in range(12)]
        steps = planning.xhangge_parse_steps(raw, ["general"], "general", reserved_ids=["s1"])
        self.assertEqual(len(steps), xhangge_config.XHANGGE_PLAN_MAX_STEPS)
        ids = [s.step_id for s in steps]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertNotIn("s1", ids)

    def test_layer_concurrency_respects_limit(self):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return {"steps": [{"id": f"s{i}", "description": f"独立任务{i}"} for i in range(1, 7)]}
            return xh_default_handler(prompt, system)

        self.set_runner(XhFakeRunner(delay=0.05))
        ctx = self.make_ctx(handler)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertEqual(len(self.runner.calls), 6)
        self.assertLessEqual(self.runner.max_active, xhangge_config.XHANGGE_PARALLEL_LIMIT)
        self.assertGreaterEqual(self.runner.max_active, 2)


def xh_chain_plan(prompt):
    return {"goal": "原目标", "steps": [
        {"id": "s1", "description": "第一步原计划"},
        {"id": "s2", "description": "第二步原计划", "depends_on": ["s1"]},
        {"id": "s3", "description": "第三步原计划", "depends_on": ["s2"]}]}


class XhReplanTests(XhFlowTestCase):

    def test_replan_replaces_only_remaining_steps(self):
        state = {"n": 0}

        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return xh_chain_plan(prompt)
            if "【任务：重规划】" in prompt:
                state["n"] += 1
                if state["n"] == 1:
                    return {"keep": False, "on_goal": True, "reason": "换个做法", "steps": [
                        {"id": "s1", "description": "新步骤A", "agent": "writing", "depends_on": ["s1"]},
                        {"id": "n2", "description": "新步骤B", "depends_on": ["s1"]}]}
                return {"keep": True}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        tasks = [c["task"] for c in self.runner.calls]
        self.assertTrue(any("第一步原计划" in t for t in tasks))
        self.assertFalse(any("第二步原计划" in t or "第三步原计划" in t for t in tasks))
        self.assertTrue(any("新步骤A" in t for t in tasks))
        final = self.plans[-1]
        ids = [s["step_id"] for s in final["steps"]]
        self.assertEqual(ids[0], "s1")
        self.assertEqual(len(ids), len(set(ids)))           # 新步骤的 id 不与已完成的冲突
        self.assertIn("第一步原计划", final["steps"][0]["result"])  # 已完成的不动
        n2 = next(s for s in final["steps"] if s["step_id"] == "n2")
        self.assertEqual(n2["depends_on"], ["s1"])
        accepted = [d for d in self.trace.of("replan") if d.get("accepted")]
        self.assertEqual(len(accepted), 1)
        self.assertGreaterEqual(final["version"], 2)

    def test_off_goal_replan_rejected(self):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return xh_chain_plan(prompt)
            if "【任务：重规划】" in prompt:
                return {"keep": False, "on_goal": False, "reason": "去写小说吧",
                        "steps": [{"description": "写一部小说"}]}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        tasks = [c["task"] for c in self.runner.calls]
        self.assertEqual(len(tasks), 3)
        self.assertFalse(any("写一部小说" in t for t in tasks))
        self.assertTrue(all(d.get("accepted") is False for d in self.trace.of("replan")))

    def test_replan_limit(self):
        state = {"n": 0}

        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return xh_chain_plan(prompt)
            if "【任务：重规划】" in prompt:
                state["n"] += 1
                k = state["n"]
                return {"keep": False, "on_goal": True, "reason": f"第{k}次",
                        "steps": [{"id": f"x{k}a", "description": f"替换{k}a"},
                                  {"id": f"x{k}b", "description": f"替换{k}b", "depends_on": [f"x{k}a"]}]}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        accepted = [d for d in self.trace.of("replan") if d.get("accepted")]
        self.assertEqual(len(accepted), xhangge_config.XHANGGE_REPLAN_LIMIT)
        self.assertEqual(self.plans[-1]["version"], 1 + xhangge_config.XHANGGE_REPLAN_LIMIT)


class XhFailureLadderTests(XhFlowTestCase):

    def _plan(self, critical):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return {"steps": [
                    {"id": "s1", "description": "搜索资料", "agent": "research", "critical": critical,
                     "tools": ["xhangge_search_web", "xhangge_read_file"]},
                    {"id": "s2", "description": "写总结", "agent": "writing", "depends_on": ["s1"]}]}
            return xh_default_handler(prompt, system)
        return handler

    def test_noncritical_ladder_retry_to_degrade(self):
        def behavior(call):
            if str(call["step_id"]).startswith("s1"):
                return RuntimeError("xhangge_search_web 调用超时")
            return None

        self.set_runner(XhFakeRunner(behavior))
        ctx = self.make_ctx(self._plan(False))
        text = xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertEqual(self.actions("s1")[:4], ["retry", "switch_tool", "switch_agent", "split"])
        # 拆出来的子步骤不再拆分：最终降级跳过
        self.assertEqual(self.actions("s1_1"), ["retry", "switch_tool", "switch_agent", "degrade"])
        s1_calls = [c for c in self.runner.calls if c["step_id"] == "s1"]
        self.assertEqual(s1_calls[0]["tools"], ["xhangge_search_web", "xhangge_read_file"])
        self.assertNotIn("xhangge_search_web", s1_calls[2]["tools"] or [])   # switch_tool
        self.assertEqual(s1_calls[3]["agent"], "academic")                   # switch_agent
        self.assertEqual(len(s1_calls), xhangge_config.XHANGGE_STEP_RETRY_LIMIT + 1)
        self.assertTrue(self.llm_calls_with("【任务：拆分步骤】"))
        # 后续步骤照常执行；最终回答说明了被跳过的步骤
        self.assertTrue(self.runner.for_step("s2"))
        self.assertIn("跳过", text)
        self.memory.add_lesson.assert_called()
        self.assertTrue(self.trace.of("lesson"))

    def test_critical_ladder_reaches_human_abort(self):
        def handler(prompt, system):
            if "【任务：拆分步骤】" in prompt:
                return "拆不了"
            return self._plan(True)(prompt, system)

        self.set_runner(XhFakeRunner(lambda c: RuntimeError("坏了") if c["step_id"] == "s1" else None))
        ctx = self.make_ctx(handler, confirm=lambda *a: False)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertEqual(self.actions("s1"), ["retry", "switch_tool", "switch_agent", "split", "human"])
        self.assertEqual(len(self.confirms), 1)
        status = {s["step_id"]: s["status"] for s in self.plans[-1]["steps"]}
        self.assertEqual(status["s1"], "failed")
        self.assertEqual(status["s2"], "skipped")
        self.assertFalse(self.runner.for_step("s2"))

    def test_human_continue_skips_step(self):
        def handler(prompt, system):
            if "【任务：拆分步骤】" in prompt:
                return "拆不了"
            return self._plan(True)(prompt, system)

        self.set_runner(XhFakeRunner(lambda c: RuntimeError("坏了") if c["step_id"] == "s1" else None))
        ctx = self.make_ctx(handler, confirm=lambda *a: True)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        status = {s["step_id"]: s["status"] for s in self.plans[-1]["steps"]}
        self.assertEqual(status["s1"], "skipped")
        self.assertEqual(status["s2"], "done")

    def test_retry_policy_from_safety_is_used(self):
        policy = mock.MagicMock()
        policy.next_action.return_value = "degrade"
        self.set_runner(XhFakeRunner(lambda c: RuntimeError("坏了") if c["step_id"] == "s1" else None))
        ctx = self.make_ctx(self._plan(False), tier="high")
        ctx.safety = SimpleNamespace(retry_policy=policy)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertEqual(self.actions("s1"), ["degrade"])
        policy.next_action.assert_called_with(1, mock.ANY, False)


# ============================================================
# reflection
# ============================================================
class XhFakeTool:
    def __init__(self, name, output):
        self.name = name
        self.output = output
        self.calls = []

    async def ainvoke(self, args):
        self.calls.append(args)
        return self.output


class XhReflectionTests(XhFlowTestCase):

    def test_reflection_redo_limit(self):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return {"steps": [{"id": "s1", "description": "写一段介绍", "critical": True}]}
            if "【任务：评估】" in prompt:
                return {"score": 3, "passed": False, "feedback": "不够具体"}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler, tier="max")
        xh_run(planning.xhangge_plan_and_execute(ctx, reflection=True))
        retries = xhangge_config.XHANGGE_REFLECTION_RETRIES
        self.assertEqual(len(self.runner.calls), 1 + retries)
        self.assertIn("不够具体", self.runner.calls[1]["extra"])
        evals = self.trace.of("evaluation")
        self.assertEqual(len(evals), 1 + retries)
        self.assertTrue(all(e["method"] == "llm" and e["passed"] is False for e in evals))

    def test_reflection_pass_no_redo(self):
        def handler(prompt, system):
            if "【任务：规划】" in prompt:
                return {"steps": [{"id": "s1", "description": "写一段介绍", "critical": True}]}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler)
        xh_run(planning.xhangge_plan_and_execute(ctx, reflection=True))
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(len(self.trace.of("evaluation")), 1)

    def test_program_checks(self):
        ctx = self.make_ctx()
        step = XhanggePlanStep(step_id="s1", description="输出 JSON 配置")
        r = xh_run(reflection.xhangge_evaluate_step(ctx, step, ""))
        self.assertEqual((r["passed"], r["method"]), (False, "program"))
        r = xh_run(reflection.xhangge_evaluate_step(ctx, step, "{坏的 json"))
        self.assertEqual((r["passed"], r["method"]), (False, "program"))
        r = xh_run(reflection.xhangge_evaluate_step(ctx, step, '```json\n{"a": 1}\n```'))
        self.assertEqual((r["passed"], r["method"]), (True, "program"))
        words = XhanggePlanStep(step_id="s2", description="写短文", expected_output="不少于 50 字")
        r = xh_run(reflection.xhangge_evaluate_step(ctx, words, "太短了"))
        self.assertFalse(r["passed"])
        self.assertIn("字数", r["feedback"])
        r = xh_run(reflection.xhangge_evaluate_step(ctx, words, "喵" * 60))
        self.assertTrue(r["passed"])
        self.assertEqual(reflection.xhangge_word_range("200-300字"), (200, 300))
        self.assertEqual(reflection.xhangge_word_range("100字以内"), (0, 100))
        self.assertEqual(len(self.trace.of("evaluation")), 5)
        self.assertFalse(self.llm_calls_with("【任务：评估】"))  # 程序检查优先，没调模型

    def test_program_check_runs_tests_after_confirm(self):
        step = XhanggePlanStep(step_id="s1", description="实现函数", agent="coding",
                               tools=["xhangge_run_command"],
                               expected_output="运行 `python -m unittest` 测试通过")
        ok_tool = XhFakeTool("xhangge_run_command", "退出码 0\nOK")
        ctx = self.make_ctx(domain="coding", tools_factory=lambda d, tool_names=None: [ok_tool])
        r = xh_run(reflection.xhangge_evaluate_step(ctx, step, "写好了"))
        self.assertEqual((r["passed"], r["method"]), (True, "program"))
        self.assertEqual(ok_tool.calls, [{"command": "python -m unittest"}])
        self.assertEqual(self.confirms[0][1], "python -m unittest")

        bad_tool = XhFakeTool("xhangge_run_command", "退出码 1\nFAILED")
        ctx = self.make_ctx(domain="coding", tools_factory=lambda d, tool_names=None: [bad_tool])
        r = xh_run(reflection.xhangge_evaluate_step(ctx, step, "写好了"))
        self.assertFalse(r["passed"])

        # 用户拒绝跑测试：不执行命令，退回模型评估
        never = XhFakeTool("xhangge_run_command", "退出码 0")
        ctx = self.make_ctx(domain="coding", confirm=lambda *a: False,
                            tools_factory=lambda d, tool_names=None: [never])
        r = xh_run(reflection.xhangge_evaluate_step(ctx, step, "写好了"))
        self.assertEqual(r["method"], "llm")
        self.assertEqual(never.calls, [])

    def test_record_lesson_and_context(self):
        ctx = self.make_ctx(domain="coding")
        reflection.xhangge_record_failure_lesson(ctx, "跑测试", "缺少 pytest", "先装依赖")
        self.memory.add_lesson.assert_called_once_with(
            "跑测试", "缺少 pytest", "先装依赖", scope=mock.ANY, domain="coding")
        reflection.xhangge_record_failure_lesson(ctx, "跑测试", "缺少 pytest", "先装依赖")
        self.assertEqual(self.memory.add_lesson.call_count, 1)  # 同一次运行去重
        self.assertEqual(self.trace.of("lesson")[0]["scene"], "跑测试")

        self.memory.search_lessons.return_value = ["教训A", "教训B"]
        text = reflection.xhangge_lessons_context(ctx, "写代码")
        self.assertTrue(text.startswith("【以往的经验教训】"))
        self.assertIn("1. 教训A", text)
        self.assertIn("2. 教训B", text)
        self.memory.search_lessons.assert_called_with("写代码", k=3, domain="coding")
        self.memory.search_lessons.return_value = []
        self.assertEqual(reflection.xhangge_lessons_context(ctx, "写代码"), "")
        self.memory.search_lessons.side_effect = RuntimeError("库坏了")
        self.assertEqual(reflection.xhangge_lessons_context(ctx, "写代码"), "")

    def test_lesson_failures_are_silent_and_summarize(self):
        sys.modules["memory.service"] = xh_module("memory.service")  # 没有服务函数
        ctx = self.make_ctx()
        reflection.xhangge_record_failure_lesson(ctx, "场景", "错误")
        self.assertFalse(self.trace.of("lesson")[0]["stored"])
        sys.modules["memory.service"] = xh_module(
            "memory.service", xhangge_get_memory_service=lambda: self.memory)
        lesson = xh_run(reflection.xhangge_summarize_lesson(ctx, "场景2", "错误2"))
        self.assertEqual(lesson["fix"], "正确做法X")
        self.memory.add_lesson.assert_called_with("场景X", "错误X", "正确做法X", scope="范围X",
                                                  domain="general")

    def test_planner_sees_lessons(self):
        ctx = self.make_ctx(extra={"lessons": ["别用过时的 API"]})
        xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertIn("别用过时的 API", self.llm_calls_with("【任务：规划】")[0])


# ============================================================
# orchestrator
# ============================================================
class XhOrchestratorTests(XhFlowTestCase):

    def _route(self, mode, agents=("research", "writing"), **kw):
        return XhanggeRoutePlan(execution="plan_execute", multi_agent=True, collab_mode=mode,
                                agents=list(agents), **kw)

    def test_linear_passes_output_forward(self):
        ctx = self.make_ctx()
        text = xh_run(orchestrator.xhangge_run_multi_agent(ctx, self._route("linear")))
        self.assertEqual([c["agent"] for c in self.runner.calls], ["research", "writing"])
        second = self.runner.calls[1]["task"]
        self.assertIn("【上一位（researchagent）的产出】", second)
        self.assertIn("结果:", second)
        self.assertIn("【运行状态】", second)
        self.assertTrue(text.startswith("结果:"))
        self.assertIn("写成文章", text)
        self.assertEqual(len(self.trace.of("agent_input")), 2)
        self.assertEqual(len(self.trace.of("agent_output")), 2)
        self.assertTrue(any(icon == "agent" and "派发给" in t for icon, t in self.cards))
        self.assertEqual(set(self.plans[-1]), {"run_id", "goal", "steps", "version"})

    def test_linear_fallback_when_supervisor_fails(self):
        ctx = self.make_ctx(lambda p, s: "乱说" if "【任务：线性编排】" in p else xh_default_handler(p, s),
                            goal="原始目标")
        xh_run(orchestrator.xhangge_run_multi_agent(ctx, self._route("linear")))
        self.assertEqual([c["agent"] for c in self.runner.calls], ["research", "writing"])

    def test_parallel_dispatch_and_summary(self):
        self.set_runner(XhFakeRunner(delay=0.03))
        ctx = self.make_ctx()
        text = xh_run(orchestrator.xhangge_run_multi_agent(ctx, self._route("parallel")))
        self.assertEqual(len(self.runner.calls), 3)
        self.assertGreaterEqual(self.runner.max_active, 2)
        self.assertLessEqual(self.runner.max_active, xhangge_config.XHANGGE_PARALLEL_LIMIT)
        self.assertIn("汇总喵", text)
        self.assertEqual(len(self.trace.of("agent_input")), 3)
        self.assertEqual(len(self.trace.of("agent_output")), 3)
        self.assertTrue(self.llm_calls_with("【任务：汇总】"))

    def test_dynamic_round_limit(self):
        ctx = self.make_ctx()
        text = xh_run(orchestrator.xhangge_run_multi_agent(ctx, self._route("dynamic")))
        self.assertEqual(len(self.llm_calls_with("【任务：动态派发】")), orchestrator.XHANGGE_DYNAMIC_MAX_ROUNDS)
        self.assertEqual(len(self.runner.calls), orchestrator.XHANGGE_DYNAMIC_MAX_ROUNDS)
        self.assertIn("汇总喵", text)
        self.assertTrue(any(d.get("reason") == "达到最大轮数" for d in self.trace.of("plan")))

    def test_dynamic_finishes_early(self):
        state = {"n": 0}

        def handler(prompt, system):
            if "【任务：动态派发】" in prompt:
                state["n"] += 1
                if state["n"] == 1:
                    return {"done": False, "dispatch": [{"agent": "research", "task": "查"},
                                                        {"agent": "writing", "task": "写"}]}
                return {"done": True, "reason": "够了"}
            return xh_default_handler(prompt, system)

        ctx = self.make_ctx(handler)
        xh_run(orchestrator.xhangge_run_multi_agent(ctx, self._route("dynamic")))
        self.assertEqual(state["n"], 2)
        self.assertEqual(len(self.runner.calls), 2)
        self.assertEqual(len(self.trace.of("agent_output")), 2)

    def test_parallel_coding_max_falls_back_to_serial_when_git_refused(self):
        class FakeWM:
            def __init__(self, repo):
                self.repo = repo

            def ensure_repo(self, ask_human):
                return ask_human("初始化 git 仓库喵", self.repo, "")

        sys.modules["agent_safety.coordinator"] = xh_module(
            "agent_safety.coordinator", XhanggeWorkspaceManager=FakeWM,
            XhanggeIntegrator=mock.MagicMock())
        self.set_runner(XhFakeRunner(delay=0.02))
        ctx = self.make_ctx(domain="coding", tier="max", work_dir=self.tmp.name,
                            confirm=lambda *a: False)
        ctx.safety = XhFakeCoordinator()
        route = self._route("parallel", agents=("coding",))
        xh_run(orchestrator.xhangge_run_multi_agent(ctx, route))
        self.assertEqual(self.confirms[0][0], "初始化 git 仓库喵")
        self.assertEqual(len(self.runner.calls), 3)
        self.assertEqual(self.runner.max_active, 1)           # 退回串行
        self.assertTrue(any(d.get("mode") == "serial" for d in self.trace.of("lease")))
        self.assertEqual(len(ctx.safety.released), 3)         # max 档每个子任务都走了租约


# ============================================================
# workflows
# ============================================================
class XhWorkflowTests(XhFlowTestCase):

    def test_registry_has_seven_workflows(self):
        expected = {"writing", "quiz", "coding_learning", "daily_study", "paper_reading",
                    "exam_review", "research_report"}
        self.assertEqual(set(workflows.XHANGGE_WORKFLOWS), expected)
        for spec in workflows.XHANGGE_WORKFLOWS.values():
            self.assertTrue(spec["title"] and spec["description"])
            for entry in spec["steps"]:
                self.assertIsInstance(entry["step"], XhanggePlanStep)
                self.assertTrue(entry["prompt"])

    def _run(self, name, **kw):
        ctx = self.make_ctx(**kw)
        text = xh_run(workflows.xhangge_run_workflow(ctx, name))
        self.assertTrue(text.strip())
        self.assertTrue(self.trace.of("step_start"))
        self.assertFalse(self.llm_calls_with("【任务：规划】"))  # 静态 workflow 不调规划器
        return ctx, text

    def test_writing_low_and_max(self):
        self._run("writing", goal="写一篇关于秋天的散文")
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["w1", "w2", "w3", "w4"])
        self.assertFalse(self.trace.of("evaluation"))
        self.runner.calls.clear()
        _, text = self._run("writing", goal="写一篇关于秋天的散文", tier="max")
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["w1", "w2", "w3", "w4", "w5", "w6"])
        self.assertEqual(self.runner.calls[4]["agent"], "reviewer")
        self.assertIn("评审意见", self.runner.calls[5]["task"])
        self.assertEqual(len(self.trace.of("evaluation")), 3)   # w2/w3/w6 是关键步骤
        self.assertIn("w6", self.runner.calls[5]["step_id"])
        self.assertTrue(text.startswith("结果:"))

    def test_quiz_parallel_questions(self):
        self.set_runner(XhFakeRunner(delay=0.03))
        _, text = self._run("quiz", goal="给我出点 Python 列表的题")
        ids = [c["step_id"] for c in self.runner.calls]
        self.assertEqual(ids[0], "k1")
        self.assertEqual(set(ids[1:4]), {"q1", "q2", "q3"})
        self.assertEqual(ids[4:], ["v1", "m1"])
        self.assertGreaterEqual(self.runner.max_active, 2)
        self.assertIn("Markdown", text)

    def test_paper_reading(self):
        _, text = self._run("paper_reading", goal="帮我读这篇 Transformer 论文")
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["p1", "p2", "p3"])
        self.assertIn("问题-方法-结果-局限", text)
        self.assertIn("研读问答", text)

    def test_exam_review_schedules_reminders(self):
        _, text = self._run("exam_review", goal="整理我这次数学考试的错题")
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["x1", "x2", "x3", "x4"])
        self.reminders.assert_called_once()
        args, kwargs = self.reminders.call_args
        self.assertEqual(kwargs["days"], (1, 2, 4, 7, 15))
        self.assertIn("已安排", text)

    def test_research_report_tools(self):
        _, text = self._run("research_report", goal="调研 2026 年的本地大模型")
        by = {c["step_id"]: c for c in self.runner.calls}
        self.assertEqual(by["r1"]["tools"], ["xhangge_search_web"])
        self.assertEqual(by["r2"]["tools"], ["xhangge_search_kb"])
        self.assertEqual(by["r4"]["agent"], "writing")
        self.assertIn("带引用", by["r4"]["task"])
        self.assertTrue(text.startswith("结果:"))

    def test_daily_study_subjects(self):
        self._run("daily_study", goal="帮我批改这篇英语作文")
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["e1", "e2", "e3"])
        self.assertIn("作文批改", self.runner.calls[0]["task"])
        self.runner.calls.clear()
        self._run("daily_study", goal="解方程 2x+3=7")
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["m1", "m2", "m3"])
        self.runner.calls.clear()
        self._run("daily_study", goal="帮我讲讲古诗《静夜思》")
        self.assertEqual([c["step_id"] for c in self.runner.calls][0], "y1")
        self.assertIn("古诗文", self.runner.calls[0]["task"])
        self.runner.calls.clear()
        self._run("daily_study", goal="讲讲牛顿第二定律")
        self.assertEqual([c["step_id"] for c in self.runner.calls][0], "g1")
        self.assertIn("物理", self.runner.calls[0]["task"])
        self.runner.calls.clear()
        self._run("daily_study", goal="随便学点什么")   # 规则不中 → 问模型 → 通用
        self.assertTrue(self.llm_calls_with("【任务：识别科目】"))
        self.assertEqual(self.runner.calls[0]["step_id"], "g1")

    def test_unknown_workflow_falls_back_to_planning(self):
        ctx = self.make_ctx()
        xh_run(workflows.xhangge_run_workflow(ctx, "不存在"))
        self.assertTrue(self.llm_calls_with("【任务：规划】"))


class XhCodingLearningTests(XhFlowTestCase):

    def setUp(self):
        super().setUp()
        from models.xhangge_db import XhanggeDatabase
        self.db = XhanggeDatabase(db_path=Path(self.tmp.name) / "chat.db")
        self.addCleanup(self._close_db)
        self.sid = self.db.create_session()
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        self.db.xhangge_ensure_course(self.sid, str(self.project))

        def behavior(call):
            sid = call["step_id"]
            if sid == "c1":
                return "大纲如下喵：\n第1章 变量与类型\n第2章 函数"
            if sid == "c4":
                return "代码写得不错，有一处缩进问题。\n【结论】通过"
            if sid == "c6":
                return "## 易错点\n- 忘记缩进"
            return None

        self.set_runner(XhFakeRunner(behavior))

    def _close_db(self):
        for name in ("xhangge_close", "close"):
            fn = getattr(self.db, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                return

    def _ctx(self, goal, **kw):
        return self.make_ctx(goal=goal, db=self.db, session_id=self.sid, domain="coding",
                             work_dir=str(self.project), **kw)

    def test_full_chapter_cycle(self):
        # 第一轮：大纲 → 三段式知识点 → 挖空 MVP，然后等用户写
        text = xh_run(workflows.xhangge_run_workflow(self._ctx("我想学 Python 基础"), "coding_learning"))
        self.assertIn(workflows.XHANGGE_WAIT_TEXT, text)
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["c1", "c2", "c3"])
        course = self.db.xhangge_get_course(self.sid)
        self.assertEqual([c["title"] for c in course.chapters], ["变量与类型", "函数"])
        self.assertEqual(course.current_chapter, 1)
        self.assertIn("第01章-变量与类型", self.runner.calls[2]["task"])
        self.assertIn("xhangge_write_file", self.runner.calls[2]["tools"])
        pending = [s["step_id"] for s in self.plans[-1]["steps"] if s["status"] == "pending"]
        self.assertEqual(pending, ["c4", "c5", "c6", "c7"])

        # 第二轮（新的运行上下文，进度从 xh_wf_progress 表恢复）：用户还没写完 → 只答疑
        self.runner.calls.clear()
        text = xh_run(workflows.xhangge_run_workflow(self._ctx("TODO 那里怎么写？"), "coding_learning"))
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["c4q"])
        self.assertIn(workflows.XHANGGE_WAIT_TEXT, text)

        # 第三轮：写完了 → 检验 → 问答 → 笔记 → 提醒 → 推进到第 2 章
        self.runner.calls.clear()
        chapter_dir = self.project / "第01章-变量与类型"
        chapter_dir.mkdir(exist_ok=True)
        (chapter_dir / "exercise.py").write_text("x = 1\n", encoding="utf-8")
        text = xh_run(workflows.xhangge_run_workflow(self._ctx("我写完了"), "coding_learning"))
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["c4", "c5", "c6"])
        self.assertIn("exercise.py", self.runner.calls[0]["task"])
        notes = chapter_dir / workflows.XHANGGE_NOTES_FILENAME
        self.assertTrue(notes.is_file())
        self.assertIn("忘记缩进", notes.read_text(encoding="utf-8"))
        self.reminders.assert_called_once()
        args, kwargs = self.reminders.call_args
        self.assertEqual(args[0], self.sid)
        self.assertIn("变量与类型", args[1])
        self.assertEqual(kwargs["days"], (1, 2, 4, 7, 15))
        self.assertEqual(self.db.xhangge_get_course(self.sid).current_chapter, 2)
        self.assertIn("第 2 章", text)

        # 第四轮（max 档）：新章节，关键步骤启用评估
        self.runner.calls.clear()
        xh_run(workflows.xhangge_run_workflow(self._ctx("开始下一章", tier="max"), "coding_learning"))
        self.assertEqual([c["step_id"] for c in self.runner.calls], ["c2", "c3"])
        self.assertIn("第02章-函数", self.runner.calls[1]["task"])
        evaluated = {e["step_id"] for e in self.trace.of("evaluation")}
        self.assertEqual(evaluated, {"c2", "c3"})

    def test_check_not_passed_stays_in_check(self):
        xh_run(workflows.xhangge_run_workflow(self._ctx("我想学 Python 基础"), "coding_learning"))
        self.set_runner(XhFakeRunner(lambda c: "还有 bug\n【结论】未通过" if c["step_id"] == "c4" else None))
        text = xh_run(workflows.xhangge_run_workflow(self._ctx("写好了"), "coding_learning"))
        self.assertIn("改好了再告诉我喵", text)
        self.reminders.assert_not_called()
        self.assertEqual(workflows.xhangge_load_workflow_progress(self._ctx("x"), "coding_learning")["stage"],
                         "check")


# ============================================================
# safety_bridge
# ============================================================
class XhSafetyBridgeTests(XhFlowTestCase):

    def _step(self, sid="s1", **kw):
        return XhanggePlanStep(step_id=sid, description="改代码", agent="coding", **kw)

    def _factory(self, value="我的结果"):
        calls = []

        async def factory():
            calls.append(1)
            return value
        return factory, calls

    def test_commit_rejected_uses_new_generation(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = XhFakeCoordinator(reject_commit=True)
        step = self._step()
        factory, calls = self._factory()
        out = xh_run(safety_bridge.xhangge_run_step_safely(ctx, step, factory))
        self.assertEqual(out, "新代次结果")
        self.assertEqual(calls, [1])
        self.assertEqual(ctx.safety.released, ["s1"])
        self.assertIn(("hb_stop", "s1"), ctx.safety.calls)
        actions = [d["action"] for d in self.trace.of("lease")]
        self.assertIn("acquired", actions)
        self.assertIn("commit_rejected", actions)
        self.assertIn("released", actions)
        self.assertEqual(ctx.safety.saved[-1]["phase"], "done")

    def test_resume_from_checkpoint(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = XhFakeCoordinator(checkpoint={"phase": "done", "result": "检查点结果"})
        factory, calls = self._factory()
        out = xh_run(safety_bridge.xhangge_run_step_safely(ctx, self._step(), factory))
        self.assertEqual(out, "检查点结果")
        self.assertEqual(calls, [])
        self.assertEqual(ctx.safety.committed, [("s1", "检查点结果")])
        self.assertIn("resume_checkpoint", [d["action"] for d in self.trace.of("lease")])

    def test_reuse_committed_result_without_lease(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = XhFakeCoordinator(existing={("run-test", "s1"): (3, "已提交的结果")})
        factory, calls = self._factory()
        out = xh_run(safety_bridge.xhangge_run_step_safely(ctx, self._step(), factory))
        self.assertEqual(out, "已提交的结果")
        self.assertEqual(calls, [])
        self.assertEqual(ctx.safety.calls, [])

    def test_wait_for_lease_then_take_over(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = XhFakeCoordinator(deny_times=2)
        factory, calls = self._factory()
        with mock.patch.object(safety_bridge, "XHANGGE_LEASE_POLL_SECONDS", 0.01):
            out = xh_run(safety_bridge.xhangge_run_step_safely(ctx, self._step(), factory))
        self.assertEqual(out, "我的结果")
        self.assertEqual([c for c in ctx.safety.calls if c[0] == "acquire"], [("acquire", "s1")] * 3)
        self.assertIn("wait", [d["action"] for d in self.trace.of("lease")])

    def test_wait_timeout_degrades(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = XhFakeCoordinator(deny_times=10 ** 6)
        factory, calls = self._factory()
        with mock.patch.object(safety_bridge, "XHANGGE_LEASE_POLL_SECONDS", 0.005), \
                mock.patch.object(safety_bridge, "XHANGGE_LEASE_WAIT_LIMIT", 0.03):
            out = xh_run(safety_bridge.xhangge_run_step_safely(ctx, self._step(), factory))
        self.assertEqual(out, "我的结果")
        actions = [d["action"] for d in self.trace.of("lease")]
        self.assertIn("wait_timeout", actions)
        self.assertIn("degraded", actions)

    def test_heartbeat_lost_marks_step(self):
        ctx = self.make_ctx(tier="max")
        coord = XhFakeCoordinator()
        ctx.safety = coord
        step = self._step()

        async def factory():
            coord.on_lost()          # 心跳线程报告租约丢失
            return "跑完了"
        out = xh_run(safety_bridge.xhangge_run_step_safely(ctx, step, factory))
        self.assertEqual(out, "跑完了")
        self.assertIn("疑似断连", step.error)
        self.assertIn("lost", [d["action"] for d in self.trace.of("lease")])

    def test_executor_uses_safety_on_max(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = XhFakeCoordinator(reject_commit=True)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        self.assertEqual(ctx.safety.released, ["s1", "s2"])
        results = {s["step_id"]: s["result"] for s in self.plans[-1]["steps"]}
        self.assertEqual(results, {"s1": "新代次结果", "s2": "新代次结果"})

    def test_make_safety(self):
        self.assertIsNone(safety_bridge.xhangge_make_safety(self.make_ctx(tier="high")))
        created = []

        class FakeCoord:
            def __init__(self, db_path=None, owner_prefix="snowcat"):
                created.append((db_path, owner_prefix))
        sys.modules["agent_safety.coordinator"] = xh_module("agent_safety.coordinator",
                                                            XhanggeSafetyCoordinator=FakeCoord)
        self.assertIsInstance(safety_bridge.xhangge_make_safety(self.make_ctx(tier="max")), FakeCoord)
        self.assertEqual(created, [(None, "snowcat")])

        class Broken:
            def __init__(self, **kw):
                raise RuntimeError("库打不开")
        sys.modules["agent_safety.coordinator"] = xh_module("agent_safety.coordinator",
                                                            XhanggeSafetyCoordinator=Broken)
        self.assertIsNone(safety_bridge.xhangge_make_safety(self.make_ctx(tier="max")))

    def test_parallel_code_changes_refused_git(self):
        asked = []

        class FakeWM:
            def __init__(self, repo):
                pass

            def ensure_repo(self, ask_human):
                asked.append(1)
                return ask_human("初始化 git 仓库喵", "repo", "")
        sys.modules["agent_safety.coordinator"] = xh_module(
            "agent_safety.coordinator", XhanggeWorkspaceManager=FakeWM, XhanggeIntegrator=object)
        ctx = self.make_ctx(tier="max", domain="coding", work_dir=self.tmp.name,
                            confirm=lambda *a: False)

        async def run_one(step, path):
            raise AssertionError("不应该执行")
        report = xh_run(safety_bridge.xhangge_parallel_code_changes(ctx, [self._step()], run_one))
        self.assertEqual(report["mode"], "serial")
        self.assertEqual(asked, [1])
        self.assertEqual(len(self.confirms), 1)

    def test_parallel_code_changes_worktrees_and_integration(self):
        base = Path(self.tmp.name)
        log = {"created": [], "removed": [], "integrate": None}

        class FakeWM:
            def __init__(self, repo):
                pass

            def ensure_repo(self, ask_human):
                return True

            def create_worktree(self, task_id, step_id, base_rev=None):
                path = base / f"wt-{step_id}"
                path.mkdir()
                log["created"].append(step_id)
                return str(path), f"snowcat/{step_id}", "abc123"

            def remove_worktree(self, path, branch, delete_branch=True):
                log["removed"].append((Path(path).name, delete_branch))
                return True

        class FakeIntegrator:
            def __init__(self, repo, wm):
                pass

            def integrate(self, branches, verify_cmd=None, on_conflict=None):
                log["integrate"] = (list(branches), verify_cmd, on_conflict("snowcat/s2", ["a.py"]))
                return {"merged": ["snowcat/s1"], "skipped": ["snowcat/s2"], "conflicts": []}

        sys.modules["agent_safety.coordinator"] = xh_module(
            "agent_safety.coordinator", XhanggeWorkspaceManager=FakeWM,
            XhanggeIntegrator=FakeIntegrator)
        ctx = self.make_ctx(tier="max", domain="coding", work_dir=self.tmp.name,
                            extra={"verify_cmd": "python -m unittest"})
        steps = [self._step("s2", depends_on=["s1"]), self._step("s1")]

        async def run_one(step, path):
            Path(path, f"{step.step_id}.py").write_text("print(1)\n", encoding="utf-8")
            return f"改好了 {step.step_id}"
        report = xh_run(safety_bridge.xhangge_parallel_code_changes(ctx, steps, run_one))
        self.assertEqual(report["mode"], "parallel")
        self.assertEqual(report["results"], {"s1": "改好了 s1", "s2": "改好了 s2"})
        branches, verify_cmd, decision = log["integrate"]
        self.assertEqual(branches, ["snowcat/s1", "snowcat/s2"])   # 按依赖顺序合并
        self.assertEqual(verify_cmd, ["python", "-m", "unittest"])  # 集成器只收参数数组
        self.assertEqual(decision, "skip")                         # 冲突时用户选择跳过
        # 已合并的分支删除；被跳过的分支保留，改动不丢
        self.assertEqual(sorted(log["removed"]), [("wt-s1", True), ("wt-s2", False)])
        labels = [c[0] for c in self.confirms]
        self.assertIn("合并后运行验收命令喵", labels)
        self.assertIn("合并冲突喵", labels)

    def test_idempotent_tool_call(self):
        ctx = self.make_ctx(tier="max", work_dir=self.tmp.name)
        ctx.safety = XhFakeCoordinator()
        sys.modules["agent_safety.coordinator"] = xh_module(
            "agent_safety.coordinator",
            xhangge_op_id=lambda tool, args, step_id: f"{tool}:{args['path']}:{step_id}")
        step = self._step()
        writes = []

        def do_write():
            writes.append(1)
            Path(self.tmp.name, "a.txt").write_text("内容", encoding="utf-8")
            return "已写入"
        args = {"path": "a.txt", "content": "内容"}
        for _ in range(2):
            out = xh_run(safety_bridge.xhangge_idempotent_tool_call(
                ctx, step, "xhangge_write_file", args, do_write))
            self.assertEqual(out, "已写入")
        self.assertEqual(writes, [1])
        self.assertIn("xhangge_write_file:a.txt:s1", ctx.safety.ops)
        verify = safety_bridge._xhangge_make_verify(ctx, "xhangge_write_file", args)
        self.assertTrue(verify())
        Path(self.tmp.name, "a.txt").write_text("别的", encoding="utf-8")
        self.assertIsNone(verify())
        Path(self.tmp.name, "a.txt").unlink()
        self.assertFalse(verify())
        # 安全层无法确认状态时宁可不做
        class Uncertain(XhFakeCoordinator):
            def run_idempotent(self, *a, **kw):
                raise RuntimeError("无法确认")
        ctx.safety = Uncertain()
        out = xh_run(safety_bridge.xhangge_idempotent_tool_call(
            ctx, step, "xhangge_write_file", {"path": "b.txt", "content": "x"}, do_write))
        self.assertIn("跳过", out)
        self.assertEqual(writes, [1])
        # 工具自身出错：原样上抛
        def boom():
            raise ValueError("磁盘满了")
        ctx.safety = XhFakeCoordinator()
        with self.assertRaises(ValueError):
            xh_run(safety_bridge.xhangge_idempotent_tool_call(
                ctx, step, "xhangge_write_file", {"path": "c.txt", "content": "x"}, boom))
        # 没有协调器：直接执行
        ctx.safety = None
        xh_run(safety_bridge.xhangge_idempotent_tool_call(ctx, step, "xhangge_write_file", args, do_write))
        self.assertEqual(writes, [1, 1])


# ============================================================
# 同事模块的真实导入（文件存在时才检查）
# ============================================================
class XhRealSafetyTests(XhFlowTestCase):
    """agent_safety 已存在时，用真实协调器（临时库）跑一遍租约 / fencing / 续跑。"""

    def setUp(self):
        super().setUp()
        try:
            from agent_safety.coordinator import XhanggeSafetyCoordinator
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"agent_safety 不可用：{exc}")
        self.coord = XhanggeSafetyCoordinator(db_path=Path(self.tmp.name) / "safety.db")
        self.addCleanup(self.coord.close)

    def test_real_round_trip(self):
        ctx = self.make_ctx(tier="max")
        ctx.safety = self.coord
        step = XhanggePlanStep(step_id="s1", description="写", agent="general")
        calls = []

        async def factory():
            calls.append(1)
            return "真实结果"
        self.assertEqual(xh_run(safety_bridge.xhangge_run_step_safely(ctx, step, factory)), "真实结果")
        # 同一 run_id 再跑：直接复用已提交结果，不再执行
        self.assertEqual(xh_run(safety_bridge.xhangge_run_step_safely(ctx, step, factory)), "真实结果")
        self.assertEqual(calls, [1])
        # 旧代次提交被拒
        old = self.coord.acquire("run-test", "s2", 5)
        self.coord.release(old)
        new = self.coord.acquire("run-test", "s2", 5)
        self.assertFalse(self.coord.commit_result(old, "旧"))
        self.assertTrue(self.coord.commit_result(new, "新"))
        self.coord.release(new)

    def test_real_retry_policy_in_executor(self):
        self.set_runner(XhFakeRunner(lambda c: RuntimeError("超时") if c["step_id"] == "s1" else None))
        ctx = self.make_ctx(tier="high")
        ctx.safety = SimpleNamespace(retry_policy=self.coord.retry_policy)
        xh_run(planning.xhangge_plan_and_execute(ctx))
        # 真实策略：前 3 次 retry/switch_tool/switch_agent，超过上限后非关键步骤降级
        self.assertEqual(self.actions("s1"), ["retry", "switch_tool", "switch_agent", "degrade"])


class XhRealModuleTests(unittest.TestCase):

    def _real(self, name):
        path = ROOT / "agent_runtime" / f"{name}.py"
        if not path.is_file():
            self.skipTest(f"agent_runtime/{name}.py 还不存在")
        sys.modules.pop(f"agent_runtime.{name}", None)
        import importlib
        return importlib.import_module(f"agent_runtime.{name}")

    def test_runner_contract(self):
        mod = self._real("runner")
        fn = mod.xhangge_run_agent
        self.assertTrue(inspect.iscoroutinefunction(fn))
        params = inspect.signature(fn).parameters
        for p in ("tool_names", "extra_system", "step_id"):
            self.assertIn(p, params)

    def test_agents_contract(self):
        mod = self._real("agents")
        names = [n if isinstance(n, str) else getattr(n, "name", None) for n in mod.xhangge_list_agents()]
        for n in planning.XHANGGE_DOMAIN_AGENTS:
            self.assertIn(n, names)
        spec = mod.xhangge_get_agent_spec("reviewer", "max")
        for attr in ("name", "title", "description", "system_prompt", "tools"):
            self.assertTrue(hasattr(spec, attr))

    def test_reminders_contract(self):
        mod = self._real("reminders")
        params = inspect.signature(mod.xhangge_schedule_reviews).parameters
        self.assertIn("days", params)


if __name__ == "__main__":
    unittest.main()
