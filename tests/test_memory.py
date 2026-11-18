# Author: xhangge
"""记忆系统（memory/）单元测试：全部离线。

- 临时目录存放 memory.db / chroma / entity.db，不碰 ~/.xh_snowcat；
- 桩嵌入器：字符 + 二元组哈希成确定性向量（文字越像，向量越像）；
- 桩模型：按提示词关键字路由返回固定 JSON；
- 注入 Fernet 密钥，绝不访问钥匙串；同步执行 / 排队执行两种桩调度器。
"""

import hashlib
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, List

from cryptography.fernet import Fernet
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from memory.common import xhangge_cosine, xhangge_split_turns
from memory.entity import XhanggeEntityStore
from memory.gate import xhangge_gate_llm, xhangge_gate_rule, xhangge_should_retrieve
from memory.long_term import xhangge_rank_score, xhangge_session_collection
from memory.service import XhanggeMemoryService, xhangge_deidentify

SETTINGS = {"memory": {"enabled": True, "deep_consolidation": "daily", "redact_online": True}}
DAY = 86400.0


# ============================================================
# 桩：嵌入器 / 模型 / 调度器 / 数据库
# ============================================================
class StubEmbedder:
    """确定性哈希向量：每个字符和相邻二元组哈希到 256 维中的一格。"""

    dim = 256

    def _vec(self, text):
        vec = [0.0] * self.dim
        text = str(text)
        grams = list(text) + [text[i:i + 2] for i in range(len(text) - 1)]
        for g in grams:
            if not g.strip():
                continue
            idx = int(hashlib.md5(g.encode("utf-8")).hexdigest(), 16) % self.dim
            vec[idx] += 1.0
        return vec

    def get_text_embedding(self, text):
        return self._vec(text)

    def get_query_embedding(self, text):
        return self._vec(text)


class RouterLLM(BaseChatModel):
    """按提示词里的关键字返回预设文本；handlers: [(关键字, 文本或函数)]。"""

    handlers: List[Any] = []
    calls: List[str] = []
    delay: float = 0.0

    @property
    def _llm_type(self):
        return "xh-router-stub"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        prompt = str(messages[-1].content)
        self.calls.append(prompt)
        if self.delay:
            time.sleep(self.delay)
        text = "{}"
        for keyword, reply in self.handlers:
            if keyword in prompt:
                text = reply(prompt) if callable(reply) else reply
                break
        if isinstance(text, Exception):
            raise text
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


class SyncScheduler:
    """同步执行的桩调度器（submit 时立刻跑完）。"""

    def __init__(self):
        self.submitted = []

    def submit(self, name, fn, *args, category="general", session_id=None, wait_idle=True, **kw):
        self.submitted.append({"name": name, "category": category, "session_id": session_id})
        ctx = SimpleNamespace(cancelled=False, progress=lambda text: None)
        fn(ctx, *args, **kw)
        return len(self.submitted)


class QueueScheduler(SyncScheduler):
    """只排队不执行，run_all() 时才跑（用来测"正在跑时不重复提交"）。"""

    def __init__(self):
        super().__init__()
        self.queue = []

    def submit(self, name, fn, *args, category="general", session_id=None, wait_idle=True, **kw):
        self.submitted.append({"name": name, "category": category, "session_id": session_id})
        self.queue.append((fn, args, kw))
        return len(self.submitted)

    def run_all(self):
        while self.queue:
            fn, args, kw = self.queue.pop(0)
            fn(SimpleNamespace(cancelled=False, progress=lambda text: None), *args, **kw)


class FakeDB:
    """只实现记忆服务用到的几个方法。"""

    def __init__(self, memory_enabled=True, online=False):
        self.messages = {}
        self.memory_enabled = memory_enabled
        self.online = online
        self._next = 1

    def add(self, sid, role, content):
        self.messages.setdefault(sid, []).append(
            {"id": self._next, "role": role, "content": content, "xhangge_is_skill": 0})
        self._next += 1
        return self._next - 1

    def turn(self, sid, user, assistant="好的喵"):
        uid = self.add(sid, "user", user)
        self.add(sid, "assistant", assistant)
        return uid

    def get_messages(self, sid, exclude_skill=False):
        return [dict(m) for m in self.messages.get(sid, [])]

    def xhangge_get_session_state(self, sid):
        return SimpleNamespace(session_id=sid, memory_enabled=self.memory_enabled)

    def xhangge_get_active_model_config(self):
        return SimpleNamespace(name="在线") if self.online else None


