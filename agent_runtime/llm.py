# Author: xhangge
"""统一的模型调用：并发闸门、JSON 结构化输出解析、原生推理内容采集、轨迹记录。

路由器、规划器、重规划器、评估器、汇总等"非流式"的模型调用都走这里。
"""

import json
import re
import time


def _xhangge_extract_json(text):
    """从模型回复里取出第一个 JSON 对象/数组（兼容 ```json 代码块与前后废话）。"""
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fenced:
        text = fenced.group(1)
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        if start == -1:
            continue
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except ValueError:
                        break
    return None


def _xhangge_reasoning_of(message):
    """取出模型原生推理内容（如 deepseek-r1 的 reasoning_content）；没有则空串。"""
    extra = getattr(message, "additional_kwargs", None) or {}
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = extra.get(key)
        if isinstance(value, str) and value.strip():
            return value
    content = getattr(message, "content", "")
    if isinstance(content, str):
        m = re.search(r"<think>(.+?)</think>", content, re.S)
        if m:
            return m.group(1).strip()
    return ""


def _xhangge_strip_think(text):
    return re.sub(r"<think>.+?</think>", "", text or "", flags=re.S).strip()


async def xhangge_call_llm(ctx, purpose, prompt, *, system=None, temperature=0):
    """调一次模型（非流式），返回文本。purpose 用于轨迹标注：router/planner/evaluator/..."""
    from langchain_core.messages import HumanMessage, SystemMessage

    llm = ctx.llm_factory(temperature=temperature, streaming=False)
    messages = []
    if system:
        messages.append(SystemMessage(content=system))
    messages.append(HumanMessage(content=prompt))
    started = time.time()

    async def invoke():
        return await llm.ainvoke(messages)

    if ctx.llm_semaphore is not None:
        async with ctx.llm_semaphore:
            reply = await invoke()
    else:
        reply = await invoke()

    text = getattr(reply, "content", "") or ""
    if not isinstance(text, str):
        text = str(text)
    reasoning = _xhangge_reasoning_of(reply)
    if reasoning:
        ctx.event("reasoning", purpose=purpose, text=reasoning[:8000])
    ctx.event("llm_call", purpose=purpose, prompt_preview=prompt[:400],
              output_preview=_xhangge_strip_think(text)[:800],
              seconds=round(time.time() - started, 2))
    return _xhangge_strip_think(text)


async def xhangge_call_llm_json(ctx, purpose, prompt, *, system=None, default=None,
                                retries=1):
    """调模型并解析 JSON；解析失败会带着纠错提示重试 retries 次，仍失败返回 default。"""
    attempt_prompt = prompt
    for _ in range(retries + 1):
        text = await xhangge_call_llm(ctx, purpose, attempt_prompt, system=system)
        data = _xhangge_extract_json(text)
        if data is not None:
            return data
        attempt_prompt = (
            prompt + "\n\n（上一次回复不是合法 JSON。只输出 JSON，不要任何解释或代码块标记。）"
        )
    ctx.event("error", where=purpose, message="JSON 解析失败，使用默认值")
    return default
