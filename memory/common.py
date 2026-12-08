# Author: xhangge
"""记忆系统的公共小工具：常量、时间、相似度、文本规整、轮次切分、稳健的模型 JSON 调用。

本地 qwen2.5:7b 的 JSON 输出经常不规整（多一句废话、少个括号、套代码块），
所以这里所有解析都"拿不到就返回默认值"，绝不往外抛异常。
"""

import hashlib
import json
import logging
import math
import re
import time
from datetime import datetime

xhangge_log = logging.getLogger("xhangge.memory")

# ============================================================
# 记忆系统内部常量（config 里没有的都放这里，不改 config）
# ============================================================
XHANGGE_MEM_TOPIC_SIM_THRESHOLD = 0.55   # 本轮与上轮相似度低于它 → 视为话题切换
XHANGGE_MEM_HALF_LIFE_DAYS = 14          # 时间衰减半衰期（天）
XHANGGE_MEM_RANK_WEIGHTS = (0.6, 0.2, 0.2)  # 相似度 / 时间衰减 / 重要度
XHANGGE_MEM_DUP_THRESHOLD = 0.92         # 轻量整理：同类型且相似度高于它视为重复
XHANGGE_MEM_COMPARE_THRESHOLD = 0.75     # 新事实与旧记忆相似度高于它才交给模型比对
XHANGGE_MEM_MIN_SIM = 0.30               # 检索结果最低相似度（太不相关的不注入）
XHANGGE_MEM_GROUP_THRESHOLD = 0.75       # 深度整理：情景记忆归组的相似度阈值
XHANGGE_MEM_GROUP_MIN = 3                # 深度整理：一组至少几条才提炼
XHANGGE_MEM_ARCHIVE_SEGMENT_TURNS = 4    # 上下文压缩：每段归档几轮
XHANGGE_MEM_GATE_TIMEOUT = 3.0           # 门控 LLM 判断的超时（秒）
XHANGGE_MEM_LESSON_COLLECTION = "xh_mem_lessons"
XHANGGE_MEM_SESSION_PREFIX = "xh_mem_s"
XHANGGE_MEM_TYPES = ("episodic", "semantic", "procedural")
XHANGGE_MEM_TYPE_LABELS = {"episodic": "情景", "semantic": "语义", "procedural": "程序"}
XHANGGE_MEM_MAX_ITEMS_PER_LIST = 12      # 短期记忆每类最多保留几条
XHANGGE_MEM_LIGHT_SCAN_LIMIT = 300       # 轻量整理每次最多扫描几条
XHANGGE_MEM_CONVO_CHAR_LIMIT = 6000      # 交给模型的对话片段最长字数
XHANGGE_MEM_DEEP_PERIODS = {"daily": 86400, "weekly": 7 * 86400}


def xhangge_ts(value=None):
    """把 now() 的返回值统一成秒级时间戳（兼容 float 和 datetime）。"""
    if value is None:
        return time.time()
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return float(value)
    except (TypeError, ValueError):
        return time.time()


def xhangge_cosine(a, b):
    """余弦相似度；任一向量为空或全零时返回 0。"""
    try:
        a = [float(x) for x in a]
        b = [float(x) for x in b]
    except (TypeError, ValueError):
        return 0.0
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def xhangge_norm_text(text):
    """规整文本用于去重比较：去空白、去常见标点、转小写。"""
    text = str(text or "").strip().lower()
    return re.sub(r"[\s，。,.！!？?；;：:、\"'“”‘’（）()\[\]【】]+", "", text)


def xhangge_hash(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def xhangge_clamp(value, low=0.0, high=1.0, default=0.5):
    """把数值夹到 [low, high]；非数字给默认值（模型常把置信度写成字符串）。"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(value):
        return default
    return max(low, min(high, value))


def xhangge_as_list(value):
    """模型可能把列表写成单个对象/字符串/None，统一成列表。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (dict, str)):
        return [value]
    return []


