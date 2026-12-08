# Author: xhangge
"""长期记忆抽取 + mem0 式比对（抽取 → 与已有记忆比对 → ADD / UPDATE / DELETE / NONE）。

流程：
1. extract_memories：让模型从一段对话里抽出值得长期记住的事实（带类型、重要度）和三元组；
2. reconcile：每条新事实先算向量、找相似旧记忆；
   - 没有相似旧记忆 → 直接 ADD（省一次模型调用）；
   - 有相似旧记忆 → 一次批量调用让模型给出 ADD/UPDATE/DELETE/NONE；
   - 模型输出解析不了 → 本地兜底：极相似视为 NONE，否则 ADD。
"""

import json

from memory.common import (
    XHANGGE_MEM_COMPARE_THRESHOLD, XHANGGE_MEM_DUP_THRESHOLD, XHANGGE_MEM_TYPES,
    xhangge_as_list, xhangge_clamp, xhangge_invoke_json, xhangge_log,
)

_XHANGGE_EXTRACT_PROMPT = """你是学习助手"雪花喵"的记忆抽取员。从下面这段对话中抽取值得长期记住的信息。
- type 取值：episodic（发生过的具体事件/经历，如"用户上次卡在递归题"）、
  semantic（稳定的事实/偏好/知识掌握情况，如"用户偏好先看例子再看定义"）、
  procedural（做事的步骤/流程/方法，如"用户调试 Python 的固定步骤：先…再…"）。
- importance：0 到 1，越影响以后辅导越高。
- triples：知识图谱三元组，subject/relation/object 都用简短中文，用户本人写作"用户"。
- 寒暄、客套、一次性的计算结果不要记。没有就给空列表。
只输出 JSON：
{{"memories": [{{"text": "...", "type": "semantic", "importance": 0.6}}],
  "triples": [{{"subject": "用户", "relation": "学习", "object": "Python"}}]}}

【对话】
{conversation}
"""

_XHANGGE_RECONCILE_PROMPT = """你是记忆管理员。对每条【新事实】，参考【已有记忆】决定操作：
- ADD：全新信息，新增；
- UPDATE：与某条已有记忆说的是同一件事但信息更全/更新，给出合并后的 text 和该记忆 id；
- DELETE：新事实与某条已有记忆矛盾，旧的应删除，给出该记忆 id；
- NONE：已有记忆已包含，无需操作。
只输出 JSON：{{"actions": [{{"fact": 0, "event": "ADD", "id": null, "text": "..."}}]}}

【已有记忆】
{old}

【新事实】
{new}
"""


def xhangge_extract_memories(llm, conversation):
    """抽取长期记忆与三元组。

    返回 {"memories": [...], "triples": [...]}；模型调用/解析彻底失败时返回 None，
    调用方据此"不推进保存进度"，等下次再试，避免 Ollama 没开时把这段对话永久漏掉。
    """
    empty = {"memories": [], "triples": []}
    if not conversation or not conversation.strip():
        return empty
    data = xhangge_invoke_json(llm, _XHANGGE_EXTRACT_PROMPT.format(conversation=conversation),
                               default=None)
    if isinstance(data, list):
        data = {"memories": data}
    if not isinstance(data, dict):
        return None
    memories = []
    for item in xhangge_as_list(data.get("memories") or data.get("facts")):
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or item.get("content") or "").strip()
        if not text or len(text) > 400:
            continue
        mem_type = str(item.get("type") or "episodic").strip().lower()
        memories.append({
            "text": text,
            "type": mem_type if mem_type in XHANGGE_MEM_TYPES else "episodic",
            "importance": xhangge_clamp(item.get("importance"), default=0.5),
        })
    triples = [t for t in xhangge_as_list(data.get("triples")) if isinstance(t, (dict, list))]
    return {"memories": memories, "triples": triples}


_XHANGGE_ENTITY_PROMPT = """从用户这句话里找出用户本人的个人信息（姓名、生日、手机号、邮箱、学校、专业、年级、城市等）。
value 必须是原话里逐字出现的片段，不要推断、换算或改写；没有就输出空列表。
只输出 JSON：[{{"entity": "用户", "key": "生日", "value": "原话片段"}}]

用户原话：{text}
"""


def xhangge_entity_llm_candidates(llm, text):
    """让模型补充实体候选（之后仍要过 verbatim/格式校验）；失败返回空列表。"""
    if llm is None or not text or "我" not in text or len(text) > 600:
        return []
    data = xhangge_invoke_json(llm, _XHANGGE_ENTITY_PROMPT.format(text=text), default=[], retries=0)
    if isinstance(data, dict):
        data = data.get("entities") or data.get("items") or [data]
    return [d for d in xhangge_as_list(data) if isinstance(d, dict)]


