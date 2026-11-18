# Author: xhangge
"""agent_safety —— Agent max 档多 agent 并发执行的安全机制。

模块分工：
- _db.py           SQLite 访问层（WAL、每线程独立连接、统一建表、事件表）
- lease.py         租约 + 递增执行代次（fencing）+ 动态心跳 + 疑似断连检测
- idempotency.py   检查点之外的有副作用操作幂等执行（pending/done/failed + verify/问人）
- retry.py         逐级升级的重试策略
- workspace.py     git worktree 工作区隔离
- file_lock.py     乐观锁 + 热点文件短租期锁
- integrator.py    按依赖顺序合并分支 + 验收（单集成者）
- coordinator.py   统一门面 XhanggeSafetyCoordinator
"""
import logging

# 库代码不配置日志输出，交给应用层；避免未配置时警告直接打到 stderr
logging.getLogger("agent_safety").addHandler(logging.NullHandler())

from .coordinator import XhanggeSafetyCoordinator
from .file_lock import XhanggeFileLockManager
from .idempotency import XhanggeSafetyError, XhanggeUncertainOpError, xhangge_op_id
from .integrator import XhanggeIntegrator
from .lease import XhanggeHeartbeatHandle, XhanggeLease, xhangge_heartbeat_interval
from .retry import XhanggeNonRetryableError, XhanggeRetryPolicy, xhangge_is_retryable
from .workspace import XhanggeGitResult, XhanggeWorkspaceManager

__all__ = [
    "XhanggeSafetyCoordinator",
    "XhanggeLease",
    "XhanggeHeartbeatHandle",
    "xhangge_heartbeat_interval",
    "XhanggeRetryPolicy",
    "XhanggeNonRetryableError",
    "xhangge_is_retryable",
    "XhanggeWorkspaceManager",
    "XhanggeGitResult",
    "XhanggeFileLockManager",
    "XhanggeIntegrator",
    "xhangge_op_id",
    "XhanggeSafetyError",
    "XhanggeUncertainOpError",
]