def xhangge_message_key(msg, position):
    """消息的稳定标识：优先用数据库 id，没有时退回会话内序号（消息只追加，序号稳定）。"""
    msg_id = msg.get("id") if isinstance(msg, dict) else None
    return str(msg_id) if msg_id is not None else f"m{position}"


def xhangge_split_turns(messages):
    """把消息列表切成"轮"：一轮 = 一条用户消息 + 其后的助手消息。

    返回 [{"index": 1, "items": [(序号, 消息), ...]}, ...]；序号从 1 开始。
    system 消息跳过；第一条用户消息之前的助手消息并入第一轮。
    """
    turns = []
    leading = []
    for position, msg in enumerate(messages or [], start=1):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system":
            continue
        if role == "user":
            turns.append({"index": len(turns) + 1, "items": leading + [(position, msg)]})
            leading = []
        elif turns:
            turns[-1]["items"].append((position, msg))
        else:
            leading.append((position, msg))
    return turns


def xhangge_turn_user(turn):
    """取一轮里的用户消息 (序号, 消息)；没有返回 (None, None)。"""
    for position, msg in turn.get("items", []):
        if msg.get("role") == "user":
            return position, msg
    return None, None


def xhangge_turns_text(turns, limit=XHANGGE_MEM_CONVO_CHAR_LIMIT):
    """把若干轮拼成给模型看的对话文本（超长时保留结尾）。"""
    lines = []
    for turn in turns:
        for position, msg in turn["items"]:
            who = "用户" if msg.get("role") == "user" else "雪花喵"
            lines.append(f"[{xhangge_message_key(msg, position)}] {who}：{msg.get('content', '')}")
    text = "\n".join(lines)
    return text[-limit:] if len(text) > limit else text


def xhangge_extract_json(text):
    """稳健 JSON 解析：优先复用 agent_runtime 的实现，失败再做一次宽松尝试。"""
    if not text:
        return None
    text = re.sub(r"<think>.+?</think>", "", str(text), flags=re.S).strip()
    try:
        from agent_runtime.llm import _xhangge_extract_json

        data = _xhangge_extract_json(text)
        if data is not None:
            return data
    except Exception:
        pass
    # 宽松兜底：修中文引号、尾逗号后再试一次
    try:
        fixed = text.replace("“", '"').replace("”", '"')
        fixed = re.sub(r",\s*([}\]])", r"\1", fixed)
        starts = [i for i in (fixed.find("{"), fixed.find("[")) if i != -1]
        if not starts:
            return None
        end = max(fixed.rfind("}"), fixed.rfind("]"))
        return json.loads(fixed[min(starts):end + 1])
    except Exception:
        return None


def xhangge_invoke_text(llm, prompt, system=None):
    """同步调一次模型，返回纯文本（去掉 <think>）；失败返回空串。"""
    if llm is None:
        return ""
    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        messages = []
        if system:
            messages.append(SystemMessage(content=system))
        messages.append(HumanMessage(content=prompt))
        reply = llm.invoke(messages)
        text = getattr(reply, "content", reply)
        if not isinstance(text, str):
            text = str(text)
        return re.sub(r"<think>.+?</think>", "", text, flags=re.S).strip()
    except Exception as error:
        xhangge_log.warning("记忆模型调用失败喵：%s", error)
        return ""


def xhangge_invoke_json(llm, prompt, default=None, system=None, retries=1):
    """调模型并解析 JSON；解析失败带纠错提示重试，仍失败返回 default。"""
    attempt = prompt
    for _ in range(retries + 1):
        data = xhangge_extract_json(xhangge_invoke_text(llm, attempt, system=system))
        if data is not None:
            return data
        attempt = prompt + "\n\n（上一次回复不是合法 JSON。只输出 JSON，不要任何解释。）"
    return default


def xhangge_secure_file(path):
    """把文件（及 SQLite 的 -wal/-shm 伴生文件）权限收紧到 600；失败静默。"""
    import os

    for suffix in ("", "-wal", "-shm"):
        try:
            target = f"{path}{suffix}"
            if os.path.exists(target):
                os.chmod(target, 0o600)
        except OSError:
            pass
