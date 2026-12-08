# Author: xhangge
"""五种状态栏技术（每种独立开关）。

1. 时间戳跟踪：给用户消息 / 工具结果加 [时间] 前缀（不进系统提示词，保护 KV Cache）
2. 工具调用计数器：全局记录每个工具被调几次，响应前标注 "Tool call #3 for 'read_file'"
3. TODO 列表管理：直接用 LangChain 内置 TodoListMiddleware（write_todos 外部记忆）
4. 详细错误信息：工具抛异常时给出四层信息（类型/参数 JSON/调用栈/修复建议）
5. 系统状态感知：注入当前时间、工作目录、OS、Shell、Python 版本

说明：时间戳(用户消息侧) 和 系统状态 在"构造消息"时注入（见 builder.xhangge_decorate_user_text），
    这样在一次 Agent 运行的多轮工具调用里前缀保持稳定、不反复击穿缓存；
    工具结果侧的时间戳 / 计数 / 详细错误用 middleware 包裹工具调用实现。
"""

import json
import os
import platform
import sys
import traceback
from datetime import datetime

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage


def xhangge_now_prefix():
    """时间戳前缀，形如 [2025-09-14 10:30:45]。"""
    return f"[{datetime.now():%Y-%m-%d %H:%M:%S}]"


def xhangge_build_system_state(work_dir=None):
    """系统状态文字：当前时间、工作目录、OS、Shell、Python 版本。"""
    shell = os.environ.get("SHELL") or os.environ.get("COMSPEC") or "unknown"
    cwd = work_dir or os.getcwd()
    return (
        "【系统状态感知喵（供你做平台相关决策，不是对话内容）】\n"
        f"- 当前时间：{datetime.now():%Y-%m-%d %H:%M:%S}\n"
        f"- 工作目录：{cwd}\n"
        f"- 操作系统：{platform.system()} {platform.release()}（{platform.machine()}）\n"
        f"- Shell：{shell}\n"
        f"- Python：{platform.python_version()}\n"
        "（macOS 装包优先 brew；Linux 用 apt/yum；Windows 用 PowerShell 喵）"
    )


def _prefix_tool_message(result, prefix):
    """给工具返回的 ToolMessage 文本加前缀；非文本或非 ToolMessage 原样返回。"""
    if isinstance(result, ToolMessage) and isinstance(result.content, str):
        result.content = prefix + result.content
    return result


# ============================================================
# 1. 时间戳（工具结果侧）
# ============================================================
class XhanggeTimestampMiddleware(AgentMiddleware):
    """给每条工具结果加 [时间] 前缀，让 Agent 理解时序关系。"""

    def wrap_tool_call(self, request, handler):
        return _prefix_tool_message(handler(request), f"{xhangge_now_prefix()} ")

    async def awrap_tool_call(self, request, handler):
        return _prefix_tool_message(await handler(request), f"{xhangge_now_prefix()} ")


# ============================================================
# 2. 工具调用计数器
# ============================================================
class XhanggeToolCounterMiddleware(AgentMiddleware):
    """全局记录每个工具被调用的次数，并在结果前标注，触发模型的"成本感知"。"""

    def __init__(self):
        super().__init__()
        self._counts = {}

    def _hint(self, request):
        name = (request.tool_call or {}).get("name", "tool")
        self._counts[name] = self._counts.get(name, 0) + 1
        count = self._counts[name]
        hint = f"[Tool call #{count} for '{name}']"
        if count >= 3:
            hint += "（这个操作已经试了好几次喵，考虑换个思路或放弃它找替代方案）"
        return hint + " "

    def wrap_tool_call(self, request, handler):
        hint = self._hint(request)
        return _prefix_tool_message(handler(request), hint)

    async def awrap_tool_call(self, request, handler):
        hint = self._hint(request)
        return _prefix_tool_message(await handler(request), hint)


# ============================================================
# 4. 详细错误信息（四层）
# ============================================================
_ERROR_HINTS = {
    "FileNotFoundError": "建议：核对路径是否正确、确认工作目录、尝试用绝对路径或先列目录。",
    "PermissionError": "建议：检查文件/目录权限，或换一个有写权限的位置。",
    "TimeoutExpired": "建议：命令太慢被掐断，拆小步骤或提示用户调大超时。",
    "JSONDecodeError": "建议：返回不是合法 JSON，检查输出格式或改用更稳健的解析。",
    "KeyError": "建议：访问了不存在的键，先确认数据结构再取值。",
}


class XhanggeDetailedErrorMiddleware(AgentMiddleware):
    """工具抛异常时，给模型四层信息：类型+描述、完整参数 JSON、调用栈、修复建议。

    让 Agent 从"盲目重试"转为"有针对性地分析解决"。
    """

    def _format_error(self, request, error):
        name = (request.tool_call or {}).get("name", "tool")
        args = (request.tool_call or {}).get("args", {})
        try:
            args_json = json.dumps(args, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            args_json = str(args)
        etype = type(error).__name__
        stack = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        if len(stack) > 1500:
            stack = stack[-1500:]
        hint = _ERROR_HINTS.get(etype, "建议：分析错误原因，换一种参数或方法，不要原样重试。")
        content = (
            f"工具「{name}」执行出错喵：\n"
            f"① 错误类型/描述：{etype}: {error}\n"
            f"② 调用参数：{args_json}\n"
            f"③ 调用栈（末段）：\n{stack}\n"
            f"④ {hint}"
        )
        call_id = (request.tool_call or {}).get("id", "")
        return ToolMessage(content=content, tool_call_id=call_id, name=name, status="error")

    def wrap_tool_call(self, request, handler):
        try:
            return handler(request)
        except Exception as error:
            return self._format_error(request, error)

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except Exception as error:
            return self._format_error(request, error)