class MemoryTestBase(unittest.TestCase):
    """每个用例一套全新的临时目录 + 服务实例。"""

    scheduler_cls = SyncScheduler

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.clock = 1_800_000_000.0
        self.key = Fernet.generate_key()
        self.llm = RouterLLM(handlers=[], calls=[])
        self.scheduler = self.scheduler_cls()
        self.db = FakeDB()
        self.svc = self.make_service()

    def make_service(self):
        return XhanggeMemoryService(
            memory_db_path=self.tmp / "memory.db", chroma_dir=self.tmp / "memory_chroma",
            entity_db_path=self.tmp / "entity_memory.db", entity_key=self.key,
            embedder=StubEmbedder(), llm_factory=lambda db: self.llm,
            scheduler=self.scheduler, now=lambda: self.clock)

    def tearDown(self):
        try:
            self.svc.store.close()
            self.svc.entities.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def route(self, keyword, reply):
        # 注意：pydantic 会复制传入的列表，所以直接改模型实例上的 handlers
        self.llm.handlers.insert(0, (keyword, reply))

    def add_memory(self, sid, text, mem_type="episodic", importance=0.5):
        vec = StubEmbedder().get_text_embedding(text)
        return self.svc.long_term.add(xhangge_session_collection(sid), text, vec,
                                      mem_type=mem_type, importance=importance, source="test")


# ============================================================
# 1. 短期记忆
# ============================================================
class ShortTermTests(MemoryTestBase):
    def test_three_kinds_update_and_pending_promoted(self):
        self.route("记忆整理员", json.dumps({
            "current_goals": [{"text": "准备考研数学", "confidence": 0.9}],
            "confirmed_facts": [{"text": "用户是大三学生", "confidence": "0.95"}],
            "pending_facts": [{"text": "用户目标数学130分", "confidence": 0.5,
                               "source_message_id": "9999"}],
        }, ensure_ascii=False))
        uid = self.db.turn(1, "我大三，在准备考研数学，大概想考130吧")
        self.svc.on_turn_finished(self.db, 1, SETTINGS)
        st = self.svc.short_term(1)
        self.assertEqual([i["text"] for i in st["current_goals"]], ["准备考研数学"])
        self.assertEqual(st["confirmed_facts"][0]["confidence"], 0.95)
        pending = st["pending_facts"][0]
        self.assertEqual(pending["text"], "用户目标数学130分")
        # 模型编造的来源 id 不在本轮里 → 改记为本轮用户消息 id
        self.assertEqual(pending["source_message_id"], str(uid))

        # 第二轮：用户证实 → pending 升级为 confirmed；模型没提旧事实也不会被删
        self.llm.handlers.clear()
        self.route("记忆整理员", '好的：```json\n{"promote": ["用户目标数学130分"], '
                                 '"current_goals": []}\n```')
        uid2 = self.db.turn(1, "对，就是130分")
        self.svc.on_turn_finished(self.db, 1, SETTINGS)
        st = self.svc.short_term(1)
        self.assertEqual(st["pending_facts"], [])
        texts = {i["text"]: i for i in st["confirmed_facts"]}
        self.assertIn("用户目标数学130分", texts)
        self.assertIn("用户是大三学生", texts)
        self.assertEqual(texts["用户目标数学130分"]["source_message_id"], str(uid))
        self.assertEqual(texts["用户目标数学130分"]["confirmed_by"], str(uid2))
        self.assertEqual([i["text"] for i in st["current_goals"]], ["准备考研数学"])
        self.assertEqual(len(self.svc.store.short_term_history(1)), 2)

    def test_garbage_llm_output_keeps_previous_version(self):
        self.route("记忆整理员", "我觉得这轮没什么好记的喵")
        self.db.turn(1, "随便聊聊")
        self.svc.on_turn_finished(self.db, 1, SETTINGS)
        self.assertEqual(self.svc.store.short_term_history(1), [])
        self.assertEqual(self.svc.short_term(1)["confirmed_facts"], [])


