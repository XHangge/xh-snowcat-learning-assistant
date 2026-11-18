# Author: xhangge
"""长期记忆向量库：独立的 chroma PersistentClient（与知识库目录分开）。

- 每个会话一个集合 xh_mem_s{session_id}：物理隔离，检索不靠 where 过滤，删会话直接删集合；
- 全局集合 xh_mem_lessons 存经验教训（入库前已去标识，跨会话共享）；
- 元数据：type(episodic/semantic/procedural)、importance(0-1)、created、source、archived、
  access_count、last_access；
- 排序 = 0.6*相似度 + 0.2*时间衰减(半衰期14天) + 0.2*重要度。
向量由我们自己算好再传进去（不用 chroma 自带的嵌入函数，避免它去下载模型）。
"""

import threading
import uuid

from memory.common import (
    XHANGGE_MEM_HALF_LIFE_DAYS, XHANGGE_MEM_RANK_WEIGHTS, XHANGGE_MEM_SESSION_PREFIX,
    XHANGGE_MEM_TYPES, xhangge_clamp, xhangge_cosine, xhangge_log, xhangge_ts,
)


def xhangge_session_collection(session_id):
    return f"{XHANGGE_MEM_SESSION_PREFIX}{int(session_id)}"


def xhangge_time_decay(created, now_ts, half_life_days=XHANGGE_MEM_HALF_LIFE_DAYS):
    """指数时间衰减：刚写入为 1，过一个半衰期为 0.5。"""
    try:
        age_days = max(0.0, (float(now_ts) - float(created)) / 86400.0)
    except (TypeError, ValueError):
        return 0.5
    return 0.5 ** (age_days / float(half_life_days))


def xhangge_rank_score(similarity, created, importance, now_ts):
    w_sim, w_time, w_imp = XHANGGE_MEM_RANK_WEIGHTS
    return (w_sim * float(similarity) + w_time * xhangge_time_decay(created, now_ts)
            + w_imp * xhangge_clamp(importance))


def _xhangge_vec(value):
    try:
        return [float(x) for x in value]
    except (TypeError, ValueError):
        return []


