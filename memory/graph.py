# Author: xhangge
"""知识图谱：memory.db 里的三元组 (subject, relation, object)。

- 写入：同主体同关系出现不同客体 → 旧的标记 valid=0 + invalidated_at，不覆盖、不删除；
  "喜欢/学习/使用"这类天然多值的关系不算冲突，可以并存。
- 查询：用 networkx 建图，从问题里出现的实体出发扩展 1~2 跳，把相关关系带进记忆块。
"""

import re

from memory.common import xhangge_log, xhangge_ts

# 天然多值的关系：同一主体可以同时有多个客体，不视为冲突
XHANGGE_GRAPH_MULTI_RELATIONS = {
    "喜欢", "讨厌", "学习", "学过", "在学", "掌握", "会", "使用", "用", "认识", "朋友",
    "包含", "参加", "读过", "看过", "感兴趣", "擅长", "拥有",
}
_XHANGGE_FIELD_MAX = 60


def _xhangge_clean(value):
    value = re.sub(r"\s+", " ", str(value or "")).strip().strip("\"'“”‘’")
    return value[:_XHANGGE_FIELD_MAX]


class XhanggeKnowledgeGraph:
    """三元组读写 + 多跳扩展。"""

    def __init__(self, store, now):
        self._store = store
        self._now = now

    def add_triples(self, session_id, triples, source=""):
        """写入一批三元组，返回实际新增条数。"""
        added = 0
        conn = self._store.conn
        for triple in triples or []:
            if isinstance(triple, (list, tuple)) and len(triple) == 3:
                subject, relation, obj = triple
            elif isinstance(triple, dict):
                subject = triple.get("subject") or triple.get("s")
                relation = triple.get("relation") or triple.get("predicate") or triple.get("r")
                obj = triple.get("object") or triple.get("o")
            else:
                continue
            subject, relation, obj = _xhangge_clean(subject), _xhangge_clean(relation), _xhangge_clean(obj)
            if not subject or not relation or not obj or subject == obj:
                continue
            try:
                same = conn.execute(
                    "SELECT id FROM xh_triples WHERE session_id=? AND subject=? AND relation=? "
                    "AND object=? AND valid=1", (session_id, subject, relation, obj),
                ).fetchone()
                if same:
                    continue
                now_ts = xhangge_ts(self._now())
                if relation not in XHANGGE_GRAPH_MULTI_RELATIONS:
                    # 冲突：旧客体失效（保留记录，便于追溯"以前是什么"）
                    conn.execute(
                        "UPDATE xh_triples SET valid=0, invalidated_at=? WHERE session_id=? "
                        "AND subject=? AND relation=? AND object<>? AND valid=1",
                        (now_ts, session_id, subject, relation, obj),
                    )
                conn.execute(
                    "INSERT INTO xh_triples (session_id, subject, relation, object, valid, created, "
                    "source) VALUES (?,?,?,?,1,?,?)",
                    (session_id, subject, relation, obj, now_ts, str(source or "")),
                )
                conn.commit()
                added += 1
            except Exception as error:
                xhangge_log.warning("三元组写入失败喵：%s", error)
        return added

    def triples(self, session_id, valid_only=True):
        sql = ("SELECT id, subject, relation, object, valid, created, invalidated_at, source "
               "FROM xh_triples WHERE session_id=?")
        if valid_only:
            sql += " AND valid=1"
        try:
            rows = self._store.conn.execute(sql + " ORDER BY id ASC", (session_id,)).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def expand(self, session_id, query, hops=2, limit=12):
        """从问题中出现的实体扩展 hops 跳，返回 ["主体 —关系→ 客体", ...]。"""
        rows = self.triples(session_id)
        if not rows or not query:
            return []
        try:
            import networkx as nx
        except Exception:
            return []
        graph = nx.MultiDiGraph()
        for r in rows:
            graph.add_edge(r["subject"], r["object"], relation=r["relation"], created=r["created"])
        text = str(query)
        # 问题里逐字出现的节点作为起点；"我/我的"视为"用户"
        seeds = {n for n in graph.nodes if len(n) >= 2 and n in text}
        if re.search(r"我", text) and graph.has_node("用户"):
            seeds.add("用户")
        if not seeds:
            return []
        undirected = graph.to_undirected(as_view=True)
        reached = {}
        for seed in seeds:
            for node, dist in nx.single_source_shortest_path_length(undirected, seed, cutoff=hops).items():
                reached[node] = min(dist, reached.get(node, dist))
        lines = []
        seen = set()
        edges = sorted(graph.edges(data=True),
                       key=lambda e: (min(reached.get(e[0], 9), reached.get(e[1], 9)), -e[2]["created"]))
        for subject, obj, data in edges:
            # 两端都在扩展范围内、且至少一端距离起点 < hops，才算"相关关系"
            if subject not in reached or obj not in reached:
                continue
            if min(reached[subject], reached[obj]) >= hops:
                continue
            line = f"{subject} —{data['relation']}→ {obj}"
            if line not in seen:
                seen.add(line)
                lines.append(line)
            if len(lines) >= limit:
                break
        return lines
