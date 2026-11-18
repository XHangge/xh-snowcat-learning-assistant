# Author: xhangge
"""coordinator —— agent_safety 的统一门面，供 max 档多 agent 并发执行使用。

典型用法（每个并发步骤）：
    lease = coord.acquire(task_id, step_id, expected_seconds=120)
    if lease is None: 别人正在跑，等待或跳过
    hb = coord.start_heartbeat(lease, on_lost=lambda why: 暂停并上报)
    state = coord.load_checkpoint(task_id, step_id) if lease.takeover else None
    ... coord.run_idempotent(task_id, step_id, xhangge_op_id(tool, args, step_id), fn) ...
    coord.save_checkpoint(lease, {...})
    ok = coord.commit_result(lease, result)   # False 表示自己已是旧代次，结果作废
    hb.stop(); coord.release(lease)
"""
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from ._db import XhanggeSafetyDB, xhangge_default_db_path, xhangge_loads
from .file_lock import XhanggeFileLockManager
from .idempotency import XhanggeIdempotencyStore, XhanggeSafetyError
from .lease import XhanggeHeartbeatHandle, XhanggeLeaseManager
from .retry import XhanggeRetryPolicy

_log = logging.getLogger("agent_safety")


class XhanggeSafetyCoordinator:
    """租约 / 心跳 / fencing 提交 / 检查点 / 幂等 / 重试策略 / 事件轨迹 的统一入口。"""

    def __init__(self, db_path=None, owner_prefix="snowcat", now=None, retry_policy=None):
        self.db_path = Path(db_path) if db_path else xhangge_default_db_path()
        self.now = now or time.time
        self.owner_prefix = owner_prefix or "snowcat"
        try:
            self.db = XhanggeSafetyDB(self.db_path, now=self.now)
        except (sqlite3.Error, OSError) as exc:
            # 库都打不开时安全层无法提供保证，抛出明确异常让调用方退回串行
            raise XhanggeSafetyError(f"安全库无法打开: {self.db_path}: {exc}") from exc
        self._leases = XhanggeLeaseManager(self.db)
        self._ops = XhanggeIdempotencyStore(self.db)
        self.retry_policy = retry_policy or XhanggeRetryPolicy()
        self.file_locks = XhanggeFileLockManager(self.db_path, now=self.now, db=self.db)

    def new_owner(self):
        """生成全局唯一 owner：前缀-进程-线程-随机串。"""
        return f"{self.owner_prefix}-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"

    # ---------------- 租约 ----------------
    def acquire(self, task_id, step_id, expected_seconds, owner=None):
        """获取租约，返回 XhanggeLease 或 None（被他人持有且未过期）。"""
        return self._leases.acquire(str(task_id), str(step_id), owner or self.new_owner(),
                                    expected_seconds)

    def heartbeat(self, lease):
        """手动续租一次，返回是否成功。"""
        return self._leases.heartbeat(lease)

    def start_heartbeat(self, lease, on_lost=None, interval=None):
        """启动后台心跳线程，返回句柄（stop()/is_alive()/failures/lost）。

        interval 默认取 lease.interval；连续 2 次失败回调 on_lost('suspect') 后停止。
        """
        return XhanggeHeartbeatHandle(self._leases, lease, on_lost, interval).start()

    def release(self, lease):
        return self._leases.release(lease)

    # ---------------- fencing 提交 / 检查点 ----------------
    def commit_result(self, lease, result):
        """只接受当前 generation 的提交；旧代次返回 False。"""
        return self._leases.commit_result(lease, result)

    def get_result(self, task_id, step_id):
        """返回 (generation, result) 或 None。"""
        return self._leases.get_result(str(task_id), str(step_id))

    def save_checkpoint(self, lease, state):
        return self._leases.save_checkpoint(lease, state)

    def load_checkpoint(self, task_id, step_id):
        return self._leases.load_checkpoint(str(task_id), str(step_id))

    # ---------------- 幂等 ----------------
    def run_idempotent(self, task_id, step_id, op_id, fn, verify=None, ask_human=None):
        """见 XhanggeIdempotencyStore.run_idempotent。"""
        return self._ops.run_idempotent(str(task_id), str(step_id), op_id, fn,
                                        verify=verify, ask_human=ask_human)

    # ---------------- 事件轨迹 ----------------
    def events(self, task_id):
        """某任务的全部安全事件（按发生顺序），供执行轨迹展示。"""
        try:
            rows = self.db.query(
                "SELECT id, task_id, step_id, kind, owner, generation, detail_json, ts"
                " FROM events WHERE task_id=? ORDER BY id", (str(task_id),))
        except sqlite3.Error as exc:
            _log.warning("读取事件失败 %s: %s", task_id, exc)
            return []
        return [{"id": r["id"], "task_id": r["task_id"], "step_id": r["step_id"],
                 "kind": r["kind"], "owner": r["owner"], "generation": r["generation"],
                 "detail": xhangge_loads(r["detail_json"]), "ts": r["ts"]} for r in rows]

    def close(self):
        """关闭所有数据库连接（心跳线程应先 stop）。"""
        self.db.close_all()
