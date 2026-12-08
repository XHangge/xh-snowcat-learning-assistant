# Author: xhangge
"""短期记忆（每会话）：current_goals 当前目标 / confirmed_facts 已确认事实 / pending_facts 待确认事实。

每轮回答后，后台用模型结合"上一版短期记忆 + 最近一轮对话"给出增量：
新增哪些、哪些待确认被用户证实（promote）、哪些已失效（remove）。
合并逻辑在本地确定性完成——模型漏写某条旧事实不会导致它被误删，
只有模型明确 remove 才删。每次更新都在 memory.db 存一个新版本，历史可追溯。
"""

import copy
import json

from memory.common import (
    XHANGGE_MEM_MAX_ITEMS_PER_LIST, xhangge_as_list, xhangge_clamp, xhangge_invoke_json,
    xhangge_message_key, xhangge_norm_text, xhangge_split_turns, xhangge_turn_user,
    xhangge_turns_text,
)

XHANGGE_SHORT_TERM_KINDS = ("current_goals", "confirmed_facts", "pending_facts")
_XHANGGE_DEFAULT_CONF = {"current_goals": 0.8, "confirmed_facts": 0.8, "pending_facts": 0.5}

_XHANGGE_SHORT_TERM_PROMPT = """你是对话记忆整理员。根据【上一版短期记忆】和【最近一轮对话】，输出短期记忆的更新。
规则：
- current_goals：用户当前想完成的目标（没有变化可以给空列表，表示沿用旧目标）。
- confirmed_facts：用户明确说出或明确认可的新事实。
- pending_facts：模型推测的、或用户没明确确认的新事实。
- promote：上一版 pending_facts 中被用户本轮明确证实的条目原文。
- remove：上一版中被用户否认或已经失效的条目原文。
- 每条格式 {{"text": "...", "confidence": 0到1}}，只写新增或变化的，不要重复旧条目。
只输出一个 JSON 对象：
{{"current_goals": [], "confirmed_facts": [], "pending_facts": [], "promote": [], "remove": []}}

【上一版短期记忆】
{previous}

【最近一轮对话】
{turn}
"""


def xhangge_empty_short_term():
    return {kind: [] for kind in XHANGGE_SHORT_TERM_KINDS}


def _xhangge_same(a, b):
    """两条文本是否指同一件事：规整后相等，或较长文本包含较短文本（至少 4 字）。"""
    na, nb = xhangge_norm_text(a), xhangge_norm_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    return len(short) >= 4 and short in long_


def _xhangge_find(items, text):
    for i, item in enumerate(items):
        if _xhangge_same(item.get("text", ""), text):
            return i
    return -1


