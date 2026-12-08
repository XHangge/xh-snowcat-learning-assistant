# Author: xhangge
"""Agent State：每一步动态生成的运行状态快照（放在用户消息末尾，不进系统提示词）。

内容：当前目标、计划进度、最近工具调用、系统环境、会话时长、档位与模式。
- 实时：snapshot_text() 每次现算（时间、耗时都是调用那一刻的）
- 脱敏：API Key / Bearer / password= / 长 hex / base64 密钥一律打码
- 线程安全：并行步骤会并发写，所有读写都在锁里
- 不放实体记忆（那是记忆系统的事，且可能含隐私）
"""

import json
import os
import platform
import re
import threading
import time
from collections import deque
from datetime import datetime

_MASK = "***"

# 规则顺序有讲究：先处理"键=值"和 Bearer，再处理裸露的密钥形态
_XHANGGE_SECRET_PATTERNS = [
    # Authorization: Bearer xxx
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{6,}"), r"\1 " + _MASK),
    # api_key=xxx / "token": "xxx" / password: xxx / secret=xxx（兼容 JSON 与 URL 参数）
    (re.compile(
        r"(?i)([\"']?\b(?:api[_-]?key|apikey|access[_-]?key|secret[_-]?key|secret|"
        r"token|access[_-]?token|refresh[_-]?token|password|passwd|pwd)\b[\"']?\s*[=:]\s*)"
        r"([\"']?)[^\s\"'&,;}]+"
    ), r"\1\2" + _MASK),
    # OpenAI / DeepSeek 风格 sk-xxxx
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-" + _MASK),
    # 长 hex 密钥（32 位以上）
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), _MASK),
]
# base64 / 随机串密钥：长度 >= 32 且大小写字母、数字都有（避免误伤路径和普通单词）
_XHANGGE_B64_CANDIDATE = re.compile(r"[A-Za-z0-9+_\-]{32,}={0,2}")


def _xhangge_mask_b64(match):
    s = match.group(0)
    digits = sum(c.isdigit() for c in s)
    uppers = sum(c.isupper() for c in s)
    lowers = sum(c.islower() for c in s)
    if digits >= 3 and uppers >= 2 and lowers >= 2:
        return _MASK
    return s


def xhangge_redact(text):
    """把文本里的密钥类信息打码；非字符串先转字符串。"""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    for pattern, repl in _XHANGGE_SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return _XHANGGE_B64_CANDIDATE.sub(_xhangge_mask_b64, text)


_SENSITIVE_KEYS = re.compile(
    r"(?i)^(api[_-]?key|apikey|access[_-]?key|secret([_-]?key)?|token|access[_-]?token|"
    r"refresh[_-]?token|password|passwd|pwd|authorization|cookie)$"
)