class XhanggeLongTermStore:
    """chroma 集合的增删改查 + 排序检索。"""

    def __init__(self, chroma_dir, now):
        self._dir = str(chroma_dir)
        self._now = now
        self._client = None
        self._lock = threading.RLock()

    @property
    def client(self):
        with self._lock:
            if self._client is None:
                import chromadb
                from chromadb.config import Settings

                self._client = chromadb.PersistentClient(
                    path=self._dir, settings=Settings(anonymized_telemetry=False))
            return self._client

    def _collection(self, name, create=False):
        with self._lock:
            if create:
                return self.client.get_or_create_collection(name, embedding_function=None)
            try:
                return self.client.get_collection(name, embedding_function=None)
            except Exception:
                return None

    def has_collection(self, name):
        return self._collection(name) is not None

    def list_session_collections(self):
        try:
            names = [getattr(c, "name", c) for c in self.client.list_collections()]
        except Exception:
            return []
        return [n for n in names if str(n).startswith(XHANGGE_MEM_SESSION_PREFIX)]

    def delete_collection(self, name):
        with self._lock:
            try:
                self.client.delete_collection(name)
                return True
            except Exception:
                return False

    # ---------------- 写 ----------------
    def add(self, name, text, vector, *, mem_type="episodic", importance=0.5, source="",
            extra=None):
        if not text or not vector:
            return None
        meta = {
            "type": mem_type if mem_type in XHANGGE_MEM_TYPES else "episodic",
            "importance": xhangge_clamp(importance),
            "created": xhangge_ts(self._now()),
            "source": str(source or ""),
            "archived": False,
            "access_count": 0,
            "last_access": 0.0,
        }
        for key, value in (extra or {}).items():
            if isinstance(value, (str, int, float, bool)):
                meta[key] = value
        mem_id = uuid.uuid4().hex
        with self._lock:
            col = self._collection(name, create=True)
            col.add(ids=[mem_id], embeddings=[_xhangge_vec(vector)], documents=[str(text)],
                    metadatas=[meta])
        return mem_id

    def update(self, name, mem_id, *, text=None, vector=None, **meta_fields):
        """改文本/向量/元数据（元数据先读出再合并，保证不丢字段）。"""
        with self._lock:
            col = self._collection(name)
            if col is None:
                return False
            got = col.get(ids=[mem_id], include=["metadatas"])
            if not got.get("ids"):
                return False
            meta = dict((got.get("metadatas") or [{}])[0] or {})
            for key, value in meta_fields.items():
                if isinstance(value, (str, int, float, bool)):
                    meta[key] = value
            kwargs = {"ids": [mem_id], "metadatas": [meta]}
            if text is not None:
                kwargs["documents"] = [str(text)]
            if vector is not None:
                kwargs["embeddings"] = [_xhangge_vec(vector)]
            col.update(**kwargs)
            return True

    def delete(self, name, ids):
        ids = [i for i in (ids or []) if i]
        if not ids:
            return
        with self._lock:
            col = self._collection(name)
            if col is not None:
                col.delete(ids=ids)

    # ---------------- 读 ----------------
    def items(self, name, limit=None, include_archived=True):
        """取集合里全部条目（带向量），按创建时间倒序。"""
        col = self._collection(name)
        if col is None:
            return []
        try:
            got = col.get(include=["documents", "metadatas", "embeddings"])
        except Exception as error:
            xhangge_log.warning("读取记忆集合失败喵：%s", error)
            return []
        result = []
        ids = got.get("ids") or []
        docs = got.get("documents")
        metas = got.get("metadatas")
        embs = got.get("embeddings")
        for i, mem_id in enumerate(ids):
            meta = dict(metas[i] or {}) if metas is not None else {}
            if not include_archived and meta.get("archived"):
                continue
            result.append({
                "id": mem_id,
                "text": docs[i] if docs is not None else "",
                "meta": meta,
                "embedding": _xhangge_vec(embs[i]) if embs is not None else [],
            })
        result.sort(key=lambda x: -float(x["meta"].get("created", 0) or 0))
        return result[:limit] if limit else result

    def count(self, name):
        col = self._collection(name)
        try:
            return col.count() if col is not None else 0
        except Exception:
            return 0

    def search(self, name, query_vec, k=6, include_archived=False, where=None,
               min_similarity=0.0):
        """先按向量召回较多候选，再用"相似度+时间衰减+重要度"重排，返回前 k 条。"""
        col = self._collection(name)
        if col is None or not query_vec:
            return []
        total = self.count(name)
        if total <= 0:
            return []
        n = min(total, max(k * 4, 20))
        query = _xhangge_vec(query_vec)
        try:
            kwargs = {"query_embeddings": [query], "n_results": n,
                      "include": ["documents", "metadatas", "embeddings"]}
            if where:
                kwargs["where"] = where
            got = col.query(**kwargs)
        except Exception as error:
            xhangge_log.warning("记忆检索失败喵：%s", error)
            return []
        now_ts = xhangge_ts(self._now())
        ranked = []
        ids = (got.get("ids") or [[]])[0]
        docs = (got.get("documents") or [[]])[0]
        metas = (got.get("metadatas") or [[]])[0]
        embs = got.get("embeddings")
        embs = embs[0] if embs is not None and len(embs) else []
        for i, mem_id in enumerate(ids):
            meta = dict(metas[i] or {})
            if not include_archived and meta.get("archived"):
                continue
            sim = xhangge_cosine(query, embs[i]) if i < len(embs) else 0.0
            if sim < min_similarity:
                continue
            ranked.append({
                "id": mem_id, "text": docs[i], "meta": meta, "similarity": sim,
                "score": xhangge_rank_score(sim, meta.get("created", now_ts),
                                            meta.get("importance", 0.5), now_ts),
            })
        ranked.sort(key=lambda x: -x["score"])
        return ranked[:k]
