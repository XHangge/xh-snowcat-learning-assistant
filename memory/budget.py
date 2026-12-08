# Author: xhangge
"""上下文用量估算：tiktoken(cl100k_base) 分别估 system / 历史 / 记忆 / 知识库 / 本轮问题。

cl100k 不是 qwen 的分词器，中文估算会有偏差；所以模型返回真实 prompt token 后，
用 record_actual 记一个"实际/估算"比例系数（指数平滑），之后估算都乘上它。
"""

import threading

# 每条消息的格式开销（角色标记、分隔符等），按 OpenAI 的经验值估
_XHANGGE_PER_MESSAGE_OVERHEAD = 4


class XhanggeTokenBudget:
    """token 计数 + 每会话校准系数。"""

    def __init__(self, store=None):
        self._store = store
        self._encoder = None
        self._encoder_failed = False
        self._lock = threading.Lock()
        self._calibration = {}
        try:
            if store is not None:
                self._calibration.update(store.all_calibrations())
        except Exception:
            pass

    def _get_encoder(self):
        if self._encoder is None and not self._encoder_failed:
            try:
                import tiktoken

                self._encoder = tiktoken.get_encoding("cl100k_base")
            except Exception:
                # 离线拿不到编码表时降级：中文约 1 字 1 token，英文约 4 字符 1 token
                self._encoder_failed = True
        return self._encoder

    def count(self, text):
        text = str(text or "")
        if not text:
            return 0
        enc = self._get_encoder()
        if enc is not None:
            try:
                return len(enc.encode(text, disallowed_special=()))
            except Exception:
                pass
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        return cjk + max(0, len(text) - cjk) // 4

    def count_message(self, msg):
        return self.count(msg.get("content", "")) + _XHANGGE_PER_MESSAGE_OVERHEAD

    def calibration(self, session_id):
        return self._calibration.get(session_id)

    def record_actual(self, session_id, prompt_tokens, estimated_tokens):
        """记录模型真实 prompt token 与估算值的比例（EMA 平滑，夹在 0.3~3 之间）。"""
        try:
            prompt_tokens = float(prompt_tokens)
            estimated_tokens = float(estimated_tokens)
        except (TypeError, ValueError):
            return
        if prompt_tokens <= 0 or estimated_tokens <= 0:
            return
        ratio = max(0.3, min(3.0, prompt_tokens / estimated_tokens))
        with self._lock:
            old = self._calibration.get(session_id)
            new = ratio if old is None else 0.5 * old + 0.5 * ratio
            self._calibration[session_id] = new
        try:
            if self._store is not None:
                self._store.set_meta(session_id, calibration=new)
        except Exception:
            pass

    def forget(self, session_id):
        self._calibration.pop(session_id, None)

    def usage(self, session_id, *, system_prompt, messages, memory_text="", rag_text="",
              window):
        """计算各部分 token 与总占比。

        messages：本次要发给模型的消息（role/content），最后一条用户消息算"本轮问题"，
        其余 user/assistant 算历史，role=system 的并入 system。
        """
        parts = {"system": 0, "history": 0, "memory": 0, "rag": 0, "question": 0}
        parts["system"] = self.count(system_prompt) + (_XHANGGE_PER_MESSAGE_OVERHEAD if system_prompt else 0)
        msgs = [m for m in (messages or []) if isinstance(m, dict)]
        last_user = None
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user":
                last_user = i
                break
        for i, msg in enumerate(msgs):
            tokens = self.count_message(msg)
            if msg.get("role") == "system":
                parts["system"] += tokens
            elif i == last_user:
                parts["question"] += tokens
            else:
                parts["history"] += tokens
        parts["memory"] = self.count(memory_text)
        parts["rag"] = self.count(rag_text)
        raw = sum(parts.values())
        factor = self.calibration(session_id)
        if factor:
            parts = {k: int(round(v * factor)) for k, v in parts.items()}
        used = sum(parts.values()) if factor else raw
        try:
            window = int(window)
        except (TypeError, ValueError):
            window = 0
        ratio = used / window if window > 0 else 0.0
        return {"used": used, "window": window, "ratio": ratio,
                "estimated": factor is None, "raw": raw, "parts": parts}
