# Author: xhangge
"""记忆整理。

轻量整理（每次记忆任务结束后跑，不调模型）：
- 同类型且高度相似（>= 0.92）的重复记忆合并：留重要度高的，访问次数相加；
- 把检索时累计的访问次数写回元数据（access_count / last_access）。

深度整理（按设置每天或每周一次，调模型）：
- 同主题的情景记忆归组（相似度 >= 0.75 且至少 3 条）→ 模型提炼出一条语义记忆，
  组里若是重复的做事流程，同时提炼一条程序记忆；
- 原情景记忆降权（importance 减半）并标记 archived，不删除；
- 上次整理时间记在 memory.db，应用没开时错过的，下次启动发现到期就补跑。
"""

import json

from memory.common import (
    XHANGGE_MEM_DEEP_PERIODS, XHANGGE_MEM_DUP_THRESHOLD, XHANGGE_MEM_GROUP_MIN,
    XHANGGE_MEM_GROUP_THRESHOLD, XHANGGE_MEM_LIGHT_SCAN_LIMIT, xhangge_clamp, xhangge_cosine,
    xhangge_invoke_json, xhangge_log, xhangge_ts,
)

XHANGGE_DEEP_LAST_KEY = "deep_consolidation_last"

_XHANGGE_DEEP_PROMPT = """下面是同一主题的若干条"情景记忆"（用户经历过的具体事件）。请提炼：
- semantic：一条概括性的、稳定的结论（如用户的掌握情况、偏好、薄弱点），一句话；
- procedural：如果这些事件体现了反复出现的做事流程/步骤，写成"步骤1→步骤2→…"，否则给空字符串；
- importance：0 到 1。
只输出 JSON：{{"semantic": "...", "procedural": "", "importance": 0.7}}

【情景记忆】
{items}
"""


class XhanggeConsolidator:
    """轻量 / 深度整理。"""

    def __init__(self, long_term, store, now):
        self._lt = long_term
        self._store = store
        self._now = now

    # ---------------- 轻量整理 ----------------
    def light(self, collection, access_counts=None):
        stats = {"merged": 0, "touched": 0}
        items = self._lt.items(collection, limit=XHANGGE_MEM_LIGHT_SCAN_LIMIT, include_archived=False)
        if not items:
            return stats
        now_ts = xhangge_ts(self._now())
        by_id = {it["id"]: it for it in items}
        for mem_id, n in (access_counts or {}).items():
            item = by_id.get(mem_id)
            if item is None or n <= 0:
                continue
            item["meta"]["access_count"] = int(item["meta"].get("access_count", 0) or 0) + int(n)
            if self._lt.update(collection, mem_id, access_count=item["meta"]["access_count"],
                               last_access=now_ts):
                stats["touched"] += 1
        removed = set()
        for i, a in enumerate(items):
            if a["id"] in removed:
                continue
            for b in items[i + 1:]:
                if b["id"] in removed or a["meta"].get("type") != b["meta"].get("type"):
                    continue
                if xhangge_cosine(a["embedding"], b["embedding"]) < XHANGGE_MEM_DUP_THRESHOLD:
                    continue
                keep, drop = self._pick(a, b)
                merged_access = (int(keep["meta"].get("access_count", 0) or 0)
                                 + int(drop["meta"].get("access_count", 0) or 0))
                importance = max(float(keep["meta"].get("importance", 0.5)),
                                 float(drop["meta"].get("importance", 0.5)))
                self._lt.update(collection, keep["id"], access_count=merged_access,
                                importance=importance)
                keep["meta"].update(access_count=merged_access, importance=importance)
                self._lt.delete(collection, [drop["id"]])
                removed.add(drop["id"])
                stats["merged"] += 1
                if drop is a:
                    break
        return stats

    @staticmethod
    def _pick(a, b):
        """重复的两条留哪条：重要度高的；一样就留更早的（更早说明被验证得更久）。"""
        ia, ib = float(a["meta"].get("importance", 0.5)), float(b["meta"].get("importance", 0.5))
        if ia != ib:
            return (a, b) if ia > ib else (b, a)
        ca, cb = float(a["meta"].get("created", 0)), float(b["meta"].get("created", 0))
        return (a, b) if ca <= cb else (b, a)

    # ---------------- 深度整理 ----------------
    def is_due(self, settings):
        period_name = ((settings or {}).get("memory") or {}).get("deep_consolidation", "daily")
        period = XHANGGE_MEM_DEEP_PERIODS.get(period_name, XHANGGE_MEM_DEEP_PERIODS["daily"])
        try:
            last = float(self._store.kv_get(XHANGGE_DEEP_LAST_KEY, "") or 0)
        except (TypeError, ValueError):
            last = 0.0
        return xhangge_ts(self._now()) - last >= period

    def mark_done(self):
        self._store.kv_set(XHANGGE_DEEP_LAST_KEY, xhangge_ts(self._now()))

    @staticmethod
    def group_episodic(items):
        """贪心归组：以最早的未分组条目为种子，把与种子相似度够高的情景记忆归进来。"""
        episodic = [it for it in items if it["meta"].get("type") == "episodic"
                    and not it["meta"].get("archived") and it["embedding"]]
        episodic.sort(key=lambda it: float(it["meta"].get("created", 0)))
        used = set()
        groups = []
        for seed in episodic:
            if seed["id"] in used:
                continue
            group = [seed] + [it for it in episodic if it["id"] not in used and it is not seed
                              and xhangge_cosine(seed["embedding"], it["embedding"])
                              >= XHANGGE_MEM_GROUP_THRESHOLD]
            if len(group) >= XHANGGE_MEM_GROUP_MIN:
                used.update(it["id"] for it in group)
                groups.append(group)
        return groups

    def deep(self, collection, llm, embed_text, ctx=None):
        """对一个集合做深度整理，返回 {"groups", "semantic", "procedural", "archived"}。"""
        stats = {"groups": 0, "semantic": 0, "procedural": 0, "archived": 0}
        items = self._lt.items(collection, include_archived=False)
        for group in self.group_episodic(items):
            if ctx is not None and getattr(ctx, "cancelled", False):
                break
            stats["groups"] += 1
            data = xhangge_invoke_json(llm, _XHANGGE_DEEP_PROMPT.format(
                items=json.dumps([g["text"] for g in group], ensure_ascii=False, indent=0)),
                default=None)
            if not isinstance(data, dict):
                continue  # 模型失败：这组先不动，下次再整理
            semantic = str(data.get("semantic") or "").strip()
            procedural = str(data.get("procedural") or "").strip()
            importance = xhangge_clamp(data.get("importance"), default=0.7)
            produced = False
            for text, mem_type in ((semantic, "semantic"), (procedural, "procedural")):
                if not text:
                    continue
                vector = embed_text(text)
                if not vector:
                    continue
                self._lt.add(collection, text, vector, mem_type=mem_type, importance=importance,
                             source="deep_consolidation", extra={"derived_from": len(group)})
                stats[mem_type] += 1
                produced = True
            if not produced:
                continue
            for item in group:
                old_imp = float(item["meta"].get("importance", 0.5))
                try:
                    self._lt.update(collection, item["id"], archived=True,
                                    importance=round(old_imp * 0.5, 4))
                    stats["archived"] += 1
                except Exception as error:
                    xhangge_log.warning("情景记忆降权失败喵：%s", error)
        return stats
