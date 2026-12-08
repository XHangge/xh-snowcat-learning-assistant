# Author: xhangge
"""lease —— 租约 + 递增执行代次（fencing token）+ 心跳。

核心规则：
1. 某个 (task_id, step_id) 只有"无主 / 已释放 / 已过期"时才能被获取；
2. 每次获取 generation + 1，单调递增、永不回退（释放后行仍保留代次）；
3. 续租只认当前 owner + generation，且租约必须尚未过期；
4. 提交结果带 fencing：只接受当前 generation，旧代次"复活"后提交会被拒，
   不会覆盖新代次的结果；
5. 心跳间隔按预计耗时动态计算：interval = clamp(expected/10, 2, 30)，
   租期 ttl = 3 * interval，允许丢两次心跳仍不过期。
"""
import logging
import sqlite3
import threading
from dataclasses import dataclass

from ._db import xhangge_dumps, xhangge_loads

_log = logging.getLogger("agent_safety")

XHANGGE_HB_MIN = 2.0           # 心跳间隔下限（秒）
XHANGGE_HB_MAX = 30.0          # 心跳间隔上限（秒）
XHANGGE_TTL_FACTOR = 3         # 租期 = 3 * 心跳间隔
XHANGGE_SUSPECT_FAILURES = 2   # 连续几次心跳失败判定"疑似断连"


def xhangge_heartbeat_interval(expected_seconds):
    """按预计耗时计算 (心跳间隔, 租期)。非法输入按 0 处理，落到下限 2 秒。"""
    try:
        expected = max(0.0, float(expected_seconds or 0))
    except (TypeError, ValueError):
        expected = 0.0
    interval = min(XHANGGE_HB_MAX, max(XHANGGE_HB_MIN, expected / 10.0))
    return interval, interval * XHANGGE_TTL_FACTOR


@dataclass
class XhanggeLease:
    """一次成功获取的租约。generation 就是 fencing token。"""
    task_id: str
    step_id: str
    owner: str
    generation: int
    interval: float
    ttl: float
    expires_at: float = 0.0
    takeover: bool = False      # True 表示接管了别人过期的租约，应先 load_checkpoint


