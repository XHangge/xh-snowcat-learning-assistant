# Author: xhangge
"""复习提醒存储（SQLite，默认与执行轨迹同库、单独一张表；路径可注入）。

用法：
    rid = xhangge_add_reminder(session_id, "复习：二次函数", due_ts)
    for r in xhangge_due_reminders(): ...   # 到期且未完成的
    xhangge_mark_reminder_done(rid)
    xhangge_schedule_reviews(session_id, "二次函数", time.time())  # 艾宾浩斯 1/2/4/7/15 天
"""

import json
import sqlite3
import threading
import time
from pathlib import Path

_DAY = 86400
_stores = {}
_stores_lock = threading.Lock()


def _default_path():
    from config import xhangge_settings as xhangge_config

    return xhangge_config.XHANGGE_TRACE_DB


class XhanggeReminderStore:
    """提醒表的读写（每线程一条连接 + WAL）。"""

    def __init__(self, db_path=None):
        self.db_path = Path(db_path) if db_path else Path(_default_path())
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS xhangge_reminders ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, title TEXT, "
            "due_ts REAL, payload_json TEXT DEFAULT '', done INTEGER DEFAULT 0, "
            "created_at REAL)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_xhangge_reminders_due "
            "ON xhangge_reminders(done, due_ts)"
        )
        self._conn.commit()

    @property
    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 10000")
            self._local.conn = conn
        return conn

    @staticmethod
    def _row(row):
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "null")
        except ValueError:
            item["payload"] = None
        item["done"] = bool(item["done"])
        return item

    def add(self, session_id, title, due_ts, payload=None):
        with self._write_lock:
            cur = self._conn.execute(
                "INSERT INTO xhangge_reminders (session_id, title, due_ts, payload_json, "
                "done, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                (session_id, title or "复习喵", float(due_ts),
                 json.dumps(payload, ensure_ascii=False) if payload is not None else "",
                 time.time()),
            )
            self._conn.commit()
            return cur.lastrowid

    def due(self, now=None):
        now = time.time() if now is None else float(now)
        rows = self._conn.execute(
            "SELECT * FROM xhangge_reminders WHERE done = 0 AND due_ts <= ? "
            "ORDER BY due_ts", (now,)).fetchall()
        return [self._row(r) for r in rows]

    def mark_done(self, reminder_id):
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE xhangge_reminders SET done = 1 WHERE id = ?", (int(reminder_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def list(self, session_id=None):
        if session_id is None:
            rows = self._conn.execute(
                "SELECT * FROM xhangge_reminders ORDER BY due_ts").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM xhangge_reminders WHERE session_id = ? ORDER BY due_ts",
                (session_id,)).fetchall()
        return [self._row(r) for r in rows]


def xhangge_reminder_store(db_path=None):
    """按路径复用同一个存储对象。"""
    key = str(Path(db_path) if db_path else Path(_default_path()))
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            store = _stores[key] = XhanggeReminderStore(key)
        return store


def xhangge_add_reminder(session_id, title, due_ts, payload=None, *, db_path=None):
    """加一条提醒，返回 id。"""
    return xhangge_reminder_store(db_path).add(session_id, title, due_ts, payload)


def xhangge_due_reminders(now=None, *, db_path=None):
    """到期且未完成的提醒（按到期时间升序）。"""
    return xhangge_reminder_store(db_path).due(now)


def xhangge_mark_reminder_done(reminder_id, *, db_path=None):
    """标记完成；返回是否真的改到了一条。"""
    return xhangge_reminder_store(db_path).mark_done(reminder_id)


def xhangge_list_reminders(session_id=None, *, db_path=None):
    """列出提醒（含已完成），按到期时间升序。"""
    return xhangge_reminder_store(db_path).list(session_id)


def xhangge_schedule_reviews(session_id, title, start_ts, days=(1, 2, 4, 7, 15), *,
                             payload=None, db_path=None):
    """按间隔天数批量排复习提醒（默认艾宾浩斯 1/2/4/7/15 天），返回 id 列表。"""
    store = xhangge_reminder_store(db_path)
    ids = []
    for n, day in enumerate(days, start=1):
        item_payload = dict(payload or {})
        item_payload.update({"round": n, "day": day})
        ids.append(store.add(session_id, f"第 {n} 次复习喵：{title}",
                             float(start_ts) + day * _DAY, item_payload))
    return ids
