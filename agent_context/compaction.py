# Author: xhangge
"""五层上下文压缩（参照 Claude Code 的做法，每层独立开关）。

1. 工具结果预算控制：大体积工具输出转存磁盘，模型只看摘要预览（决策一旦做出就冻结，保证缓存一致）
2. 噪声直接删除：低价值旧工具结果直接清除（用内置 ContextEditingMiddleware/ClearToolUsesEdit）
3. API 层微压缩：服务端上下文编辑——本项目模型栈（Ollama / OpenAI 兼容）不支持，默认关闭、预留开关
4. 归档式摘要：逐步结构化摘要，保留对话逻辑脉络（内置 SummarizationMiddleware，较温和阈值）
5. 全量压缩：LLM 驱动的完整压缩，最后手段，带连续失败熔断器

说明：第 4/5 层都落在 LangChain 的 SummarizationMiddleware 上，用不同触发阈值区分"归档/全量"，
    并用熔断器保证连续失败后自动停手，避免反复烧 token。
"""

import os
from pathlib import Path

from langchain.agents.middleware import (
    AgentMiddleware,
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    SummarizationMiddleware,
)
from langchain_core.messages import ToolMessage

from config import xhangge_settings as xhangge_config


# ============================================================
# 1. 工具结果预算控制（转存磁盘 + 摘要预览）
# ============================================================
class XhanggeToolResultBudgetMiddleware(AgentMiddleware):
    """单条工具结果超过预算就转存磁盘，模型只看头尾预览 + 文件路径。

    冻结原则：转存后返回的预览是最终形态，后续不再变动，保证 KV Cache 一致。
    """

    def __init__(self, work_dir=None, budget=None):
        super().__init__()
        self.budget = budget or xhangge_config.XHANGGE_TOOL_RESULT_BUDGET
        base = Path(work_dir) if work_dir else Path(xhangge_config.XHANGGE_DATA_DIR)
        self.spill_dir = base / ".snowcat_context"

    def wrap_tool_call(self, request, handler):
        return self._maybe_spill(request, handler(request))

    async def awrap_tool_call(self, request, handler):
        return self._maybe_spill(request, await handler(request))

    def _maybe_spill(self, request, result):
        if not isinstance(result, ToolMessage) or not isinstance(result.content, str):
            return result
        content = result.content
        if len(content) <= self.budget:
            return result
        try:
            self.spill_dir.mkdir(parents=True, exist_ok=True)
            name = (request.tool_call or {}).get("name", "tool")
            call_id = (request.tool_call or {}).get("id", "x")
            path = self.spill_dir / f"{name}_{call_id}.txt"
            path.write_text(content, encoding="utf-8")
            head = content[: self.budget // 2]
            tail = content[-self.budget // 2:]
            result.content = (
                f"（工具输出较大，共 {len(content)} 字，已转存到 {path}，"
                f"需要完整内容请用读文件工具查看。以下为预览）\n"
                f"{head}\n…（中间省略）…\n{tail}"
            )
        except OSError:
            # 转存失败就直接截断，别让它撑爆上下文
            result.content = content[: self.budget] + "\n…（输出过大已截断）"
        return result


# ============================================================
# 4/5. 归档摘要 / 全量压缩（带熔断器）
# ============================================================
class XhanggeGuardedSummarization(SummarizationMiddleware):
    """给内置摘要加熔断器：连续失败达到阈值就停手，不再反复触发。"""

    def __init__(self, *args, breaker=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._fail = 0
        self._breaker = breaker or xhangge_config.XHANGGE_COMPACTION_CIRCUIT_BREAKER
        self._tripped = False

    def before_model(self, state, runtime):
        return self._guard(lambda: super(XhanggeGuardedSummarization, self).before_model(state, runtime))

    async def abefore_model(self, state, runtime):
        if self._tripped:
            return None
        try:
            out = await super().abefore_model(state, runtime)
            self._fail = 0
            return out
        except Exception:
            self._fail += 1
            if self._fail >= self._breaker:
                self._tripped = True
            return None

    def _guard(self, call):
        if self._tripped:
            return None  # 熔断后直接放行，不再尝试压缩
        try:
            out = call()
            self._fail = 0
            return out
        except Exception:
            self._fail += 1
            if self._fail >= self._breaker:
                self._tripped = True
            return None


def build_compaction_middlewares(settings, model, work_dir=None):
    """按 agent_compaction 开关组装压缩 middleware 列表。

    参数：
        settings —— 完整设置字典（取 agent_compaction 开关）
        model    —— 给摘要用的 ChatModel（已在界面线程造好）
        work_dir —— 工作目录（预算控制的磁盘转存位置）
    """
    flags = settings.get("agent_compaction", {}) or {}
    middlewares = []

    # 层 1：工具结果预算控制
    if flags.get("tool_result_budget", True):
        middlewares.append(XhanggeToolResultBudgetMiddleware(work_dir=work_dir))

    # 层 2 + 3：噪声删除（本地上下文编辑）/ API 层（预留）
    # 两者都走 ContextEditingMiddleware：层2 清理旧工具结果为占位；
    # 层3（api_layer）在本项目模型栈不被服务端支持，这里仍用本地等效实现，默认关。
    if flags.get("noise_deletion", True) or flags.get("api_layer", False):
        clear_inputs = bool(flags.get("api_layer", False))
        try:
            middlewares.append(
                ContextEditingMiddleware(
                    edits=[ClearToolUsesEdit(
                        trigger=100000, keep=3, clear_tool_inputs=clear_inputs,
                        placeholder="[旧工具结果已清理，节省上下文喵]",
                    )],
                )
            )
        except Exception:
            pass

    # 层 4 / 5：归档摘要 / 全量压缩（同一机制，不同触发点，带熔断）
    # 用绝对 token 阈值触发：本项目模型（Ollama/OpenAI 兼容）不暴露 profile，
    # 不能用 fraction 比例阈值，否则 SummarizationMiddleware 构造即报错。
    archival = flags.get("archival_summary", True)
    full = flags.get("full_compression", True)
    if model is not None and (archival or full):
        if archival:
            trigger, keep = ("tokens", 12000), ("messages", 20)
        else:
            trigger, keep = ("tokens", 24000), ("messages", 10)
        try:
            middlewares.append(
                XhanggeGuardedSummarization(model=model, trigger=trigger, keep=keep)
            )
        except Exception:
            pass

    return middlewares