class XhanggeLeaseManager:
    """租约表的读写逻辑。所有方法吞掉数据库异常，返回 None/False。"""

    def __init__(self, db):
        self.db = db

    # ---------------- 获取 / 续租 / 释放 ----------------
    def acquire(self, task_id, step_id, owner, expected_seconds):
        """尝试获取租约；被他人持有且未过期时返回 None。"""
        interval, ttl = xhangge_heartbeat_interval(expected_seconds)
        try:
            with self.db.tx() as c:
                now = self.db.now()
                row = c.execute(
                    "SELECT owner, generation, expires_at, status FROM leases"
                    " WHERE task_id=? AND step_id=?", (task_id, step_id)).fetchone()
                held = row is not None and row["status"] == "active"
                if held and row["expires_at"] > now:
                    self.db.add_event(c, task_id, step_id, "acquire_denied", owner,
                                      row["generation"], {"holder": row["owner"]})
                    return None
                generation = (row["generation"] if row else 0) + 1
                expires_at = now + ttl
                c.execute(
                    "INSERT INTO leases(task_id, step_id, owner, generation, expires_at,"
                    " last_heartbeat, status) VALUES (?,?,?,?,?,?, 'active')"
                    " ON CONFLICT(task_id, step_id) DO UPDATE SET owner=excluded.owner,"
                    " generation=excluded.generation, expires_at=excluded.expires_at,"
                    " last_heartbeat=excluded.last_heartbeat, status='active'",
                    (task_id, step_id, owner, generation, expires_at, now))
                if held:   # 走到这里说明原持有者已过期 → 接管
                    self.db.add_event(c, task_id, step_id, "takeover", owner, generation,
                                      {"previous_owner": row["owner"],
                                       "previous_generation": row["generation"]})
                else:
                    self.db.add_event(c, task_id, step_id, "acquire", owner, generation,
                                      {"interval": interval, "ttl": ttl})
                return XhanggeLease(task_id, step_id, owner, generation, interval, ttl,
                                    expires_at, takeover=held)
        except sqlite3.Error as exc:
            _log.warning("获取租约失败 %s/%s: %s", task_id, step_id, exc)
            return None

    def heartbeat(self, lease):
        """续租一次：只认当前 owner+generation 且未过期。成功返回 True。"""
        try:
            with self.db.tx() as c:
                now = self.db.now()
                cur = c.execute(
                    "UPDATE leases SET expires_at=?, last_heartbeat=? WHERE task_id=?"
                    " AND step_id=? AND owner=? AND generation=? AND status='active'"
                    " AND expires_at>?",
                    (now + lease.ttl, now, lease.task_id, lease.step_id, lease.owner,
                     lease.generation, now))
                if cur.rowcount == 1:
                    lease.expires_at = now + lease.ttl
                    return True
                self.db.add_event(c, lease.task_id, lease.step_id, "renew_failed",
                                  lease.owner, lease.generation, {"reason": "not_current"})
                return False
        except sqlite3.Error as exc:
            _log.warning("续租失败 %s/%s: %s", lease.task_id, lease.step_id, exc)
            self.db.record_event(lease.task_id, lease.step_id, "renew_failed",
                                 lease.owner, lease.generation, {"reason": str(exc)})
            return False

    def release(self, lease):
        """主动释放租约（保留 generation，下一位获取时继续 +1）。"""
        try:
            with self.db.tx() as c:
                cur = c.execute(
                    "UPDATE leases SET status='released', expires_at=0 WHERE task_id=?"
                    " AND step_id=? AND owner=? AND generation=?",
                    (lease.task_id, lease.step_id, lease.owner, lease.generation))
                if cur.rowcount == 1:
                    self.db.add_event(c, lease.task_id, lease.step_id, "release",
                                      lease.owner, lease.generation)
                return cur.rowcount == 1
        except sqlite3.Error as exc:
            _log.warning("释放租约失败 %s/%s: %s", lease.task_id, lease.step_id, exc)
            return False

    # ---------------- fencing：结果 / 检查点 ----------------
    def _is_current(self, c, lease):
        """当前租约行是否仍属于该 owner + generation（fencing 判定）。"""
        row = c.execute(
            "SELECT owner, generation FROM leases WHERE task_id=? AND step_id=?",
            (lease.task_id, lease.step_id)).fetchone()
        return (row is not None and row["owner"] == lease.owner
                and row["generation"] == lease.generation)

    def commit_result(self, lease, result):
        """提交结果：只接受当前 generation；旧代次提交返回 False 且不覆盖。"""
        try:
            with self.db.tx() as c:
                old = c.execute(
                    "SELECT generation FROM results WHERE task_id=? AND step_id=?",
                    (lease.task_id, lease.step_id)).fetchone()
                newer_exists = old is not None and old["generation"] > lease.generation
                if not self._is_current(c, lease) or newer_exists:
                    self.db.add_event(c, lease.task_id, lease.step_id, "commit_rejected",
                                      lease.owner, lease.generation, {"reason": "stale_generation"})
                    return False
                c.execute(
                    "INSERT INTO results(task_id, step_id, generation, result_json, updated)"
                    " VALUES (?,?,?,?,?) ON CONFLICT(task_id, step_id) DO UPDATE SET"
                    " generation=excluded.generation, result_json=excluded.result_json,"
                    " updated=excluded.updated",
                    (lease.task_id, lease.step_id, lease.generation,
                     xhangge_dumps(result), self.db.now()))
                self.db.add_event(c, lease.task_id, lease.step_id, "commit",
                                  lease.owner, lease.generation)
                return True
        except sqlite3.Error as exc:
            _log.warning("提交结果失败 %s/%s: %s", lease.task_id, lease.step_id, exc)
            return False

    def get_result(self, task_id, step_id):
        """读取已提交结果，返回 (generation, result) 或 None。"""
        try:
            rows = self.db.query(
                "SELECT generation, result_json FROM results WHERE task_id=? AND step_id=?",
                (task_id, step_id))
        except sqlite3.Error as exc:
            _log.warning("读取结果失败 %s/%s: %s", task_id, step_id, exc)
            return None
        if not rows:
            return None
        return rows[0]["generation"], xhangge_loads(rows[0]["result_json"])

    def save_checkpoint(self, lease, state):
        """保存检查点（同样带 fencing，旧代次写不进来）。"""
        try:
            with self.db.tx() as c:
                if not self._is_current(c, lease):
                    self.db.add_event(c, lease.task_id, lease.step_id, "checkpoint_rejected",
                                      lease.owner, lease.generation)
                    return False
                c.execute(
                    "INSERT INTO checkpoints(task_id, step_id, generation, state_json, updated)"
                    " VALUES (?,?,?,?,?) ON CONFLICT(task_id, step_id) DO UPDATE SET"
                    " generation=excluded.generation, state_json=excluded.state_json,"
                    " updated=excluded.updated",
                    (lease.task_id, lease.step_id, lease.generation,
                     xhangge_dumps(state), self.db.now()))
                return True
        except sqlite3.Error as exc:
            _log.warning("保存检查点失败 %s/%s: %s", lease.task_id, lease.step_id, exc)
            return False

    def load_checkpoint(self, task_id, step_id):
        """读取最近一次检查点，返回 dict（含 state 原样内容）或 None。"""
        try:
            rows = self.db.query(
                "SELECT state_json FROM checkpoints WHERE task_id=? AND step_id=?",
                (task_id, step_id))
        except sqlite3.Error as exc:
            _log.warning("读取检查点失败 %s/%s: %s", task_id, step_id, exc)
            return None
        return xhangge_loads(rows[0]["state_json"]) if rows else None


