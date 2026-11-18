# Author: xhangge
"""reflection：评估器 + 经验教训。

- xhangge_evaluate_step：能程序检查的先程序检查（空输出 / JSON / 字数 / 跑测试），
  检查不了的再用 reviewer 规格让模型按评分标准打分；
- xhangge_record_failure_lesson：同步记录失败教训（模板生成，不跑模型，可在任何地方调用）；
- xhangge_summarize_lesson：有事件循环时用模型总结出更好的教训再存；
- xhangge_lessons_context：检索以往教训，拼成提示词片段。

所有函数失败都降级，绝不把主流程拖崩。
"""

import asyncio
import json
import re

from agent_runtime.llm import xhangge_call_llm_json

_XHANGGE_REVIEWER_FALLBACK = (
    "你是雪花喵团队里严格但友善的评审员。你按评分标准客观打分，"
    "指出具体问题并给出可执行的修改意见。只输出 JSON。"
)

# 测试命令识别：常见的编译/测试命令开头
_XHANGGE_TEST_CMD_RE = re.compile(
    r"^(python3?|pytest|go|javac|java|node|npm|npx|cargo|make|mvn|gradle|g\+\+|gcc|"
    r"clang\+?\+?|dotnet|ruby|php|bash|sh)\b")


def _xhangge_result(passed, score, feedback, method):
    try:
        score = int(round(float(score)))
    except (TypeError, ValueError):
        score = 6 if passed else 3
    return {"passed": bool(passed), "score": max(0, min(10, score)),
            "feedback": str(feedback or ""), "method": method}


