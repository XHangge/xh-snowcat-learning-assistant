# Author: xhangge
"""retry —— 单步失败后的逐级升级策略。

约定：attempt 表示"已经失败了几次"（第一次失败后传 1）。
- 不可重试错误（权限不足、安全拦截等）→ 直接 "human"，重试只会重复撞墙；
- attempt <= max_attempts → 按梯度取 ladder[attempt-1]
  （默认 1→retry，2→switch_tool，3→switch_agent；max_attempts 调大才会走到 split/degrade）；
- attempt >  max_attempts → 关键步骤 "human"，非关键步骤 "degrade"（降级跳过）；
- 关键步骤在梯度上走到 "degrade" 时同样改为 "human"（关键步骤不允许被跳过）。
"""

try:
    from config.xhangge_settings import XHANGGE_STEP_RETRY_LIMIT as _DEFAULT_MAX
except Exception:  # noqa: BLE001 —— 配置读不到时退回 3
    _DEFAULT_MAX = 3

XHANGGE_DEFAULT_LADDER = ("retry", "switch_tool", "switch_agent", "split", "degrade", "human")

# 命中这些关键词的错误视为不可重试
_XHANGGE_FATAL_KEYWORDS = (
    "permission denied", "not permitted", "forbidden", "unauthorized", "access denied",
    "权限", "无权", "拒绝访问", "安全拦截", "安全策略", "blocked by safety", "safety block",
    "用户拒绝", "user rejected",
)


class XhanggeNonRetryableError(Exception):
    """显式标记"不可重试"的错误（例如被安全层拦截）。"""


def xhangge_is_retryable(error):
    """判断错误是否值得重试。支持异常对象或错误字符串。"""
    if error is None:
        return True
    if isinstance(error, (PermissionError, XhanggeNonRetryableError)):
        return False
    if getattr(error, "retryable", True) is False:
        return False
    text = str(error).lower()
    return not any(k in text for k in _XHANGGE_FATAL_KEYWORDS)


class XhanggeRetryPolicy:
    """逐级升级策略：retry → switch_tool → switch_agent → split → degrade → human。"""

    def __init__(self, max_attempts=_DEFAULT_MAX, ladder=XHANGGE_DEFAULT_LADDER):
        try:
            self.max_attempts = max(1, int(max_attempts))
        except (TypeError, ValueError):
            self.max_attempts = 3
        self.ladder = tuple(ladder) or XHANGGE_DEFAULT_LADDER

    def next_action(self, attempt, error=None, critical=True):
        """根据失败次数、错误类型、是否关键步骤给出下一步动作。"""
        if not xhangge_is_retryable(error):
            return "human"
        try:
            attempt = int(attempt)
        except (TypeError, ValueError):
            attempt = 1
        attempt = max(1, attempt)
        if attempt > self.max_attempts:
            return "human" if critical else "degrade"
        action = self.ladder[min(attempt, len(self.ladder)) - 1]
        # 关键步骤不允许降级跳过，梯度走到 degrade 时改为交给人
        if action == "degrade" and critical:
            return "human"
        return action