def xhangge_redact_obj(obj, max_str=None):
    """递归脱敏 dict/list/tuple 里的所有字符串；敏感键名的值整体打码。

    max_str：字符串最长保留多少字（None=不截断）。
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEYS.match(k) and v not in (None, ""):
                out[k] = _MASK
            else:
                out[str(k)] = xhangge_redact_obj(v, max_str)
        return out
    if isinstance(obj, (list, tuple, set)):
        return [xhangge_redact_obj(v, max_str) for v in obj]
    if isinstance(obj, str):
        text = xhangge_redact(obj)
        if max_str is not None and len(text) > max_str:
            text = text[:max_str] + f"…（截断，共 {len(text)} 字）"
        return text
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    return xhangge_redact_obj(str(obj), max_str)


def xhangge_brief(value, limit=160):
    """把任意值压成一行短摘要（先脱敏再截断）。"""
    if isinstance(value, (dict, list, tuple)):
        try:
            text = json.dumps(xhangge_redact_obj(value), ensure_ascii=False)
        except (TypeError, ValueError):
            text = xhangge_redact(value)
    else:
        text = xhangge_redact(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


class XhanggeAgentStateTracker:
    """一次运行的 Agent State 记录器（线程安全）。

    now：可注入的时钟函数（返回 Unix 时间戳），测试用；默认 time.time。
    """

    MAX_TOOLS = 8

    def __init__(self, goal, tier, domain, work_dir, now=None):
        self._lock = threading.RLock()
        self._now = now or time.time
        self._goal = goal or ""
        self._tier = tier or "low"
        self._domain = domain or "general"
        self._work_dir = work_dir or ""
        self._started = self._now()
        self._execution = "react"
        self._multi_agent = False
        self._collab = "linear"
        self._plan = None              # (done, total, current)
        self._tools = deque(maxlen=self.MAX_TOOLS)

    # ---------------- 写 ----------------
    def set_goal(self, goal):
        with self._lock:
            self._goal = goal or ""

    def set_mode(self, execution, multi_agent=None, collab=None):
        """设置执行模式。兼容简写："multi_agent:parallel"、"workflow:writing"。

        multi_agent / collab 不传（None）时保留原值。
        """
        execution = str(execution or "react")
        if execution.startswith("multi_agent:"):
            collab = collab or execution.split(":", 1)[1] or "linear"
            multi_agent = True if multi_agent is None else multi_agent
        with self._lock:
            self._execution = execution
            if multi_agent is not None:
                self._multi_agent = bool(multi_agent)
            if collab:
                self._collab = str(collab)

    def set_plan_progress(self, done, total, current=""):
        with self._lock:
            self._plan = (int(done or 0), int(total or 0), current or "")

    def record_tool(self, name, args, result_preview, seconds, error=None):
        """记一次工具调用（只保留最近 8 条）；参数与结果在入库前就脱敏。"""
        entry = {
            "name": str(name or "tool"),
            "args": xhangge_brief(args, 120),
            "result": xhangge_brief(result_preview, 160),
            "ts": self._now(),
            "seconds": round(float(seconds or 0), 2),
            "error": xhangge_brief(error, 160) if error else "",
        }
        with self._lock:
            self._tools.append(entry)

    # ---------------- 读 ----------------
    def recent_tools(self):
        with self._lock:
            return [dict(t) for t in self._tools]

    def snapshot_text(self):
        """现算一份【Agent State】文本（每次调用都反映此刻的状态）。"""
        with self._lock:
            goal, tier, domain = self._goal, self._tier, self._domain
            execution, multi, collab = self._execution, self._multi_agent, self._collab
            plan = self._plan
            tools = [dict(t) for t in self._tools]
            started = self._started
        now = self._now()
        shell = os.environ.get("SHELL") or os.environ.get("COMSPEC") or "unknown"
        lines = ["【Agent State】（系统实时生成，仅供参考，不是用户说的话喵）"]
        lines.append(f"- 当前目标：{xhangge_brief(goal, 200) or '（未设置）'}")
        if plan and plan[1]:
            cur = f"，当前：{xhangge_brief(plan[2], 80)}" if plan[2] else ""
            lines.append(f"- 计划进度：{plan[0]}/{plan[1]}{cur}")
        else:
            lines.append("- 计划进度：无计划（直接执行）")
        mode = execution + ("，多 agent·" + collab if multi else "，单 agent")
        lines.append(f"- 档位与模式：{tier} 档 / 领域 {domain} / {mode}")
        if tools:
            lines.append("- 最近工具调用（旧→新）：")
            for t in tools:
                status = f" ❌ {t['error']}" if t["error"] else ""
                lines.append(
                    f"  · [{_fmt_ts(t['ts'])}] {t['name']}({t['args']}) "
                    f"耗时 {t['seconds']}s → {t['result']}{status}"
                )
        else:
            lines.append("- 最近工具调用：暂无")
        lines.append(
            f"- 系统环境：{platform.system()} {platform.release()}（{platform.machine()}）"
            f" / Shell {shell} / Python {platform.python_version()}"
        )
        lines.append(f"- 工作目录：{xhangge_redact(self._work_dir) or '（未选择）'}")
        lines.append(f"- 当前时间：{_fmt_ts(now)}")
        lines.append(f"- 会话开始：{_fmt_ts(started)}，已用时长 {_fmt_duration(now - started)}")
        return "\n".join(lines)
