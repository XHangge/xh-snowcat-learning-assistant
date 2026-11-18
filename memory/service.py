# Author: xhangge
"""记忆服务门面：界面与 Agent 运行时只和 XhanggeMemoryService 打交道。

线程约定：
- build_memory_message / prepare_history / context_usage 在界面线程调用，只做 sqlite 读和一次嵌入查询；
- 其余写操作（短期更新、实体抽取、长期保存、图谱、压缩、整理）都通过调度器提交到后台，
  category="memory"，同一会话的后台任务用会话锁串行，避免互相踩版本。
开关：
- settings['memory']['enabled'] 为 False：完全不写不读；
- 会话记忆开关（session_state.memory_enabled）只影响"读与注入"，关闭时后台照常写。
所有后台失败一律降级（记日志），绝不让应用崩溃。
"""

import re
import threading
import time
from collections import defaultdict

from memory.budget import XhanggeTokenBudget
from memory.common import (
    XHANGGE_MEM_ARCHIVE_SEGMENT_TURNS, XHANGGE_MEM_LESSON_COLLECTION, XHANGGE_MEM_MIN_SIM,
    XHANGGE_MEM_TOPIC_SIM_THRESHOLD, XHANGGE_MEM_TYPE_LABELS, xhangge_cosine, xhangge_invoke_json,
    xhangge_log, xhangge_message_key, xhangge_split_turns, xhangge_turn_user, xhangge_turns_text,
)
from memory.consolidation import XhanggeConsolidator
from memory.extractor import (
    XhanggeMemoryReconciler, xhangge_entity_llm_candidates, xhangge_extract_memories,
)
from memory.gate import xhangge_should_retrieve
from memory.graph import XhanggeKnowledgeGraph
from memory.long_term import XhanggeLongTermStore, xhangge_session_collection
from memory.short_term import XhanggeShortTermMemory, xhangge_empty_short_term
from memory.store import XhanggeMemoryStore

_XHANGGE_LESSON_DUP = 0.95       # 经验教训：与已有条目相似度高于它视为同一条
_XHANGGE_LESSON_MIN_SIM = 0.45   # 注入记忆块时经验教训的最低相似度

_XHANGGE_ARCHIVE_PROMPT = """把下面这段较早的对话归档成结构化摘要，供之后继续对话时回顾。
只输出 JSON：{{"topic": "一句话主题", "key_points": ["要点"], "decisions": ["已达成的结论/约定"],
"open_questions": ["还没解决的问题"]}}

【对话（第 {start}~{end} 轮）】
{conversation}
"""


def xhangge_deidentify(text, entity_values=()):
    """经验教训入库前去标识：实体值、邮箱、手机号、身份证号、本机用户目录名等一律替换。"""
    text = str(text or "")
    for value in sorted({v for v in entity_values if v and len(str(v)) >= 2}, key=len, reverse=True):
        text = text.replace(str(value), "〔已去标识〕")
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "〔邮箱〕", text)
    text = re.sub(r"(?<![\dA-Za-z])\d{17}[\dXx](?![\dA-Za-z])", "〔身份证号〕", text)
    text = re.sub(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)", "〔手机号〕", text)
    text = re.sub(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)", "〔电话〕", text)
    text = re.sub(r"(/Users/|/home/)[^/\s]+", r"\1〔用户〕", text)
    text = re.sub(r"([A-Za-z]:\\Users\\)[^\\\s]+", r"\1〔用户〕", text)
    return text


class _XhanggeNullEntities:
    """实体库打不开（密钥/文件异常）时的空实现：所有调用安全返回空，界面不崩。"""

    def list_entities(self):
        return []

    def set(self, entity, key, value, *, source="manual"):
        return False

    def delete(self, entity, key=None):
        return 0

    def pending_conflicts(self):
        return []

    def resolve_conflict(self, attr_id, accept_new):
        return False

    def relevant_for(self, query):
        return []

    def observe(self, *args, **kwargs):
        return []

    def all_values(self):
        return []

    def redact(self, text, values=None):
        return str(text or ""), {}

    @staticmethod
    def restore(text, mapping):
        return str(text or "")