class XhanggeMemoryReconciler:
    """把新事实与已有长期记忆比对后落库。"""

    def __init__(self, long_term, embed_text):
        self._lt = long_term
        self._embed = embed_text  # text -> vector 或 None

    def reconcile(self, collection, facts, llm, source=""):
        stats = {"ADD": 0, "UPDATE": 0, "DELETE": 0, "NONE": 0}
        prepared = []
        for fact in facts or []:
            vector = self._embed(fact["text"])
            if not vector:
                continue  # 嵌入失败（Ollama 没开等）：这条先不记
            similar = [m for m in self._lt.search(collection, vector, k=5)
                       if m["similarity"] >= XHANGGE_MEM_COMPARE_THRESHOLD]
            prepared.append({"fact": fact, "vector": vector, "similar": similar})

        # 没有相似旧记忆的直接 ADD；有的统一交给模型判断
        to_judge = [p for p in prepared if p["similar"]]
        decisions = self._judge(to_judge, llm) if to_judge else {}
        for index, item in enumerate(prepared):
            fact, vector = item["fact"], item["vector"]
            if not item["similar"]:
                self._add(collection, fact, vector, source)
                stats["ADD"] += 1
                continue
            judge_index = to_judge.index(item)
            event, target, text = decisions.get(judge_index, self._fallback(item))
            try:
                if event == "UPDATE" and target:
                    old = next(m for m in item["similar"] if m["id"] == target)
                    new_text = text or fact["text"]
                    new_vec = vector if new_text == fact["text"] else (self._embed(new_text) or vector)
                    self._lt.update(collection, target, text=new_text, vector=new_vec,
                                    importance=max(float(old["meta"].get("importance", 0.5)),
                                                   fact["importance"]),
                                    created=float(old["meta"].get("created", 0)) or None)
                elif event == "DELETE" and target:
                    self._lt.delete(collection, [target])
                    self._add(collection, fact, vector, source)
                elif event == "ADD":
                    self._add(collection, fact, vector, source)
                else:
                    event = "NONE"
            except Exception as error:
                xhangge_log.warning("记忆比对落库失败喵：%s", error)
                continue
            stats[event] += 1
        return stats

    def _add(self, collection, fact, vector, source):
        self._lt.add(collection, fact["text"], vector, mem_type=fact.get("type", "episodic"),
                     importance=fact.get("importance", 0.5), source=source)

    @staticmethod
    def _fallback(item):
        best = max(m["similarity"] for m in item["similar"])
        return ("NONE", None, None) if best >= XHANGGE_MEM_DUP_THRESHOLD else ("ADD", None, None)

    def _judge(self, items, llm):
        """一次批量调用拿到每条新事实的决定：{序号: (event, 旧记忆真实id, text)}。"""
        temp_ids = {}
        old_lines = []
        for item in items:
            for mem in item["similar"]:
                if mem["id"] not in temp_ids.values():
                    temp = str(len(temp_ids))
                    temp_ids[temp] = mem["id"]
                    old_lines.append({"id": temp, "text": mem["text"]})
        new_lines = [{"fact": i, "text": item["fact"]["text"]} for i, item in enumerate(items)]
        data = xhangge_invoke_json(
            llm, _XHANGGE_RECONCILE_PROMPT.format(
                old=json.dumps(old_lines, ensure_ascii=False),
                new=json.dumps(new_lines, ensure_ascii=False)),
            default=None)
        actions = data.get("actions") if isinstance(data, dict) else data
        result = {}
        for action in xhangge_as_list(actions):
            if not isinstance(action, dict):
                continue
            try:
                index = int(action.get("fact"))
            except (TypeError, ValueError):
                continue
            if not 0 <= index < len(items):
                continue
            event = str(action.get("event") or "").upper().strip()
            if event not in ("ADD", "UPDATE", "DELETE", "NONE"):
                continue
            target = temp_ids.get(str(action.get("id")))
            allowed = {m["id"] for m in items[index]["similar"]}
            if event in ("UPDATE", "DELETE") and target not in allowed:
                continue  # 模型指向了不相干的记忆 → 不信，走兜底
            text = action.get("text")
            text = str(text).strip() if isinstance(text, str) and text.strip() else None
            result[index] = (event, target, text)
        return result
