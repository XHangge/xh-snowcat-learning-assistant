# Author: xhangge
"""_db —— agent_safety 共用的 SQLite 访问层。

设计要点：
- 每个线程一条独立连接（threading.local），避免 sqlite3 连接跨线程共享；
- WAL 模式 + busy_timeout，多 agent 并发读写时不容易撞 "database is locked"；
- 连接设为 autocommit（isolation_level=None），需要原子"读-改-写"时
  用 tx() 显式开 BEGIN IMMEDIATE，先拿写锁再读，杜绝两个线程同时抢到租约。
"""
import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

_log = logging.getLogger("agent_safety")

# 所有表一次建好；各模块共用同一个库文件
_XHANGGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    owner TEXT,
    generation INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    last_heartbeat REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'free',
    PRIMARY KEY (task_id, step_id)
);
CREATE TABLE IF NOT EXISTS results (
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    result_json TEXT,
    updated REAL NOT NULL,
    PRIMARY KEY (task_id, step_id)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    state_json TEXT,
    updated REAL NOT NULL,
    PRIMARY KEY (task_id, step_id)
);
CREATE TABLE IF NOT EXISTS ops (
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    op_id TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    updated REAL NOT NULL,
    PRIMARY KEY (task_id, step_id, op_id)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    step_id TEXT,
    kind TEXT NOT NULL,
    owner TEXT,
    generation INTEGER,
    detail_json TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
CREATE TABLE IF NOT EXISTS hot_locks (
    path TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    expires_at REAL NOT NULL,
    renew_count INTEGER NOT NULL DEFAULT 0
);
"""


def xhangge_dumps(obj):
    """统一的 JSON 序列化：中文不转义，无法序列化的对象退化成 str，不让存储崩掉。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def xhangge_loads(text):
    """容错的 JSON 反序列化：空值返回 None，损坏数据原样返回字符串。"""
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


class XhanggeSafetyDB:
    """线程安全的 SQLite 包装：每线程独立连接，统一建表。"""

    def __init__(self, db_path, now=None):
        self.db_path = str(db_path)
        # 时间源可注入：测试时传假时钟，生产用 time.time
        self.now = now or time.time
        self._local = threading.local()
        self._all_conns = []
        self._conns_lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # 建表放在构造里做一次，后续各线程直接用
        # （全部是 IF NOT EXISTS，多进程同时建表也安全）
        self.conn().executescript(_XHANGGE_SCHEMA)

    def conn(self):
        """取当前线程的连接，没有就新建一条（WAL + busy_timeout）。"""
        c = getattr(self._local, "conn", None)
        if c is None:
            # check_same_thread=False 只是为了 close_all 能在别的线程关；
            # 实际使用中每条连接只被创建它的线程用。
            c = sqlite3.connect(self.db_path, timeout=10, isolation_level=None,
                                check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=10000")
            self._local.conn = c
            with self._conns_lock:
                self._all_conns.append(c)
        return c

    @contextlib.contextmanager
    def tx(self):
        """BEGIN IMMEDIATE 事务：一进来就拿写锁，保证读-改-写原子。"""
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def query(self, sql, params=()):
        """只读查询，返回 list[sqlite3.Row]。"""
        return self.conn().execute(sql, params).fetchall()

    def add_event(self, conn, task_id, step_id, kind, owner=None,
                  generation=None, detail=None):
        """写一条执行轨迹事件（在调用方事务里写，保证与状态变化同进同退）。"""
        conn.execute(
            "INSERT INTO events(task_id, step_id, kind, owner, generation, detail_json, ts)"
            " VALUES (?,?,?,?,?,?,?)",
            (task_id, step_id, kind, owner, generation,
             xhangge_dumps(detail) if detail is not None else None, self.now()))

    def record_event(self, task_id, step_id, kind, owner=None,
                     generation=None, detail=None):
        """独立写一条事件；失败只记日志，绝不影响主流程。"""
        try:
            with self.tx() as c:
                self.add_event(c, task_id, step_id, kind, owner, generation, detail)
        except sqlite3.Error as exc:
            _log.warning("记录事件失败 %s/%s %s: %s", task_id, step_id, kind, exc)

    def close_thread(self):
        """关闭当前线程的连接（后台心跳线程退出时调用）。"""
        c = getattr(self._local, "conn", None)
        if c is not None:
            self._local.conn = None
            with self._conns_lock:
                if c in self._all_conns:
                    self._all_conns.remove(c)
            with contextlib.suppress(sqlite3.Error):
                c.close()

    def close_all(self):
        """关闭所有线程创建过的连接。"""
        with self._conns_lock:
            conns, self._all_conns = self._all_conns, []
        for c in conns:
            with contextlib.suppress(sqlite3.Error):
                c.close()
        self._local = threading.local()


def xhangge_default_db_path():
    """默认库路径：优先读 config.XHANGGE_SAFETY_DB，读不到就用 ~/.xh_snowcat/agent_safety.db。"""
    try:
        from config.xhangge_settings import XHANGGE_SAFETY_DB
        return Path(XHANGGE_SAFETY_DB)
    except Exception:  # noqa: BLE001 —— 配置层异常不能让安全层起不来
        return Path(os.path.expanduser("~")) / ".xh_snowcat" / "agent_safety.db"
