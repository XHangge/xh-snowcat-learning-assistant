# Author: xhangge
"""memory.db 存储层：短期记忆（带历史版本）、上下文归档摘要、知识图谱三元组、
会话元数据（保存进度、上轮嵌入、token 校准系数）与全局键值（整理时间等）。

和 XhanggeDatabase 一样：每个线程一条独立连接 + WAL，后台线程可安全读写。
"""

import json
import sqlite3
import threading
from pathlib import Path

from memory.common import xhangge_secure_file


class XhanggeMemoryStore:
    """memory.db 的读写封装。"""

    _META_FIELDS = ("last_saved_turn", "last_turn_vec", "calibration", "last_turn_count")

    def __init__(self, db_path, now):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now
        self._local = threading.local()
        self._all = []
        self._lock = threading.Lock()
        self._create_tables()
        xhangge_secure_file(self.db_path)

    @property
    def conn(self):
        """当前线程专属连接（首次使用时创建）。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 10000")
            self._local.conn = conn
            with self._lock:
                self._all.append(conn)
        return conn

    def _create_tables(self):
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS xh_short_term (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL, version INTEGER NOT NULL,
                data TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS ix_st_sid ON xh_short_term(session_id, version);
            CREATE TABLE IF NOT EXISTS xh_archives (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL, start_turn INTEGER NOT NULL,
                end_turn INTEGER NOT NULL, summary TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS ix_ar_sid ON xh_archives(session_id, end_turn);
            CREATE TABLE IF NOT EXISTS xh_triples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL, subject TEXT NOT NULL,
                relation TEXT NOT NULL, object TEXT NOT NULL,
                valid INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL,
                invalidated_at REAL, source TEXT DEFAULT '');
            CREATE INDEX IF NOT EXISTS ix_tr_sid ON xh_triples(session_id, valid);
            CREATE TABLE IF NOT EXISTS xh_session_meta (
                session_id INTEGER PRIMARY KEY,
                last_saved_turn INTEGER NOT NULL DEFAULT 0,
                last_turn_vec TEXT, calibration REAL,
                last_turn_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS xh_kv (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        c.commit()

    # ---------------- 短期记忆（每次更新存一个新版本） ----------------
    def save_short_term(self, session_id, data):
        row = self.conn.execute(
            "SELECT MAX(version) AS v FROM xh_short_term WHERE session_id = ?", (session_id,)
        ).fetchone()
        version = (row["v"] or 0) + 1
        self.conn.execute(
            "INSERT INTO xh_short_term (session_id, version, data, created) VALUES (?,?,?,?)",
            (session_id, version, json.dumps(data, ensure_ascii=False), self._now()),
        )
        self.conn.commit()
        return version

    def latest_short_term(self, session_id):
        row = self.conn.execute(
            "SELECT data FROM xh_short_term WHERE session_id = ? ORDER BY version DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return json.loads(row["data"]) if row else None

    def short_term_history(self, session_id):
        rows = self.conn.execute(
            "SELECT version, data, created FROM xh_short_term WHERE session_id = ? "
            "ORDER BY version ASC", (session_id,),
        ).fetchall()
        return [{"version": r["version"], "created": r["created"], "data": json.loads(r["data"])}
                for r in rows]

    # ---------------- 上下文压缩归档 ----------------
    def add_archive(self, session_id, start_turn, end_turn, summary):
        self.conn.execute(
            "INSERT INTO xh_archives (session_id, start_turn, end_turn, summary, created) "
            "VALUES (?,?,?,?,?)",
            (session_id, start_turn, end_turn, json.dumps(summary, ensure_ascii=False), self._now()),
        )
        self.conn.commit()

    def list_archives(self, session_id):
        rows = self.conn.execute(
            "SELECT start_turn, end_turn, summary FROM xh_archives WHERE session_id = ? "
            "ORDER BY start_turn ASC", (session_id,),
        ).fetchall()
        return [{"start_turn": r["start_turn"], "end_turn": r["end_turn"],
                 "summary": json.loads(r["summary"])} for r in rows]

    def archived_until(self, session_id):
        """已归档到第几轮（含）；没归档过返回 0。"""
        row = self.conn.execute(
            "SELECT MAX(end_turn) AS t FROM xh_archives WHERE session_id = ?", (session_id,)
        ).fetchone()
        return row["t"] or 0

    # ---------------- 会话元数据 ----------------
    def get_meta(self, session_id):
        row = self.conn.execute(
            "SELECT * FROM xh_session_meta WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return {"session_id": session_id, "last_saved_turn": 0, "last_turn_vec": None,
                    "calibration": None, "last_turn_count": 0}
        meta = dict(row)
        try:
            meta["last_turn_vec"] = json.loads(meta["last_turn_vec"]) if meta["last_turn_vec"] else None
        except ValueError:
            meta["last_turn_vec"] = None
        return meta

    def set_meta(self, session_id, **fields):
        fields = {k: v for k, v in fields.items() if k in self._META_FIELDS}
        if not fields:
            return
        if "last_turn_vec" in fields and fields["last_turn_vec"] is not None:
            fields["last_turn_vec"] = json.dumps([float(x) for x in fields["last_turn_vec"]])
        self.conn.execute(
            "INSERT OR IGNORE INTO xh_session_meta (session_id) VALUES (?)", (session_id,)
        )
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE xh_session_meta SET {sets} WHERE session_id = ?",
            (*fields.values(), session_id),
        )
        self.conn.commit()

    def all_calibrations(self):
        rows = self.conn.execute(
            "SELECT session_id, calibration FROM xh_session_meta WHERE calibration IS NOT NULL"
        ).fetchall()
        return {r["session_id"]: r["calibration"] for r in rows}

    def session_ids(self):
        """memory.db 里出现过的所有会话 id（深度整理遍历用）。"""
        ids = set()
        for table in ("xh_session_meta", "xh_short_term", "xh_triples"):
            for r in self.conn.execute(f"SELECT DISTINCT session_id FROM {table}").fetchall():
                ids.add(r["session_id"])
        return sorted(ids)

    # ---------------- 全局键值 ----------------
    def kv_get(self, key, default=None):
        row = self.conn.execute("SELECT value FROM xh_kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key, value):
        self.conn.execute(
            "INSERT INTO xh_kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)),
        )
        self.conn.commit()

    # ---------------- 删除会话 ----------------
    def delete_session(self, session_id):
        for table in ("xh_short_term", "xh_archives", "xh_triples", "xh_session_meta"):
            self.conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
        self.conn.commit()

    def close(self):
        with self._lock:
            for conn in self._all:
                try:
                    conn.close()
                except Exception:
                    pass
            self._all.clear()
        self._local = threading.local()