# ============================================================
# 2. 长期记忆：会话隔离 / 删会话 / 排序 / mem0 比对 / 保存点
# ============================================================
class LongTermTests(MemoryTestBase):
    def test_session_isolation_and_delete_collection(self):
        self.add_memory(1, "用户在学习递归，卡在终止条件")
        self.add_memory(2, "用户喜欢画画和水彩")
        q = StubEmbedder().get_query_embedding("递归终止条件")
        hits_a = self.svc.long_term.search(xhangge_session_collection(1), q, k=5)
        hits_b = self.svc.long_term.search(xhangge_session_collection(2), q, k=5)
        self.assertTrue(any("递归" in h["text"] for h in hits_a))
        self.assertFalse(any("递归" in h["text"] for h in hits_b))

        self.db.turn(2, "我们之前聊到递归的终止条件了吗")
        msg = self.svc.build_memory_message(self.db, 2, "我们之前聊到递归的终止条件了吗", SETTINGS) or ""
        self.assertNotIn("递归，卡在终止条件", msg)

        self.svc.graph.add_triples(1, [("用户", "学习", "递归")])
        self.svc.on_session_deleted(1)
        self.assertFalse(self.svc.long_term.has_collection(xhangge_session_collection(1)))
        self.assertTrue(self.svc.long_term.has_collection(xhangge_session_collection(2)))
        self.assertEqual(self.svc.graph.triples(1), [])

    def test_rank_score_similarity_time_importance(self):
        now = self.clock
        self.assertGreater(xhangge_rank_score(0.8, now, 0.5, now),
                           xhangge_rank_score(0.8, now - 28 * DAY, 0.5, now))
        self.assertGreater(xhangge_rank_score(0.8, now, 0.9, now),
                           xhangge_rank_score(0.8, now, 0.1, now))
        # 半衰期 14 天：时间项从 0.2 降到 0.1
        diff = xhangge_rank_score(0.5, now, 0.5, now) - xhangge_rank_score(0.5, now - 14 * DAY, 0.5, now)
        self.assertAlmostEqual(diff, 0.1, places=6)

        coll = xhangge_session_collection(1)
        old_id = self.add_memory(1, "用户复习了二叉树遍历", importance=0.5)
        self.svc.long_term.update(coll, old_id, created=now - 60 * DAY)
        new_id = self.add_memory(1, "用户复习了二叉树遍历", importance=0.5)
        imp_id = self.add_memory(1, "用户复习了二叉树遍历", importance=1.0)
        hits = self.svc.long_term.search(coll, StubEmbedder().get_query_embedding("二叉树遍历"), k=3)
        self.assertEqual([h["id"] for h in hits], [imp_id, new_id, old_id])

    def test_mem0_style_add_update_none(self):
        coll = xhangge_session_collection(1)
        old_id = self.add_memory(1, "用户正在学习Python装饰器", mem_type="semantic")
        self.route("记忆抽取员", json.dumps({
            "memories": [
                {"text": "用户正在学习Python装饰器和闭包", "type": "semantic", "importance": 0.7},
                {"text": "用户周末要参加数学竞赛", "type": "episodic", "importance": 0.6},
            ],
            "triples": [{"subject": "用户", "relation": "学习", "object": "Python"}],
        }, ensure_ascii=False))
        self.route("记忆管理员", json.dumps({"actions": [
            {"fact": 0, "event": "UPDATE", "id": "0", "text": "用户正在学习Python装饰器与闭包"}]},
            ensure_ascii=False))
        for i in range(3):
            self.db.turn(1, f"第{i}轮：Python 装饰器和闭包")
        turns = xhangge_split_turns(self.db.get_messages(1))
        stats = self.svc._save_long_term(1, turns, 3, self.llm, "test")
        self.assertEqual(stats["UPDATE"], 1)
        self.assertEqual(stats["ADD"], 1)
        items = {it["id"]: it for it in self.svc.long_term.items(coll)}
        self.assertEqual(items[old_id]["text"], "用户正在学习Python装饰器与闭包")
        self.assertEqual(len(items), 2)
        self.assertEqual(self.svc.store.get_meta(1)["last_saved_turn"], 3)
        self.assertEqual(self.svc.graph.triples(1)[0]["object"], "Python")

    def test_failed_extraction_does_not_advance_progress(self):
        self.route("记忆抽取员", "不好意思喵，我没法输出 JSON")
        for i in range(2):
            self.db.turn(1, f"问题{i}")
        turns = xhangge_split_turns(self.db.get_messages(1))
        self.assertIsNone(self.svc._save_long_term(1, turns, 2, self.llm, "test"))
        self.assertEqual(self.svc.store.get_meta(1)["last_saved_turn"], 0)

    def test_periodic_save_point_every_n_turns(self):
        self.route("记忆抽取员", lambda p: json.dumps(
            {"memories": [{"text": "用户反复练习动态规划背包问题", "type": "episodic"}]},
            ensure_ascii=False))
        for i in range(6):
            self.db.turn(1, f"动态规划背包问题第{i}问")
            self.svc.on_turn_finished(self.db, 1, SETTINGS)
        self.assertEqual(self.svc.store.get_meta(1)["last_saved_turn"], 6)
        self.assertEqual(self.svc.long_term.count(xhangge_session_collection(1)), 1)

    def test_topic_switch_saves_previous_turns(self):
        self.route("记忆抽取员", json.dumps({"memories": [{"text": "用户问过光合作用"}]},
                                            ensure_ascii=False))
        self.db.turn(1, "光合作用的暗反应在叶绿体基质进行吗")
        self.svc.on_turn_finished(self.db, 1, SETTINGS)
        self.db.turn(1, "帮我写一段 JavaScript fetch 示例 code")
        self.svc.on_turn_finished(self.db, 1, SETTINGS)
        # 话题切换：只保存切换前的第 1 轮
        self.assertEqual(self.svc.store.get_meta(1)["last_saved_turn"], 1)

    def test_light_consolidation_merges_duplicates_and_counts_access(self):
        coll = xhangge_session_collection(1)
        keep = self.add_memory(1, "用户喜欢先看例题再看定义", mem_type="semantic", importance=0.8)
        self.add_memory(1, "用户喜欢先看例题再看定义", mem_type="semantic", importance=0.3)
        self.add_memory(1, "用户喜欢先看例题再看定义", mem_type="episodic", importance=0.3)
        self.svc._access[1][keep] += 2
        stats = self.svc.light_consolidate(1)
        self.assertEqual(stats["merged"], 1)
        items = {it["id"]: it for it in self.svc.long_term.items(coll)}
        self.assertEqual(len(items), 2)  # 不同类型不合并
        self.assertEqual(items[keep]["meta"]["access_count"], 2)
        self.assertEqual(items[keep]["meta"]["last_access"], self.clock)


