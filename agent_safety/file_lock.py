# Author: xhangge
"""file_lock —— 多 agent 改同一批文件时的冲突防护。

两种粒度：
- 普通文件：乐观锁。开工前记下 file_hash，写回前 optimistic_check，
  哈希变了说明被别人改过，调用方应重新读取/合并而不是直接覆盖；
- 热点文件（如 requirements.txt、路由表）：短租期悲观锁。
  acquire_hot 拿锁（默认 60 秒），renew 最多续 max_renew 次，防止某个 agent 永久霸占；
  过期后其他 owner 可直接抢占。
"""
import hashlib
import logging
import os
import sqlite3
import time

from ._db import XhanggeSafetyDB

_log = logging.getLogger("agent_safety")


def _xhangge_norm(path):
    """统一路径写法（解析符号链接），保证同一文件只对应一把锁。"""
    return os.path.realpath(os.fspath(path))


class XhanggeFileLockManager:
    """文件锁管理：乐观锁（哈希比对）+ 热点文件短租期锁（SQLite）。"""

    def __init__(self, db_path, now=None, max_renew=5, db=None):
        # db 参数供协调器复用同一个连接池；单独使用时按 db_path 自建
        self.db = db or XhanggeSafetyDB(db_path, now=now or time.time)
        self.max_renew = int(max_renew)

    # ---------------- 乐观锁 ----------------
    @staticmethod
    def file_hash(path):
        """文件内容 sha256；文件不存在或读不了返回 None（None 也参与比对：新建文件场景）。"""
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
        except OSError:
            return None
        return h.hexdigest()

    def optimistic_check(self, path, base_hash):
        """True 表示文件自 base_hash 以来未被他人改动，可以安全写回。"""
        return self.file_hash(path) == base_hash

    # ---------------- 热点文件短租期锁 ----------------
    def acquire_hot(self, path, owner, ttl=60):
        """获取热点锁：无人持有 / 已过期 / 本人已持有时返回 True。

        本人重复获取不会延长租期也不重置续期次数（否则 max_renew 形同虚设）。
        """
        key = _xhangge_norm(path)
        try:
            with self.db.tx() as c:
                now = self.db.now()
                row = c.execute("SELECT owner, expires_at FROM hot_locks WHERE path=?",
                                (key,)).fetchone()
                if row is not None and row["expires_at"] > now:
                    return row["owner"] == owner
                c.execute(
                    "INSERT INTO hot_locks(path, owner, expires_at, renew_count) VALUES (?,?,?,0)"
                    " ON CONFLICT(path) DO UPDATE SET owner=excluded.owner,"
                    " expires_at=excluded.expires_at, renew_count=0",
                    (key, owner, now + float(ttl)))
                return True
        except sqlite3.Error as exc:
            _log.warning("获取热点锁失败 %s: %s", key, exc)
            return False

    def renew(self, path, owner, ttl=60):
        """续期：必须是本人持有且未过期，且续期次数未达上限。"""
        key = _xhangge_norm(path)
        try:
            with self.db.tx() as c:
                now = self.db.now()
                cur = c.execute(
                    "UPDATE hot_locks SET expires_at=?, renew_count=renew_count+1"
                    " WHERE path=? AND owner=? AND expires_at>? AND renew_count<?",
                    (now + float(ttl), key, owner, now, self.max_renew))
                return cur.rowcount == 1
        except sqlite3.Error as exc:
            _log.warning("续期热点锁失败 %s: %s", key, exc)
            return False

    def release(self, path, owner):
        """释放热点锁（只能释放自己的）。"""
        key = _xhangge_norm(path)
        try:
            with self.db.tx() as c:
                cur = c.execute("DELETE FROM hot_locks WHERE path=? AND owner=?", (key, owner))
                return cur.rowcount == 1
        except sqlite3.Error as exc:
            _log.warning("释放热点锁失败 %s: %s", key, exc)
            return False

    def holder(self, path):
        """当前有效持有者（已过期视为无人持有），返回 owner 或 None。"""
        try:
            rows = self.db.query("SELECT owner, expires_at FROM hot_locks WHERE path=?",
                                 (_xhangge_norm(path),))
        except sqlite3.Error:
            return None
        if rows and rows[0]["expires_at"] > self.db.now():
            return rows[0]["owner"]
        return None