# ============================================================
# 程序检查
# ============================================================
def xhangge_check_json(text):
    """产出是否为合法 JSON（允许包在 ```json 代码块里）。返回 (ok, 说明)。"""
    body = (text or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.+?)\s*```", body, re.S)
    if fenced:
        body = fenced.group(1)
    try:
        json.loads(body)
        return True, "JSON 格式正确"
    except ValueError as exc:
        return False, f"产出不是合法 JSON 喵：{exc}"


def xhangge_word_range(spec):
    """从步骤说明/预期产出里提取字数要求，返回 (下限, 上限) 或 None。"""
    spec = spec or ""
    m = re.search(r"(\d+)\s*(?:-|~|～|到|至)\s*(\d+)\s*个?字", spec)
    if m:
        lo, hi = sorted((int(m.group(1)), int(m.group(2))))
        return lo, hi
    m = re.search(r"(?:不少于|至少|不低于|最少|超过)\s*(\d+)\s*个?字", spec)
    if m:
        return int(m.group(1)), None
    m = re.search(r"(?:不超过|不多于|最多|少于|控制在)\s*(\d+)\s*个?字", spec)
    if m:
        return 0, int(m.group(1))
    m = re.search(r"(\d+)\s*个?字以内", spec)
    if m:
        return 0, int(m.group(1))
    m = re.search(r"(\d+)\s*个?字以上", spec)
    if m:
        return int(m.group(1)), None
    m = re.search(r"(\d+)\s*个?字左右", spec)
    if m:
        n = int(m.group(1))
        return int(n * 0.7), int(n * 1.3)
    return None


def xhangge_count_chars(text):
    """字数：去掉空白后的字符数。"""
    return len(re.sub(r"\s", "", text or ""))


def _xhangge_needs_test(ctx, step):
    if not (step.agent == "coding" or getattr(ctx, "domain", "") == "coding"):
        return False
    spec = f"{step.expected_output}\n{step.description}"
    return "xhangge_run_command" in (step.tools or []) or bool(
        re.search(r"测试|编译|\btest", spec, re.I))


def _xhangge_find_test_command(ctx, step, output):
    """找一条合适的测试命令：ctx.extra["test_command"] → 说明里的 `命令` → 产出里的"测试命令："。"""
    cmd = (getattr(ctx, "extra", None) or {}).get("test_command")
    if isinstance(cmd, str) and cmd.strip():
        return cmd.strip()
    for source in (step.expected_output, step.description, output):
        for span in re.findall(r"`([^`\n]+)`", source or ""):
            if _XHANGGE_TEST_CMD_RE.match(span.strip()):
                return span.strip()
    m = re.search(r"(?:测试命令|运行命令|运行方式|自测命令)[:：]\s*`?([^`\n]+)`?", output or "")
    if m and _XHANGGE_TEST_CMD_RE.match(m.group(1).strip()):
        return m.group(1).strip()
    return None


async def _xhangge_run_tests(ctx, step, output):
    """经用户确认后用 xhangge_run_command 跑测试。返回 (ok, 输出) 或 None（没跑）。"""
    factory = getattr(ctx, "tools_factory", None)
    if factory is None:
        return None
    cmd = _xhangge_find_test_command(ctx, step, output)
    if not cmd:
        return None
    if not await ctx.ask("运行测试检验产出喵", cmd,
                         f"评估步骤「{step.description[:60]}」需要跑一下测试"):
        return None
    try:
        tools = factory(getattr(ctx, "domain", "coding"), tool_names=["xhangge_run_command"]) or []
    except Exception:
        return None
    tool = next((t for t in tools if getattr(t, "name", "") == "xhangge_run_command"), None)
    if tool is None:
        return None
    try:
        if hasattr(tool, "ainvoke"):
            res = await tool.ainvoke({"command": cmd})
        else:
            res = await asyncio.to_thread(tool.invoke, {"command": cmd})
    except Exception as exc:
        return False, f"测试命令执行出错：{type(exc).__name__}: {exc}"
    text = str(getattr(res, "content", res) or "")
    m = re.search(r"退出码\s*(-?\d+)", text)
    if m:
        return int(m.group(1)) == 0, text
    if re.search(r"被安全黑名单拦下|超时被掐断|启动失败|没选项目目录", text):
        return None
    return None


async def xhangge_program_check(ctx, step, output):
    """程序检查；能下结论就返回结果 dict，否则返回 None（交给模型评估）。"""
    text = output or ""
    if not text.strip():
        return _xhangge_result(False, 0, "产出是空的喵，请完整地完成这一步。", "program")
    spec = f"{step.description}\n{step.expected_output}"
    notes = []
    if re.search(r"json", spec, re.I):
        ok, msg = xhangge_check_json(text)
        if not ok:
            return _xhangge_result(False, 2, msg + "。请只输出合法 JSON。", "program")
        notes.append(msg)
    rng = xhangge_word_range(spec)
    if rng:
        lo, hi = rng
        n = xhangge_count_chars(text)
        if n < lo or (hi is not None and n > hi):
            want = f"{lo}-{hi}" if hi is not None else f"至少 {lo}"
            return _xhangge_result(False, 3, f"字数是 {n}，不符合要求的 {want} 字喵，请调整篇幅。",
                                   "program")
        notes.append(f"字数 {n} 符合要求")
    if _xhangge_needs_test(ctx, step):
        res = await _xhangge_run_tests(ctx, step, text)
        if res is not None:
            ok, out = res
            if not ok:
                return _xhangge_result(False, 4, f"测试没通过喵：{out[:600]}", "program")
            notes.append("测试通过")
    if notes:
        return _xhangge_result(True, 8, "；".join(notes), "program")
    return None


# ============================================================
# 评估入口
# ============================================================
def _xhangge_reviewer_system(ctx):
    try:
        from agent_runtime.planning import xhangge_agent_spec
        spec = xhangge_agent_spec(ctx, "reviewer")
        prompt = getattr(spec, "system_prompt", "") if spec is not None else ""
        if isinstance(prompt, str) and prompt.strip():
            return prompt + "\n\n本次只输出 JSON。"
    except Exception:
        pass
    return _XHANGGE_REVIEWER_FALLBACK


async def _xhangge_llm_check(ctx, step, output):
    prompt = (
        "【任务：评估】\n"
        f"总目标：{getattr(ctx, 'goal', '')}\n"
        f"这一步要做：{step.description}\n"
        f"预期产出：{step.expected_output or '（未说明）'}\n"
        f"实际产出：\n{(output or '')[:4000]}\n\n"
        "评分标准（总分 0-10，>= 6 分为通过）：\n"
        "- 切题（0-4）：是否完成了这一步要做的事、没有跑题；\n"
        "- 完整（0-3）：预期产出的要素是否齐全；\n"
        "- 准确规范（0-3）：事实/代码/格式是否正确。\n"
        '输出：{"score": 整数, "passed": true/false, "feedback": "不通过时给出具体可执行的修改意见"}'
    )
    data = await xhangge_call_llm_json(ctx, "evaluator", prompt,
                                       system=_xhangge_reviewer_system(ctx), default=None)
    if not isinstance(data, dict):
        return _xhangge_result(True, 6, "评估器没给出有效结论，默认通过喵", "llm")
    score = data.get("score", 6)
    try:
        score_num = float(score)
    except (TypeError, ValueError):
        score_num = 6.0
    if "passed" in data:
        from agent_runtime.planning import xhangge_truthy
        passed = xhangge_truthy(data.get("passed"), score_num >= 6)
    else:
        passed = score_num >= 6
    return _xhangge_result(passed, score_num, data.get("feedback", ""), "llm")


async def xhangge_evaluate_step(ctx, step, output):
    """评估一步的产出，返回 {"passed","score","feedback","method"}，并记 evaluation 事件。"""
    try:
        result = await xhangge_program_check(ctx, step, output)
        if result is None:
            result = await _xhangge_llm_check(ctx, step, output)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        result = _xhangge_result(True, 6, f"评估出错，默认放行喵：{type(exc).__name__}", "program")
    try:
        ctx.event("evaluation", step_id=step.step_id, passed=result["passed"],
                  score=result["score"], method=result["method"],
                  feedback=result["feedback"][:500])
    except Exception:
        pass
    return result


# ============================================================
# 经验教训
# ============================================================
def _xhangge_memory_service():
    try:
        from agent_runtime.planning import xhangge_import
        mod = xhangge_import("memory.service")
        return mod.xhangge_get_memory_service() if mod is not None else None
    except Exception:
        return None


def _xhangge_template_lesson(ctx, scene, error, fix=""):
    domain = getattr(ctx, "domain", "general") or "general"
    return {
        "scene": str(scene or "")[:200],
        "error": str(error or "")[:300],
        "fix": str(fix or "").strip()[:300] or
        "先确认输入和工具是否可用；失败后换工具/换方法，或把任务拆成更小的步骤再做",
        "scope": f"{domain} 领域的类似任务",
    }


def _xhangge_store_lesson(ctx, lesson):
    """存一条教训（同一次运行里相同的场景+错误只存一次）。"""
    extra = getattr(ctx, "extra", None)
    key = (lesson["scene"], lesson["error"][:120])
    if isinstance(extra, dict):
        seen = extra.setdefault("_xh_lesson_keys", set())
        if key in seen:
            return False
        seen.add(key)
    stored = False
    svc = _xhangge_memory_service()
    if svc is not None:
        try:
            svc.add_lesson(lesson["scene"], lesson["error"], lesson["fix"],
                           scope=lesson["scope"], domain=getattr(ctx, "domain", "general") or "general")
            stored = True
        except Exception:
            stored = False
    try:
        ctx.event("lesson", stored=stored, **lesson)
    except Exception:
        pass
    return stored


def xhangge_record_failure_lesson(ctx, scene, error, fix=""):
    """同步记录失败教训（场景/错误/正确做法/适用范围）。不调用模型，任何档位、任何上下文都能调。"""
    try:
        _xhangge_store_lesson(ctx, _xhangge_template_lesson(ctx, scene, error, fix))
    except Exception:
        pass


async def xhangge_summarize_lesson(ctx, scene, error):
    """有事件循环时：用模型把失败总结成更好的教训再存，返回教训 dict（失败用模板）。"""
    lesson = _xhangge_template_lesson(ctx, scene, error)
    try:
        prompt = (
            "【任务：总结教训】\n"
            f"场景：{scene}\n错误：{str(error)[:800]}\n"
            "请把这次失败总结成一条可复用的经验教训。"
            '输出：{"scene": "什么场景", "error": "犯了什么错", "fix": "正确做法", "scope": "适用范围"}'
        )
        data = await xhangge_call_llm_json(ctx, "lesson", prompt, default=None)
        if isinstance(data, dict):
            for k in ("scene", "error", "fix", "scope"):
                if str(data.get(k) or "").strip():
                    lesson[k] = str(data[k]).strip()[:300]
    except asyncio.CancelledError:
        raise
    except Exception:
        pass
    try:
        _xhangge_store_lesson(ctx, lesson)
    except Exception:
        pass
    return lesson


def xhangge_lessons_context(ctx, task):
    """检索与任务相关的以往教训，拼成"【以往的经验教训】..."；没有或失败返回空串。"""
    try:
        svc = _xhangge_memory_service()
        if svc is None:
            return ""
        items = svc.search_lessons(task, k=3, domain=getattr(ctx, "domain", None)) or []
        lines = []
        for item in items:
            if isinstance(item, dict):
                item = "；".join(f"{k}：{v}" for k, v in item.items() if v)
            text = str(item).strip()
            if text:
                lines.append(f"{len(lines) + 1}. {text}")
        if not lines:
            return ""
        return "【以往的经验教训】\n" + "\n".join(lines) + "\n（规划和执行时请避开这些坑喵）"
    except Exception:
        return ""