# ============================================================
# 3. 检索门控
# ============================================================
class GateTests(unittest.TestCase):
    def test_rules(self):
        for q in ("你还记得我上次说的吗", "我的生日是哪天", "继续刚才那道题", "我叫什么名字"):
            self.assertTrue(xhangge_gate_rule(q), q)
        for q in ("你好", "谢谢喵", "1+1等于多少", "算一下 (3+4)*5", "嗯", "ok"):
            self.assertFalse(xhangge_gate_rule(q), q)
        self.assertIsNone(xhangge_gate_rule("解释一下快速排序的原理"))

    def test_llm_fallbacks(self):
        no = RouterLLM(handlers=[("判断", "否")], calls=[])
        yes = RouterLLM(handlers=[("判断", "是的")], calls=[])
        slow = RouterLLM(handlers=[("判断", "否")], calls=[], delay=1.0)
        broken = RouterLLM(handlers=[("判断", lambda p: RuntimeError("boom"))], calls=[])
        self.assertFalse(xhangge_gate_llm(no, "解释快速排序"))
        self.assertTrue(xhangge_gate_llm(yes, "解释快速排序"))
        started = time.time()
        self.assertTrue(xhangge_gate_llm(slow, "解释快速排序", timeout=0.2))
        self.assertLess(time.time() - started, 0.9)
        self.assertTrue(xhangge_gate_llm(broken, "解释快速排序"))

        def boom():
            raise RuntimeError("no model")

        self.assertTrue(xhangge_should_retrieve("解释一下快速排序的原理", llm_factory=boom))
        self.assertFalse(xhangge_should_retrieve("你好", llm_factory=boom))


# ============================================================
# 4. 上下文用量 / 75% 触发去重 / 压缩后的 prepare_history
# ============================================================
class BudgetTests(MemoryTestBase):
    scheduler_cls = QueueScheduler

    def test_usage_parts_and_calibration(self):
        msgs = [{"role": "user", "content": "什么是递归"}, {"role": "assistant", "content": "递归就是函数调用自己"},
                {"role": "user", "content": "举个例子"}]
        u = self.svc.context_usage(self.db, 1, system_prompt="你是雪花喵", messages=msgs,
                                   memory_text="记忆块内容", rag_text="知识库片段", window=1000)
        self.assertTrue(u["estimated"])
        self.assertEqual(set(u["parts"]), {"system", "history", "memory", "rag", "question"})
        for part in u["parts"].values():
            self.assertGreater(part, 0)
        self.assertEqual(u["used"], sum(u["parts"].values()))
        self.assertAlmostEqual(u["ratio"], u["used"] / 1000)
        self.svc.record_actual_usage(1, u["used"] * 2, u["used"])
        u2 = self.svc.context_usage(self.db, 1, system_prompt="你是雪花喵", messages=msgs,
                                    memory_text="记忆块内容", rag_text="知识库片段", window=1000)
        self.assertFalse(u2["estimated"])
        self.assertAlmostEqual(u2["used"], u["used"] * 2, delta=5)
        # 校准系数持久化：新实例也能读到
        self.assertIsNotNone(self.make_service().budget.calibration(1))

    def test_threshold_triggers_once_while_running(self):
        self.assertFalse(self.svc.maybe_trigger_threshold(self.db, 1, {"ratio": 0.5}, SETTINGS))
        self.assertTrue(self.svc.maybe_trigger_threshold(self.db, 1, {"ratio": 0.8}, SETTINGS))
        self.assertEqual(len(self.scheduler.submitted), 2)
        self.assertTrue(all(s["category"] == "memory" and s["session_id"] == 1
                            for s in self.scheduler.submitted))
        self.assertFalse(self.svc.maybe_trigger_threshold(self.db, 1, {"ratio": 0.9}, SETTINGS))
        self.assertTrue(self.svc.maybe_trigger_threshold(self.db, 2, {"ratio": 0.9}, SETTINGS))
        self.scheduler.run_all()
        self.assertTrue(self.svc.maybe_trigger_threshold(self.db, 1, {"ratio": 0.9}, SETTINGS))
        off = {"memory": {"enabled": False}}
        self.assertFalse(self.svc.maybe_trigger_threshold(self.db, 3, {"ratio": 0.99}, off))


