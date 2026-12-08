# Author: xhangge
"""检索门控：每条提问先判断"要不要查记忆"。

规则优先（零成本）：
- 提到过去/上次/之前/记得/我叫/我的/继续/刚才，或在问个人信息 → 检索；
- 寒暄、纯计算、极短的话 → 跳过；
拿不准时再问模型（超时 <= 3 秒），模型失败或超时一律视为"要检索"（宁可多查不可漏查）。
"""

import re
import threading

from memory.common import XHANGGE_MEM_GATE_TIMEOUT, xhangge_invoke_text

_XHANGGE_RECALL_WORDS = (
    "过去", "上次", "上回", "之前", "以前", "记得", "记不记得", "我叫", "我的", "继续", "刚才",
    "刚刚", "前面", "接着", "我们聊过", "说过", "提过", "还记得", "你知道我", "关于我", "我是谁",
    "老样子", "照旧", "跟上次", "我喜欢", "我习惯",
)
_XHANGGE_PERSONAL_RE = re.compile(
    r"我(?:的)?(?:名字|生日|年龄|学校|专业|年级|手机|电话|邮箱|家乡|城市|目标|进度|计划|偏好)"
    r"|我(?:多大|几岁|叫什么|在哪)|叫什么名字")
_XHANGGE_GREETINGS = {
    "你好", "您好", "hi", "hello", "hey", "嗨", "在吗", "在不在", "谢谢", "多谢", "感谢", "早上好",
    "中午好", "晚上好", "早安", "晚安", "拜拜", "再见", "好的", "好", "嗯", "嗯嗯", "ok", "okay",
    "哈哈", "哈哈哈", "收到", "明白", "懂了", "谢谢你", "辛苦了", "你好呀", "喵",
}
_XHANGGE_CALC_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:计算|算一下|算算|算)?\s*[\d\s.+\-*/×÷()（）^%=]+"
    r"(?:等于多少|等于几|是多少|得多少|=)?\s*[?？]?$")
_XHANGGE_STRIP_RE = re.compile(r"[\s,，。.！!？?~～、喵呀啊呢吧哦]+")

_XHANGGE_GATE_PROMPT = """判断回答下面这个问题时，是否需要查阅"与该用户过去对话的记忆"（如用户的个人信息、之前的学习进度、偏好、聊过的内容）。
只回答一个字：是 或 否。

问题：{query}
"""


def xhangge_gate_rule(query):
    """规则判断：True=检索，False=跳过，None=拿不准。"""
    text = str(query or "").strip()
    if not text:
        return False
    if any(word in text for word in _XHANGGE_RECALL_WORDS) or _XHANGGE_PERSONAL_RE.search(text):
        return True
    core = _XHANGGE_STRIP_RE.sub("", text).lower()
    if not core or core in _XHANGGE_GREETINGS:
        return False
    if _XHANGGE_CALC_RE.match(text):
        return False
    if len(core) <= 3:
        return False
    return None


def xhangge_gate_llm(llm, query, timeout=XHANGGE_MEM_GATE_TIMEOUT):
    """模型判断（在守护线程里跑，超时即返回 True）。"""
    if llm is None:
        return True
    box = {}

    def run():
        box["text"] = xhangge_invoke_text(llm, _XHANGGE_GATE_PROMPT.format(query=query))

    worker = threading.Thread(target=run, name="xh-mem-gate", daemon=True)
    worker.start()
    worker.join(timeout)
    text = box.get("text")
    if worker.is_alive() or not text:
        return True
    head = text.strip()[:6]
    if "否" in head or "不需要" in head or head.lower().startswith("no"):
        return False
    return True


def xhangge_should_retrieve(query, llm_factory=None, timeout=XHANGGE_MEM_GATE_TIMEOUT):
    """完整门控：规则 → （拿不准时）模型。llm_factory() 返回模型或抛错。"""
    decision = xhangge_gate_rule(query)
    if decision is not None:
        return decision
    try:
        llm = llm_factory() if llm_factory else None
    except Exception:
        return True
    return xhangge_gate_llm(llm, query, timeout=timeout)