class XhanggeHeartbeatHandle:
    """后台心跳线程句柄。

    每隔 interval 秒续租一次；连续 2 次失败判定"疑似断连"，
    回调 on_lost('suspect') 后线程退出 —— 不自动重试、不自动重新抢租约，
    由上层决定是暂停、等待人工还是交给别的 agent 接管。
    """

    def __init__(self, manager, lease, on_lost=None, interval=None):
        self.manager = manager
        self.lease = lease
        self.on_lost = on_lost
        self.interval = float(interval if interval is not None else lease.interval)
        self.failures = 0           # 当前连续失败次数
        self.lost = False           # 是否已判定疑似断连
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"xhangge-hb-{lease.task_id}-{lease.step_id}", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self, timeout=5.0):
        """停止心跳（幂等）；从心跳线程内部调用也安全。"""
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    def is_alive(self):
        return self._thread.is_alive()

    def join(self, timeout=None):
        self._thread.join(timeout)

    def _run(self):
        try:
            while not self._stop.wait(self.interval):
                ok = False
                try:
                    ok = self.manager.heartbeat(self.lease)
                except Exception as exc:  # noqa: BLE001 —— 心跳线程绝不能崩
                    _log.warning("心跳异常: %s", exc)
                if ok:
                    self.failures = 0
                    continue
                self.failures += 1
                if self.failures >= XHANGGE_SUSPECT_FAILURES:
                    self.lost = True
                    lease = self.lease
                    self.manager.db.record_event(lease.task_id, lease.step_id, "suspect",
                                                 lease.owner, lease.generation,
                                                 {"failures": self.failures})
                    if self.on_lost is not None:
                        try:
                            self.on_lost("suspect")
                        except Exception as exc:  # noqa: BLE001
                            _log.warning("on_lost 回调异常: %s", exc)
                    break
        finally:
            self.manager.db.close_thread()