class CompressionTests(MemoryTestBase):
    def test_compress_then_prepare_history(self):
        self.route("归档成结构化摘要", lambda p: json.dumps(
            {"topic": "递归入门", "key_points": ["递归要有终止条件"], "decisions": [],
             "open_questions": ["尾递归"]}, ensure_ascii=False))
        for i in range(1, 11):
            self.db.turn(1, f"第{i}个问题", f"第{i}个回答")
        self.assertTrue(self.svc.maybe_trigger_threshold(self.db, 1, {"ratio": 0.76}, SETTINGS))
        archives = self.svc.store.list_archives(1)
        self.assertEqual([(a["start_turn"], a["end_turn"]) for a in archives], [(1, 4)])
        history = self.db.get_messages(1)
        prepared = self.svc.prepare_history(self.db, 1, history)
        self.assertEqual(prepared[0]["role"], "system")
        self.assertIn("递归入门", prepared[0]["content"])
        self.assertIn("第 1~4 轮", prepared[0]["content"])
        self.assertEqual(len(prepared), 1 + 12)  # 摘要 + 第 5~10 轮原文
        self.assertEqual(prepared[1]["content"], "第5个问题")
        self.assertEqual(set(prepared[1]), {"role", "content"})
        self.assertEqual(len(self.db.get_messages(1)), 20)  # 数据库原消息不动

        # 再聊 2 轮：第 5、6 轮还没归档，必须保留原文
        for i in range(11, 13):
            self.db.turn(1, f"第{i}个问题")
        prepared = self.svc.prepare_history(self.db, 1, self.db.get_messages(1))
        self.assertEqual(prepared[1]["content"], "第5个问题")
        self.assertEqual(len(prepared), 1 + 16)

    def test_compress_fallback_when_llm_fails(self):
        self.route("归档成结构化摘要", "坏掉的输出")
        for i in range(1, 9):
            self.db.turn(1, f"问题{i}")
        self.svc.maybe_trigger_threshold(self.db, 1, {"ratio": 0.8}, SETTINGS)
        archives = self.svc.store.list_archives(1)
        self.assertEqual(archives[0]["summary"]["key_points"][0], "问题1")
        self.assertEqual(self.svc.prepare_history(self.db, 1, [])[:1], [])


# ============================================================
# 5. 知识图谱
# ============================================================
class GraphTests(MemoryTestBase):
    def test_conflict_invalidates_and_multi_value_kept(self):
        g = self.svc.graph
        g.add_triples(1, [("用户", "住在", "北京")])
        self.clock += 100
        g.add_triples(1, [{"subject": "用户", "relation": "住在", "object": "上海"},
                          ("用户", "学习", "Python"), ("用户", "学习", "数学")])
        all_rows = g.triples(1, valid_only=False)
        old = next(r for r in all_rows if r["object"] == "北京")
        self.assertEqual(old["valid"], 0)
        self.assertEqual(old["invalidated_at"], self.clock)
        valid = {(r["relation"], r["object"]) for r in g.triples(1)}
        self.assertEqual(valid, {("住在", "上海"), ("学习", "Python"), ("学习", "数学")})
        self.assertEqual(len(all_rows), 4)  # 旧的没被删

    def test_expand_one_to_two_hops(self):
        g = self.svc.graph
        g.add_triples(1, [("用户", "学习", "Python"), ("Python", "包含", "装饰器"),
                          ("装饰器", "依赖", "闭包"), ("闭包", "属于", "函数式编程"),
                          ("用户", "喜欢", "猫")])
        lines = g.expand(1, "装饰器怎么理解")
        self.assertIn("Python —包含→ 装饰器", lines)
        self.assertIn("装饰器 —依赖→ 闭包", lines)
        self.assertIn("闭包 —属于→ 函数式编程", lines)   # 第 2 跳
        self.assertNotIn("用户 —喜欢→ 猫", lines)        # 第 3 跳之外
        self.assertEqual(g.expand(2, "装饰器怎么理解"), [])  # 会话隔离