class XhanggeShortTermMemory:
    """短期记忆的更新与读取。"""

    def __init__(self, store):
        self._store = store

    def get(self, session_id):
        data = None
        try:
            data = self._store.latest_short_term(session_id)
        except Exception:
            data = None
        result = xhangge_empty_short_term()
        if isinstance(data, dict):
            for kind in XHANGGE_SHORT_TERM_KINDS:
                result[kind] = [i for i in data.get(kind, []) if isinstance(i, dict)]
        return result

    def history(self, session_id):
        try:
            return self._store.short_term_history(session_id)
        except Exception:
            return []

    def update(self, session_id, messages, llm):
        """用最近一轮对话更新短期记忆；模型失败或无输出时不产生新版本，返回 None。"""
        turns = xhangge_split_turns(messages)
        if not turns:
            return None
        last = turns[-1]
        user_pos, user_msg = xhangge_turn_user(last)
        if user_msg is None:
            return None
        user_key = xhangge_message_key(user_msg, user_pos)
        valid_keys = {xhangge_message_key(m, p) for p, m in last["items"]}
        previous = self.get(session_id)
        prompt = _XHANGGE_SHORT_TERM_PROMPT.format(
            previous=json.dumps(
                {k: [i.get("text", "") for i in v] for k, v in previous.items()},
                ensure_ascii=False),
            turn=xhangge_turns_text([last], limit=3000),
        )
        data = xhangge_invoke_json(llm, prompt, default=None)
        if not isinstance(data, dict):
            return None
        state = self.merge(previous, data, user_key, valid_keys)
        if state == previous:
            return state
        self._store.save_short_term(session_id, state)
        return state

    # ---------------- 确定性合并 ----------------
    @staticmethod
    def _normalize_items(raw, kind, user_key, valid_keys):
        items = []
        for entry in xhangge_as_list(raw):
            if isinstance(entry, str):
                entry = {"text": entry}
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("text") or entry.get("content") or "").strip()
            if not text or len(text) > 300:
                continue
            source = str(entry.get("source_message_id") or "")
            items.append({
                "text": text,
                "confidence": xhangge_clamp(entry.get("confidence"),
                                            default=_XHANGGE_DEFAULT_CONF[kind]),
                # 模型给的来源不在本轮里就不信，统一记为本轮用户消息
                "source_message_id": source if source in valid_keys else user_key,
            })
        return items

    @staticmethod
    def _texts(raw):
        out = []
        for entry in xhangge_as_list(raw):
            if isinstance(entry, dict):
                entry = entry.get("text") or entry.get("content") or ""
            if isinstance(entry, str) and entry.strip():
                out.append(entry.strip())
        return out

    def merge(self, previous, data, user_key, valid_keys):
        state = copy.deepcopy(previous)
        goals = state["current_goals"]
        confirmed = state["confirmed_facts"]
        pending = state["pending_facts"]

        # 1) 明确失效的条目：三类里都删掉
        for text in self._texts(data.get("remove")):
            for items in (goals, confirmed, pending):
                idx = _xhangge_find(items, text)
                if idx >= 0:
                    items.pop(idx)

        # 2) 待确认 → 已确认（保留原始来源，另记确认消息）
        for text in self._texts(data.get("promote")):
            idx = _xhangge_find(pending, text)
            if idx >= 0:
                item = pending.pop(idx)
                item["confidence"] = max(0.8, float(item.get("confidence", 0.5)))
                item["confirmed_by"] = user_key
                if _xhangge_find(confirmed, item["text"]) < 0:
                    confirmed.append(item)

        # 3) 新的已确认事实：若与待确认重复，等同于升级
        for item in self._normalize_items(data.get("confirmed_facts"), "confirmed_facts",
                                          user_key, valid_keys):
            p_idx = _xhangge_find(pending, item["text"])
            if p_idx >= 0:
                old = pending.pop(p_idx)
                item["source_message_id"] = old.get("source_message_id", item["source_message_id"])
                item["confirmed_by"] = user_key
            c_idx = _xhangge_find(confirmed, item["text"])
            if c_idx >= 0:
                confirmed[c_idx]["confidence"] = max(confirmed[c_idx]["confidence"], item["confidence"])
            else:
                confirmed.append(item)

        # 4) 新的待确认事实：已确认里有就忽略
        for item in self._normalize_items(data.get("pending_facts"), "pending_facts",
                                          user_key, valid_keys):
            if _xhangge_find(confirmed, item["text"]) >= 0:
                continue
            p_idx = _xhangge_find(pending, item["text"])
            if p_idx >= 0:
                pending[p_idx]["confidence"] = item["confidence"]
            else:
                pending.append(item)

        # 5) 目标：模型给了非空列表就整体替换（目标会随对话推进而变），旧来源尽量保留
        new_goals = self._normalize_items(data.get("current_goals"), "current_goals",
                                          user_key, valid_keys)
        if new_goals:
            for item in new_goals:
                idx = _xhangge_find(goals, item["text"])
                if idx >= 0:
                    item["source_message_id"] = goals[idx].get("source_message_id",
                                                               item["source_message_id"])
            state["current_goals"] = new_goals

        for kind in XHANGGE_SHORT_TERM_KINDS:
            state[kind] = state[kind][-XHANGGE_MEM_MAX_ITEMS_PER_LIST:]
        return state