class XhanggeMemoryService:
    """记忆系统对外门面（用 xhangge_get_memory_service() 取进程单例）。"""

    def __init__(self, memory_db_path=None, chroma_dir=None, entity_db_path=None, entity_key=None,
                 embedder=None, llm_factory=None, scheduler=None, now=None):
        from config import xhangge_settings as cfg

        self._cfg = cfg
        self._now = now or time.time
        self._memory_db_path = memory_db_path or cfg.XHANGGE_MEMORY_DB
        self._chroma_dir = chroma_dir or cfg.XHANGGE_MEMORY_CHROMA_DIR
        self._entity_db_path = entity_db_path or cfg.XHANGGE_ENTITY_DB
        self._entity_key = entity_key
        self._embedder = embedder
        self._llm_factory = llm_factory
        self._scheduler = scheduler
        self._lock = threading.RLock()
        self._session_locks = defaultdict(threading.RLock)
        self._running = defaultdict(int)          # (类别, 会话) -> 正在跑/排队的任务数
        self._access = defaultdict(lambda: defaultdict(int))  # 会话 -> {记忆id: 被检索次数}
        self._redactions = {}                     # 会话 -> 最近一次脱敏映射
        self._store = None
        self._entities = None
        self._budget = None
        self._long_term = XhanggeLongTermStore(self._chroma_dir, self._now)

    # ---------------- 懒加载的组件 ----------------
    @property
    def store(self):
        with self._lock:
            if self._store is None:
                self._store = XhanggeMemoryStore(self._memory_db_path, self._now)
            return self._store

    @property
    def long_term(self):
        return self._long_term

    @property
    def graph(self):
        return XhanggeKnowledgeGraph(self.store, self._now)

    @property
    def budget(self):
        with self._lock:
            if self._budget is None:
                try:
                    self._budget = XhanggeTokenBudget(self.store)
                except Exception:
                    self._budget = XhanggeTokenBudget(None)
            return self._budget

    @property
    def entities(self):
        """实体存储对象（管理 API 见 memory/entity.py）；打不开时返回安全的空实现。"""
        with self._lock:
            if self._entities is None:
                try:
                    from memory.entity import XhanggeEntityStore

                    self._entities = XhanggeEntityStore(
                        self._entity_db_path, key=self._entity_key,
                        keychain_service=self._cfg.XHANGGE_KEYCHAIN_SERVICE,
                        confirm_count=self._cfg.XHANGGE_ENTITY_CONFIRM_COUNT, now=self._now)
                except Exception as error:
                    xhangge_log.warning("实体记忆库打不开喵，先用空实现：%s", error)
                    return _XhanggeNullEntities()
            return self._entities

    def _short(self):
        return XhanggeShortTermMemory(self.store)

    def _consolidator(self):
        return XhanggeConsolidator(self._long_term, self.store, self._now)

    def _reconciler(self):
        return XhanggeMemoryReconciler(self._long_term, self._embed_text)

    # ---------------- 依赖：模型 / 嵌入 / 调度器 ----------------
    def _llm(self, db):
        try:
            if self._llm_factory is not None:
                return self._llm_factory(db)
            from services.xhangge_llm_router import xhangge_get_llm

            return xhangge_get_llm(db, streaming=False, fresh=True, temperature=0)
        except Exception as error:
            xhangge_log.warning("记忆模型创建失败喵：%s", error)
            return None

    def _get_embedder(self):
        with self._lock:
            if self._embedder is None:
                from services.xhangge_kb_service import _xhangge_make_embedding

                self._embedder = _xhangge_make_embedding()
            return self._embedder

    def _embed_text(self, text):
        try:
            vec = self._get_embedder().get_text_embedding(str(text))
            return [float(x) for x in vec] if vec is not None and len(vec) else None
        except Exception as error:
            xhangge_log.warning("记忆向量化失败喵：%s", error)
            return None

    def _embed_query(self, text):
        try:
            vec = self._get_embedder().get_query_embedding(str(text))
            return [float(x) for x in vec] if vec is not None and len(vec) else None
        except Exception as error:
            xhangge_log.warning("记忆查询向量化失败喵：%s", error)
            return None

    def _get_scheduler(self):
        if self._scheduler is None:
            from services.xhangge_background import xhangge_get_scheduler

            self._scheduler = xhangge_get_scheduler()
        return self._scheduler

    def _submit(self, name, fn, db, session_id, *args, kind=None):
        """提交后台任务；kind 不为空时同一会话同类任务未结束前不重复提交。返回是否已提交。"""
        flag = (kind, session_id) if kind else None
        with self._lock:
            if flag is not None:
                if self._running[flag] > 0:
                    return False
                self._running[flag] += 1

        def runner(ctx, *task_args):
            try:
                return fn(ctx, db, session_id, *task_args)
            except Exception as error:
                xhangge_log.warning("记忆后台任务「%s」失败喵：%s", name, error)
                return None
            finally:
                if flag is not None:
                    with self._lock:
                        self._running[flag] = max(0, self._running[flag] - 1)

        try:
            task_id = self._get_scheduler().submit(name, runner, *args, category="memory",
                                                   session_id=session_id, wait_idle=True)
        except Exception as error:
            xhangge_log.warning("记忆任务提交失败喵：%s", error)
            task_id = None
        if task_id is None and flag is not None:
            with self._lock:
                self._running[flag] = 0
        return task_id is not None

    def is_running(self, kind, session_id):
        with self._lock:
            return self._running[(kind, session_id)] > 0

    # ---------------- 开关 ----------------
    def _memory_settings(self, settings):
        merged = dict(self._cfg.XHANGGE_MEMORY_DEFAULTS)
        if isinstance(settings, dict) and isinstance(settings.get("memory"), dict):
            merged.update(settings["memory"])
        return merged

    def enabled(self, settings):
        """总开关：False 时完全不写不读。"""
        try:
            return bool(self._memory_settings(settings).get("enabled", True))
        except Exception:
            return False

    @staticmethod
    def _session_reading_on(db, session_id):
        try:
            return bool(db.xhangge_get_session_state(session_id).memory_enabled)
        except Exception:
            return False

    @staticmethod
    def _is_online(db):
        try:
            return db.xhangge_get_active_model_config() is not None
        except Exception:
            return False

    # ---------------- 每轮回答后 ----------------
    def on_turn_finished(self, db, session_id, settings):
        """非阻塞：提交"本轮记忆更新"后台任务（短期 → 实体 → 到点长期保存+图谱 → 轻量整理）。"""
        if not self.enabled(settings):
            return
        self._submit("记忆更新喵", self._task_turn, db, session_id)

    def _task_turn(self, ctx, db, session_id):
        with self._session_locks[session_id]:
            turns = xhangge_split_turns(db.get_messages(session_id))
            if not turns:
                return
            llm = self._llm(db)
            user_pos, user_msg = xhangge_turn_user(turns[-1])
            # 1) 短期记忆
            ctx.progress("更新短期记忆喵")
            try:
                self._short().update(session_id, [m for t in turns for _, m in t["items"]], llm)
            except Exception as error:
                xhangge_log.warning("短期记忆更新失败喵：%s", error)
            if ctx.cancelled:
                return
            # 2) 实体（只看用户本人的话）
            ctx.progress("整理实体信息喵")
            if user_msg is not None:
                try:
                    text = str(user_msg.get("content") or "")
                    self.entities.observe(
                        text, session_id=session_id,
                        message_id=xhangge_message_key(user_msg, user_pos),
                        llm_candidates=xhangge_entity_llm_candidates(llm, text))
                except Exception as error:
                    xhangge_log.warning("实体抽取失败喵：%s", error)
            if ctx.cancelled:
                return
            # 3) 保存点：每 N 轮 / 话题切换
            current = len(turns)
            meta = self.store.get_meta(session_id)
            vec = self._embed_text(user_msg.get("content", "")) if user_msg is not None else None
            prev_vec = meta.get("last_turn_vec")
            switched = bool(vec and prev_vec and current > 1
                            and xhangge_cosine(vec, prev_vec) < XHANGGE_MEM_TOPIC_SIM_THRESHOLD)
            fields = {"last_turn_count": current}
            if vec:
                fields["last_turn_vec"] = vec
            self.store.set_meta(session_id, **fields)
            every = self._cfg.XHANGGE_MEMORY_SAVE_EVERY_TURNS
            if switched and current - 1 > meta["last_saved_turn"]:
                ctx.progress("话题切换，保存长期记忆喵")
                self._save_long_term(session_id, turns, current - 1, llm, "topic_switch")
            elif current - meta["last_saved_turn"] >= every:
                ctx.progress("定期保存长期记忆喵")
                self._save_long_term(session_id, turns, current, llm, "periodic")
            # 4) 轻量整理
            self.light_consolidate(session_id)

    # ---------------- 长期记忆保存（抽取 → 比对 → 落库 + 图谱） ----------------
    def _save_long_term(self, session_id, turns, upto, llm, reason):
        """把 (上次保存位置, upto] 这些轮存进长期记忆；成功才推进保存进度。返回 mem0 统计。"""
        with self._session_locks[session_id]:
            meta = self.store.get_meta(session_id)
            start = meta["last_saved_turn"]
            segment = [t for t in turns if start < t["index"] <= upto]
            if not segment:
                return None
            source = f"s{session_id}:t{segment[0]['index']}-{segment[-1]['index']}:{reason}"
            extracted = xhangge_extract_memories(llm, xhangge_turns_text(segment))
            if extracted is None:
                return None  # 模型不可用：不推进进度，下次再存
            stats = {"ADD": 0, "UPDATE": 0, "DELETE": 0, "NONE": 0}
            if extracted["memories"]:
                stats = self._reconciler().reconcile(
                    xhangge_session_collection(session_id), extracted["memories"], llm, source=source)
                if sum(stats.values()) == 0:
                    return None  # 全部嵌入失败（Ollama 没开）：同样不推进
            try:
                self.graph.add_triples(session_id, extracted["triples"], source=source)
            except Exception as error:
                xhangge_log.warning("图谱写入失败喵：%s", error)
            self.store.set_meta(session_id, last_saved_turn=upto)
            return stats

    # ---------------- 上下文用量 ----------------
    def context_usage(self, db, session_id, *, system_prompt, messages, memory_text="", rag_text="",
                      window):
        """估算各部分 token：{'used','window','ratio','estimated','parts':{...}}。"""
        try:
            usage = self.budget.usage(session_id, system_prompt=system_prompt, messages=messages,
                                      memory_text=memory_text, rag_text=rag_text, window=window)
            usage.pop("raw", None)
            return usage
        except Exception as error:
            xhangge_log.warning("上下文估算失败喵：%s", error)
            return {"used": 0, "window": window, "ratio": 0.0, "estimated": True,
                    "parts": {"system": 0, "history": 0, "memory": 0, "rag": 0, "question": 0}}

    def record_actual_usage(self, session_id, prompt_tokens, estimated_tokens):
        """模型返回真实 prompt token 后调用，用于校准后续估算。"""
        try:
            self.budget.record_actual(session_id, prompt_tokens, estimated_tokens)
        except Exception:
            pass

    def maybe_trigger_threshold(self, db, session_id, usage, settings):
        """用量达到 75% 时提交"上下文压缩"与"长期记忆化"两个后台任务；同一会话在跑时不重复提交。"""
        if not self.enabled(settings):
            return False
        try:
            ratio = float((usage or {}).get("ratio", 0))
        except (TypeError, ValueError):
            return False
        if ratio < self._cfg.XHANGGE_CONTEXT_TRIGGER_RATIO:
            return False
        if self.is_running("compress", session_id) or self.is_running("threshold_ltm", session_id):
            return False
        a = self._submit("上下文压缩喵", self._task_compress, db, session_id, kind="compress")
        b = self._submit("长期记忆化喵", self._task_threshold_ltm, db, session_id,
                         kind="threshold_ltm")
        return a or b

    def _task_threshold_ltm(self, ctx, db, session_id):
        with self._session_locks[session_id]:
            turns = xhangge_split_turns(db.get_messages(session_id))
            if turns:
                self._save_long_term(session_id, turns, len(turns), self._llm(db), "threshold")
            self.light_consolidate(session_id)

    def _task_compress(self, ctx, db, session_id):
        """把"最近 N 轮之前、尚未归档"的轮次按段归档成结构化摘要（数据库原消息不动）。"""
        with self._session_locks[session_id]:
            turns = xhangge_split_turns(db.get_messages(session_id))
            end = len(turns) - self._cfg.XHANGGE_MEMORY_RECENT_TURNS
            start = self.store.archived_until(session_id) + 1
            if end < start:
                return 0
            llm = self._llm(db)
            made = 0
            for seg_start in range(start, end + 1, XHANGGE_MEM_ARCHIVE_SEGMENT_TURNS):
                if ctx.cancelled:
                    break
                seg_end = min(seg_start + XHANGGE_MEM_ARCHIVE_SEGMENT_TURNS - 1, end)
                segment = turns[seg_start - 1:seg_end]
                ctx.progress(f"归档第 {seg_start}~{seg_end} 轮喵")
                summary = self._summarize_segment(llm, segment, seg_start, seg_end)
                self.store.add_archive(session_id, seg_start, seg_end, summary)
                made += 1
            return made

    @staticmethod
    def _summarize_segment(llm, segment, start, end):
        data = xhangge_invoke_json(llm, _XHANGGE_ARCHIVE_PROMPT.format(
            start=start, end=end, conversation=xhangge_turns_text(segment)), default=None)
        if isinstance(data, dict) and (data.get("topic") or data.get("key_points")):
            def as_texts(value):
                value = value if isinstance(value, list) else ([value] if value else [])
                return [str(v).strip()[:200] for v in value if str(v).strip()][:8]

            return {"topic": str(data.get("topic") or "")[:100],
                    "key_points": as_texts(data.get("key_points")),
                    "decisions": as_texts(data.get("decisions")),
                    "open_questions": as_texts(data.get("open_questions"))}
        # 模型失败的兜底：用每轮的用户提问做要点，保证上下文压力下仍能前进
        questions = [str(xhangge_turn_user(t)[1].get("content", "")).strip()[:60] for t in segment
                     if xhangge_turn_user(t)[1] is not None]
        return {"topic": questions[0] if questions else "", "key_points": questions,
                "decisions": [], "open_questions": [], "fallback": True}

    # ---------------- 历史拼装（记忆开启时用） ----------------
    def prepare_history(self, db, session_id, history):
        """[归档摘要说明] + 未归档的轮次原文 + 最近 N 轮原文。

        history：本会话从第一条开始的历史消息（不含本轮问题），与数据库顺序一致。
        只省略"已被归档、且早于最近 N 轮"的轮次；出错时原样返回。
        """
        plain = [{"role": m.get("role"), "content": m.get("content", "")}
                 for m in (history or []) if isinstance(m, dict) and m.get("role")]
        try:
            turns = xhangge_split_turns(history)
            archives = self.store.list_archives(session_id)
            if not turns or not archives:
                return plain
            recent_start = len(turns) - self._cfg.XHANGGE_MEMORY_RECENT_TURNS + 1
            covered = set()
            used = []
            for arc in archives:
                hit = [i for i in range(arc["start_turn"], arc["end_turn"] + 1) if i < recent_start]
                if hit:
                    covered.update(hit)
                    used.append(arc)
            if not covered:
                return plain
            result = [m for m in plain if m["role"] == "system"]
            result.append({"role": "system", "content": self._archive_text(used)})
            for turn in turns:
                if turn["index"] in covered:
                    continue
                result.extend({"role": m.get("role"), "content": m.get("content", "")}
                              for _, m in turn["items"])
            return result
        except Exception as error:
            xhangge_log.warning("拼装归档历史失败喵：%s", error)
            return plain

    @staticmethod
    def _archive_text(archives):
        lines = ["【较早对话的归档摘要喵】下面是本会话更早轮次的结构化摘要，原文已省略："]
        for arc in archives:
            s = arc.get("summary") or {}
            lines.append(f"- 第 {arc['start_turn']}~{arc['end_turn']} 轮 · 主题：{s.get('topic', '')}")
            for label, key in (("要点", "key_points"), ("结论", "decisions"), ("待解决", "open_questions")):
                values = s.get(key) or []
                if values:
                    lines.append(f"  {label}：" + "；".join(str(v) for v in values))
        return "\n".join(lines)

    # ---------------- 检索与注入 ----------------
    def build_memory_message(self, db, session_id, query, settings):
        """门控 + 检索，返回"紧邻本轮问题的一条消息"的文本；无需注入时返回 None。"""
        try:
            if not self.enabled(settings) or not self._session_reading_on(db, session_id):
                return None
            if not xhangge_should_retrieve(query, llm_factory=lambda: self._llm(db)):
                return None
            sections = self._collect_sections(session_id, query)
            if not sections:
                return None
            text = ("【雪花喵的记忆喵】以下是与本轮问题可能相关的记忆，仅供参考；"
                    "与用户当前说法冲突时以用户为准：\n" + "\n".join(sections))
            if self._is_online(db) and self._memory_settings(settings).get("redact_online", True):
                text, mapping = self.entities.redact(text)
                self._redactions[session_id] = mapping
            else:
                self._redactions.pop(session_id, None)
            return text
        except Exception as error:
            xhangge_log.warning("构建记忆块失败喵：%s", error)
            return None

    def last_redaction(self, session_id):
        """最近一次注入时的 {占位符: 原值}，界面可用 entities.restore() 还原模型回答。"""
        return dict(self._redactions.get(session_id) or {})

    def _collect_sections(self, session_id, query):
        sections = []
        st = self.short_term(session_id)
        if st["current_goals"]:
            sections.append("## 当前目标\n" + "\n".join(f"- {i['text']}" for i in st["current_goals"]))
        if st["confirmed_facts"]:
            sections.append("## 已确认的事实\n" + "\n".join(f"- {i['text']}" for i in st["confirmed_facts"]))
        try:
            ents = self.entities.relevant_for(query)
        except Exception:
            ents = []
        if ents:
            sections.append("## 用户档案（已确认）\n" + "\n".join(
                f"- {e['entity']}的{e['key']}：{e['value']}" for e in ents))
        qvec = self._embed_query(query)
        if qvec:
            hits = self._long_term.search(xhangge_session_collection(session_id), qvec,
                                          k=self._cfg.XHANGGE_MEMORY_TOP_K,
                                          min_similarity=XHANGGE_MEM_MIN_SIM)
            if hits:
                with self._lock:
                    for h in hits:
                        self._access[session_id][h["id"]] += 1
                sections.append("## 长期记忆\n" + "\n".join(
                    f"- [{XHANGGE_MEM_TYPE_LABELS.get(h['meta'].get('type'), '情景')}] {h['text']}"
                    for h in hits))
            lessons = self._long_term.search(XHANGGE_MEM_LESSON_COLLECTION, qvec, k=2,
                                             min_similarity=_XHANGGE_LESSON_MIN_SIM)
            if lessons:
                sections.append("## 经验教训\n" + "\n".join(f"- {h['text']}" for h in lessons))
        relations = self.graph.expand(session_id, query)
        if relations:
            sections.append("## 相关关系\n" + "\n".join(f"- {r}" for r in relations))
        return sections

    # ---------------- 会话生命周期 ----------------
    def flush_session(self, db, session_id, settings):
        """切换/关闭会话前调用：把还没存的轮次提交为长期记忆（后台）。"""
        if not self.enabled(settings) or session_id is None:
            return
        self._submit("保存会话记忆喵", self._task_flush, db, session_id, kind="flush")

    def _task_flush(self, ctx, db, session_id):
        with self._session_locks[session_id]:
            turns = xhangge_split_turns(db.get_messages(session_id))
            if turns:
                self._save_long_term(session_id, turns, len(turns), self._llm(db), "flush")
            self.light_consolidate(session_id)

    def on_session_deleted(self, session_id):
        """删会话：删它的向量集合与 memory.db 里的全部数据（实体记忆跨会话，保留）。"""
        try:
            self._long_term.delete_collection(xhangge_session_collection(session_id))
        except Exception as error:
            xhangge_log.warning("删除会话记忆集合失败喵：%s", error)
        try:
            self.store.delete_session(session_id)
        except Exception as error:
            xhangge_log.warning("删除会话记忆数据失败喵：%s", error)
        with self._lock:
            self._access.pop(session_id, None)
            self._redactions.pop(session_id, None)
        try:
            self.budget.forget(session_id)
        except Exception:
            pass

    # ---------------- 经验教训（跨会话共享，已去标识） ----------------
    def add_lesson(self, scene, error, fix, scope="", domain="general"):
        try:
            try:
                values = self.entities.all_values()
            except Exception:
                values = []
            parts = [f"场景：{scene}", f"错误：{error}", f"修复：{fix}"]
            if scope:
                parts.append(f"适用范围：{scope}")
            text = xhangge_deidentify("\n".join(parts), values)
            vec = self._embed_text(text)
            if not vec:
                return
            same = self._long_term.search(XHANGGE_MEM_LESSON_COLLECTION, vec, k=1,
                                          min_similarity=_XHANGGE_LESSON_DUP)
            if same:
                old = same[0]
                self._long_term.update(XHANGGE_MEM_LESSON_COLLECTION, old["id"],
                                       importance=min(1.0, float(old["meta"].get("importance", 0.6)) + 0.1))
                return
            self._long_term.add(XHANGGE_MEM_LESSON_COLLECTION, text, vec, mem_type="procedural",
                                importance=0.6, source="lesson",
                                extra={"domain": str(domain or "general"), "kind": "lesson"})
        except Exception as err:
            xhangge_log.warning("经验教训入库失败喵：%s", err)

    def search_lessons(self, query, k=3, domain=None):
        try:
            vec = self._embed_query(query)
            if not vec:
                return []
            where = {"domain": str(domain)} if domain else None
            hits = self._long_term.search(XHANGGE_MEM_LESSON_COLLECTION, vec, k=k, where=where,
                                          min_similarity=XHANGGE_MEM_MIN_SIM)
            return [h["text"] for h in hits]
        except Exception:
            return []

    # ---------------- 整理 ----------------
    def run_scheduled_consolidation(self, db, settings, force=False):
        """到期（或 force）就提交深度整理后台任务，返回是否已提交；启动时调用即可补跑错过的。"""
        try:
            if not self.enabled(settings):
                return False
            if not force and not self._consolidator().is_due(settings):
                return False
            return self._submit("深度整理记忆喵", self._task_deep, db, None, kind="deep")
        except Exception as error:
            xhangge_log.warning("深度整理提交失败喵：%s", error)
            return False

    def _task_deep(self, ctx, db, _session_id):
        llm = self._llm(db)
        if llm is None:
            return None  # 模型不可用：不记完成时间，下次启动再补
        consolidator = self._consolidator()
        total = {"groups": 0, "semantic": 0, "procedural": 0, "archived": 0}
        for name in self._long_term.list_session_collections():
            if ctx.cancelled:
                return total
            ctx.progress(f"深度整理 {name} 喵")
            try:
                stats = consolidator.deep(name, llm, self._embed_text, ctx)
                for key in total:
                    total[key] += stats.get(key, 0)
                consolidator.light(name)
            except Exception as error:
                xhangge_log.warning("深度整理 %s 失败喵：%s", name, error)
        consolidator.mark_done()
        return total

    def light_consolidate(self, session_id):
        """轻量整理：合并高度相似的重复记忆、把检索访问次数写回元数据。"""
        try:
            with self._lock:
                access = dict(self._access.pop(session_id, {}) or {})
            return self._consolidator().light(xhangge_session_collection(session_id), access)
        except Exception as error:
            xhangge_log.warning("轻量整理失败喵：%s", error)
            return None

    # ---------------- 给界面展示 ----------------
    def short_term(self, session_id):
        try:
            return self._short().get(session_id)
        except Exception:
            return xhangge_empty_short_term()


_xhangge_memory_service = None
_xhangge_memory_service_lock = threading.Lock()


def xhangge_get_memory_service():
    """进程单例（首次调用时按 config 默认路径创建）。"""
    global _xhangge_memory_service
    with _xhangge_memory_service_lock:
        if _xhangge_memory_service is None:
            _xhangge_memory_service = XhanggeMemoryService()
        return _xhangge_memory_service