# ============================================================
# 6. 跨会话实体记忆
# ============================================================
class EntityTests(MemoryTestBase):
    def ents(self):
        return {(e["key"], e["value"]): e for e in self.svc.entities.list_entities()}

    def test_verbatim_and_format_checks_reject_inferred_values(self):
        e = self.svc.entities
        text = "我是90后，在北京上学"
        got = e.observe(text, session_id=1, message_id="1", llm_candidates=[
            {"entity": "用户", "key": "生日", "value": "1990年"},     # 推断值：原话里没有
            {"entity": "用户", "key": "城市", "value": "北京市"},     # 改写过：原话里没有
            {"entity": "用户", "key": "学校", "value": "北京大学"},   # 编造
        ])
        self.assertEqual(got, [])
        self.assertEqual(e.list_entities(), [])
        e.observe("我的生日是2月30日", session_id=1, message_id="2")   # 不存在的日期
        e.observe("我的手机号是12345678901", session_id=1, message_id="3")  # 号段不合法
        e.observe("我的邮箱是 abc@", session_id=1, message_id="4")
        self.assertEqual(e.list_entities(), [])
        # 合法且逐字出现的模型候选可以收（但只是 pending）
        e.observe("下周三是我生日，3月5日", session_id=1, message_id="5",
                  llm_candidates=[{"entity": "用户", "key": "生日", "value": "3月5日"}])
        self.assertEqual(self.ents()[("生日", "3月5日")]["status"], "pending")

    def test_confirm_threshold_and_explicit_declaration(self):
        e = self.svc.entities
        e.observe("我叫小明", session_id=1, message_id="10")
        self.assertEqual(self.ents()[("姓名", "小明")]["status"], "pending")
        e.observe("我叫小明", session_id=1, message_id="10")   # 同一条消息重复处理不计数
        self.assertEqual(self.ents()[("姓名", "小明")]["count"], 1)
        e.observe("嗯我叫小明呀", session_id=2, message_id="20")  # 另一会话的独立证据
        item = self.ents()[("姓名", "小明")]
        self.assertEqual((item["status"], item["count"]), ("confirmed", 2))
        e.observe("我的生日是2001年5月20日", session_id=1, message_id="11")
        self.assertEqual(self.ents()[("生日", "2001年5月20日")]["status"], "confirmed")
        e.observe("记住，我的专业是软件工程", session_id=1, message_id="12")
        self.assertEqual(self.ents()[("专业", "软件工程")]["status"], "confirmed")
        e.observe("我的手机号是13812345678", session_id=1, message_id="13")
        e.observe("我在杭州市", session_id=1, message_id="14")  # 只出现一次 → pending

        rel = {(r["key"], r["value"]) for r in e.relevant_for("我生日是哪天来着")}
        self.assertEqual(rel, {("生日", "2001年5月20日")})
        rel = {r["key"] for r in e.relevant_for("我住哪个城市")}
        self.assertEqual(rel, set())  # 未确认的绝不注入
        self.assertEqual({r["key"] for r in e.relevant_for("你还记得我是谁吗")},
                         {"姓名", "生日", "专业", "手机号"})
        self.assertEqual(e.relevant_for("快速排序怎么写"), [])

    def test_conflict_is_not_overwritten_until_resolved(self):
        e = self.svc.entities
        e.observe("我的生日是2001年5月20日", session_id=1, message_id="1")
        e.observe("我的生日是2002年6月1日", session_id=1, message_id="2")
        ents = self.ents()
        self.assertEqual(ents[("生日", "2001年5月20日")]["status"], "confirmed")
        self.assertEqual(ents[("生日", "2002年6月1日")]["status"], "conflict")
        self.assertEqual([r["value"] for r in e.relevant_for("我的生日")], ["2001年5月20日"])
        conflicts = e.pending_conflicts()
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["current_value"], "2001年5月20日")
        self.assertTrue(e.resolve_conflict(conflicts[0]["id"], accept_new=True))
        self.assertEqual([r["value"] for r in e.relevant_for("我的生日")], ["2002年6月1日"])
        self.assertNotIn(("生日", "2001年5月20日"), self.ents())

        e.observe("我的生日是2003年1月1日", session_id=1, message_id="3")
        cid = e.pending_conflicts()[0]["id"]
        self.assertTrue(e.resolve_conflict(cid, accept_new=False))
        self.assertEqual(e.pending_conflicts(), [])
        self.assertEqual([r["value"] for r in e.relevant_for("我的生日")], ["2002年6月1日"])

    def test_manual_api_set_delete(self):
        e = self.svc.entities
        e.observe("我叫小明", session_id=1, message_id="1")
        self.assertTrue(e.set("用户", "名字", "小红"))
        self.assertEqual({(x["key"], x["value"], x["status"]) for x in e.list_entities()},
                         {("姓名", "小红", "confirmed")})
        self.assertFalse(e.set("用户", "手机号", "123"))
        self.assertEqual(e.delete("用户", "姓名"), 1)
        self.assertEqual(e.list_entities(), [])

    def test_encrypted_on_disk_and_permissions(self):
        e = self.svc.entities
        e.observe("我的手机号是13812345678", session_id=1, message_id="1")
        e.observe("我的名字是王小明", session_id=1, message_id="2")
        e.close()
        blob = b""
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.tmp / 'entity_memory.db'}{suffix}")
            if p.exists():
                blob += p.read_bytes()
        self.assertTrue(blob)
        self.assertNotIn(b"13812345678", blob)
        self.assertNotIn("王小明".encode("utf-8"), blob)
        mode = stat.S_IMODE(os.stat(self.tmp / "entity_memory.db").st_mode)
        self.assertEqual(mode, 0o600)
        self.svc.store.save_short_term(1, {"current_goals": []})
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp / "memory.db").st_mode), 0o600)
        # 换一把错误密钥打开：读不出明文，也不崩
        other = XhanggeEntityStore(self.tmp / "entity_memory.db", key=Fernet.generate_key())
        self.assertTrue(all(x["value"] is None for x in other.list_entities()))
        other.close()

    def test_redaction_placeholders_and_restore(self):
        e = self.svc.entities
        e.set("用户", "姓名", "王小明")
        text, mapping = e.redact("王小明今天问了递归")
        self.assertNotIn("王小明", text)
        self.assertEqual(e.restore(text, mapping), "王小明今天问了递归")


# ============================================================
# 7. 经验教训：去标识 + 跨会话共享
# ============================================================
class LessonTests(MemoryTestBase):
    def test_deidentify_and_cross_session_search(self):
        self.svc.entities.set("用户", "姓名", "王小明")
        self.svc.add_lesson(
            scene="王小明在 /Users/xhangge/proj 里运行 pytest 导入失败",
            error="ModuleNotFoundError；联系方式 a.b@example.com 13812345678 110101199003074514",
            fix="在项目根目录用 python -m pytest 运行", scope="Python 项目", domain="coding")
        coll = self.svc.long_term.items("xh_mem_lessons")
        self.assertEqual(len(coll), 1)
        stored = coll[0]["text"]
        for secret in ("王小明", "xhangge", "a.b@example.com", "13812345678", "110101199003074514"):
            self.assertNotIn(secret, stored)
        self.assertIn("python -m pytest", stored)
        self.assertEqual(coll[0]["meta"]["domain"], "coding")
        # 跨会话共享：不依赖任何会话 id 都能查到；domain 过滤生效
        self.assertTrue(self.svc.search_lessons("pytest 导入失败 ModuleNotFoundError"))
        self.assertEqual(self.svc.search_lessons("pytest 导入失败", domain="writing"), [])
        # 重复的教训不重复入库，只提高重要度
        self.svc.add_lesson(
            scene="王小明在 /Users/xhangge/proj 里运行 pytest 导入失败",
            error="ModuleNotFoundError；联系方式 a.b@example.com 13812345678 110101199003074514",
            fix="在项目根目录用 python -m pytest 运行", scope="Python 项目", domain="coding")
        coll = self.svc.long_term.items("xh_mem_lessons")
        self.assertEqual(len(coll), 1)
        self.assertGreater(coll[0]["meta"]["importance"], 0.6)
        # 任意会话的记忆块都能带上经验教训
        self.db.turn(7, "我之前 pytest 导入失败 ModuleNotFoundError 怎么办")
        msg = self.svc.build_memory_message(self.db, 7, "我之前 pytest 导入失败 ModuleNotFoundError 怎么办",
                                            SETTINGS)
        self.assertIn("经验教训", msg)

    def test_deidentify_function(self):
        out = xhangge_deidentify("张三 zs@qq.com +86 13900001111 C:\\Users\\zs\\a", ["张三"])
        self.assertNotIn("张三", out)
        self.assertNotIn("zs@qq.com", out)
        self.assertNotIn("13900001111", out)
        self.assertNotIn("\\zs\\", out)


# ============================================================
# 8. 深度整理：到期判断 + 情景 → 语义
# ============================================================
class ConsolidationTests(MemoryTestBase):
    def test_due_and_episodic_to_semantic(self):
        self.route("同一主题的若干条", json.dumps(
            {"semantic": "用户写递归时经常漏掉终止条件", "procedural": "先写终止条件→再写递推→最后验证小样例",
             "importance": 0.8}, ensure_ascii=False))
        coll = xhangge_session_collection(1)
        ids = [self.add_memory(1, f"用户写递归题时漏掉了终止条件，第{i}次", importance=0.6) for i in range(3)]
        other = self.add_memory(1, "用户问了英语四级作文模板", importance=0.6)
        consolidator = self.svc._consolidator()
        self.assertTrue(consolidator.is_due(SETTINGS))   # 从没整理过 → 到期（补跑）
        self.assertTrue(self.svc.run_scheduled_consolidation(self.db, SETTINGS))

        items = {it["id"]: it for it in self.svc.long_term.items(coll)}
        for i in ids:
            self.assertTrue(items[i]["meta"]["archived"])        # 降权归档，不删除
            self.assertAlmostEqual(items[i]["meta"]["importance"], 0.3)
        self.assertFalse(items[other]["meta"]["archived"])
        types = sorted(it["meta"]["type"] for it in items.values() if not it["meta"]["archived"])
        self.assertEqual(types, ["episodic", "procedural", "semantic"])
        semantic = next(it for it in items.values() if it["meta"]["type"] == "semantic")
        self.assertEqual(semantic["text"], "用户写递归时经常漏掉终止条件")
        # 检索默认不返回已归档的情景记忆
        hits = self.svc.long_term.search(coll, StubEmbedder().get_query_embedding("递归终止条件"), k=10)
        self.assertFalse(any(h["id"] in ids for h in hits))

        # 刚整理过 → 不到期；daily 过一天到期；weekly 过两天仍不到期
        self.assertFalse(self.svc.run_scheduled_consolidation(self.db, SETTINGS))
        self.clock += 2 * DAY
        weekly = {"memory": {"enabled": True, "deep_consolidation": "weekly"}}
        self.assertFalse(consolidator.is_due(weekly))
        self.assertTrue(consolidator.is_due(SETTINGS))
        self.clock += 6 * DAY
        self.assertTrue(consolidator.is_due(weekly))

    def test_llm_failure_keeps_episodic_untouched(self):
        self.route("同一主题的若干条", "模型挂了")
        ids = [self.add_memory(1, f"用户写递归题时漏掉了终止条件，第{i}次") for i in range(3)]
        self.assertTrue(self.svc.run_scheduled_consolidation(self.db, SETTINGS, force=True))
        items = self.svc.long_term.items(xhangge_session_collection(1))
        # 模型失败：不产出语义记忆、不归档（整理后的轻量去重可能合并近似重复条目）
        self.assertTrue(items)
        self.assertTrue(all(it["id"] in ids for it in items))
        self.assertTrue(all(not it["meta"]["archived"] for it in items))
        self.assertTrue(all(it["meta"]["type"] == "episodic" for it in items))


# ============================================================
# 9. 开关与注入
# ============================================================
class SwitchAndInjectionTests(MemoryTestBase):
    def test_master_switch_off_neither_writes_nor_reads(self):
        off = {"memory": {"enabled": False}}
        self.route("记忆整理员", json.dumps({"confirmed_facts": ["用户是大三学生"]}, ensure_ascii=False))
        self.db.turn(1, "我的名字是王小明")
        self.svc.on_turn_finished(self.db, 1, off)
        self.svc.flush_session(self.db, 1, off)
        self.assertFalse(self.svc.run_scheduled_consolidation(self.db, off, force=True))
        self.assertEqual(self.scheduler.submitted, [])
        self.assertEqual(self.svc.store.short_term_history(1), [])
        self.assertEqual(self.svc.entities.list_entities(), [])
        self.assertIsNone(self.svc.build_memory_message(self.db, 1, "我叫什么名字", off))
        self.assertFalse(self.svc.enabled(off))
        self.assertTrue(self.svc.enabled({}))  # 缺省按默认值开启

    def test_session_switch_only_affects_reading(self):
        self.db.memory_enabled = False
        self.route("记忆整理员", json.dumps({"confirmed_facts": ["用户是大三学生"]}, ensure_ascii=False))
        self.db.turn(1, "我的名字是王小明，我是大三学生")
        self.svc.on_turn_finished(self.db, 1, SETTINGS)
        self.assertEqual(self.scheduler.submitted[0]["category"], "memory")
        self.assertEqual(len(self.svc.store.short_term_history(1)), 1)     # 照常写
        self.assertEqual(self.svc.entities.list_entities()[0]["value"], "王小明")
        self.assertIsNone(self.svc.build_memory_message(self.db, 1, "我叫什么名字", SETTINGS))
        self.db.memory_enabled = True
        msg = self.svc.build_memory_message(self.db, 1, "我叫什么名字", SETTINGS)
        self.assertIn("王小明", msg)
        self.assertIn("用户是大三学生", msg)

    def test_gate_skips_greeting_and_injects_long_term_and_graph(self):
        self.add_memory(1, "用户上次学到二叉树的层序遍历", importance=0.7)
        self.svc.graph.add_triples(1, [("用户", "学习", "二叉树"), ("二叉树", "包含", "层序遍历")])
        self.assertIsNone(self.svc.build_memory_message(self.db, 1, "你好", SETTINGS))
        msg = self.svc.build_memory_message(self.db, 1, "继续上次的二叉树层序遍历", SETTINGS)
        self.assertIn("用户上次学到二叉树的层序遍历", msg)
        self.assertIn("二叉树 —包含→ 层序遍历", msg)
        self.assertIn("[情景]", msg)
        # 检索访问次数在轻量整理时写回
        self.svc.light_consolidate(1)
        item = self.svc.long_term.items(xhangge_session_collection(1))[0]
        self.assertEqual(item["meta"]["access_count"], 1)

    def test_online_redaction_with_mapping(self):
        self.db.online = True
        self.svc.entities.set("用户", "生日", "2001年5月20日")
        msg = self.svc.build_memory_message(self.db, 1, "我的生日是哪天", SETTINGS)
        self.assertNotIn("2001年5月20日", msg)
        mapping = self.svc.last_redaction(1)
        self.assertIn("2001年5月20日", mapping.values())
        self.assertIn("2001年5月20日", self.svc.entities.restore(msg, mapping))
        no_redact = {"memory": {"enabled": True, "redact_online": False}}
        self.assertIn("2001年5月20日", self.svc.build_memory_message(self.db, 1, "我的生日是哪天", no_redact))
        self.db.online = False
        self.assertIn("2001年5月20日", self.svc.build_memory_message(self.db, 1, "我的生日是哪天", SETTINGS))

    def test_flush_and_delete_session(self):
        self.route("记忆抽取员", json.dumps({"memories": [{"text": "用户在复习线性代数特征值"}]},
                                            ensure_ascii=False))
        self.db.turn(3, "线性代数特征值怎么求")
        self.svc.flush_session(self.db, 3, SETTINGS)
        coll = xhangge_session_collection(3)
        self.assertEqual(self.svc.long_term.count(coll), 1)
        self.assertEqual(self.svc.store.get_meta(3)["last_saved_turn"], 1)
        self.svc.on_session_deleted(3)
        self.assertFalse(self.svc.long_term.has_collection(coll))
        self.assertEqual(self.svc.store.get_meta(3)["last_saved_turn"], 0)
        self.svc.on_session_deleted(999)  # 不存在的会话也不报错

    def test_cosine_helper(self):
        self.assertAlmostEqual(xhangge_cosine([1, 0], [1, 0]), 1.0)
        self.assertEqual(xhangge_cosine([], [1]), 0.0)


if __name__ == "__main__":
    unittest.main()
