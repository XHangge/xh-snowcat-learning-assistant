# Author: xhangge
"""跨会话实体记忆（entity_memory.db，独立于 memory.db）。

正确性优先：
- 只从用户本人的消息里抽取；
- 值必须能在用户原话里逐字找到（verbatim 子串），模型"推断"出来的值一律丢弃；
- 日期 / 手机号 / 邮箱 / 身份证号做格式校验；
- 同一个值有 >= XHANGGE_ENTITY_CONFIRM_COUNT 条独立证据，或用户明确声明（"我的生日是…""记住…"），
  才升级为 confirmed；与已确认值冲突时记为 conflict，不覆盖，等用户在界面里确认。
安全：
- 值用 Fernet 加密后落盘；密钥放 macOS 钥匙串（构造时可直接注入，测试必须注入）；
- 数据库文件 chmod 600；只把 confirmed 且与本轮相关的条目注入；
- 在线模型 + redact_online 时，用 redact() 把实体值替换成占位符。
"""

import hashlib
import hmac
import re
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

from memory.common import xhangge_log, xhangge_norm_text, xhangge_secure_file, xhangge_ts

XHANGGE_ENTITY_SELF = "用户"
XHANGGE_ENTITY_KEYCHAIN_ACCOUNT = "entity-key"

# 规范键 → (同义说法, 提问时的触发词)
XHANGGE_ENTITY_KEYS = {
    "姓名": (("名字", "姓名", "称呼", "大名"), ("叫什么", "名字", "我是谁", "姓名", "称呼")),
    "生日": (("生日", "出生日期", "出生年月日"), ("生日", "出生", "几岁", "多大", "年龄")),
    "手机号": (("手机号", "手机号码", "手机", "电话", "电话号码"), ("手机", "电话", "号码")),
    "邮箱": (("邮箱", "邮件地址", "电子邮箱", "email", "邮件"), ("邮箱", "邮件", "email")),
    "身份证号": (("身份证号", "身份证", "身份证号码"), ("身份证",)),
    "学校": (("学校", "大学", "高中", "母校"), ("学校", "大学", "哪读书", "哪上学", "母校")),
    "专业": (("专业",), ("专业",)),
    "年级": (("年级",), ("年级", "大几", "几年级")),
    "城市": (("城市", "所在城市", "家乡", "老家"), ("城市", "哪里人", "住在", "住哪", "家乡", "老家")),
}
_XHANGGE_ALIAS = {alias: key for key, (aliases, _) in XHANGGE_ENTITY_KEYS.items() for alias in aliases}
_XHANGGE_ALL_ABOUT_ME = ("关于我", "我的信息", "我的资料", "记得我", "了解我", "我是谁", "你知道我")
_XHANGGE_TAIL_PARTICLES = "呀啊哦吧呢喵啦嘛哈噢~～ "
_XHANGGE_EXPLICIT_HINTS = ("记住", "记一下", "请记", "帮我记")
_XHANGGE_STOP_VALUES = {"什么", "谁", "多少", "哪里", "哪", "啥", "几"}

_XHANGGE_RE_DECLARE = re.compile(
    r"我的?(?P<key>[\u4e00-\u9fa5A-Za-z]{1,6}?)(?:是|为|叫|：|:)\s*(?P<value>[^，。,；;！!？?\n]{1,40})")
_XHANGGE_RE_NAME = re.compile(r"我叫(?P<value>[\u4e00-\u9fa5A-Za-z·]{1,10})")
_XHANGGE_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_XHANGGE_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_XHANGGE_RE_IDCARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_XHANGGE_RE_SCHOOL = re.compile(r"我在(?P<value>[\u4e00-\u9fa5]{2,20}?(?:大学|学院|中学|高中|小学))(?:读|上|念)")
_XHANGGE_RE_GRADE = re.compile(r"我(?:现在)?(?:读|上|在读)?(?P<value>大[一二三四五]|研[一二三]|高[一二三]|初[一二三])")
_XHANGGE_RE_CITY = re.compile(r"我(?:住在|在|来自)(?P<value>[\u4e00-\u9fa5]{2,8}?(?:市|省|区|县))")
_XHANGGE_RE_DATE = re.compile(
    r"(?:(?P<y>\d{4})\s*[-/.年]\s*)?(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*[日号]?")


def xhangge_canonical_key(key):
    key = str(key or "").strip()
    return _XHANGGE_ALIAS.get(key, _XHANGGE_ALIAS.get(key.lower(), key))


def _xhangge_idcard_ok(value):
    """18 位身份证校验码检查（GB 11643）。"""
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    checks = "10X98765432"
    try:
        total = sum(int(value[i]) * weights[i] for i in range(17))
    except (ValueError, IndexError):
        return False
    return checks[total % 11] == value[17].upper()


def xhangge_validate_value(key, value, now_year=None):
    """格式校验并截取规范片段（仍是原值的子串）；不合格返回 None。"""
    value = str(value or "").strip().rstrip(_XHANGGE_TAIL_PARTICLES).strip()
    if not value or len(value) > 40 or value in _XHANGGE_STOP_VALUES:
        return None
    now_year = now_year or datetime.now().year
    if key == "生日":
        m = _XHANGGE_RE_DATE.search(value)
        if not m:
            return None
        year = int(m.group("y")) if m.group("y") else 2000
        try:
            datetime(year, int(m.group("m")), int(m.group("d")))
        except ValueError:
            return None
        if m.group("y") and not (1900 <= year <= now_year):
            return None
        return m.group(0).strip()
    if key == "手机号":
        m = _XHANGGE_RE_PHONE.search(value)
        return m.group(0) if m else None
    if key == "邮箱":
        m = _XHANGGE_RE_EMAIL.search(value)
        return m.group(0) if m else None
    if key == "身份证号":
        m = _XHANGGE_RE_IDCARD.search(value)
        return m.group(0) if m and _xhangge_idcard_ok(m.group(0)) else None
    if key == "姓名":
        return value if re.fullmatch(r"[\u4e00-\u9fa5A-Za-z·]{1,10}", value) else None
    return value


def xhangge_load_keychain_key(service, fallback_file=None):
    """从 macOS 钥匙串取实体加密密钥；没有就生成并写入（-U 覆盖更新）。

    非 macOS 或钥匙串不可用时退回到 fallback_file（权限 600）。返回 bytes 密钥。
    """
    from cryptography.fernet import Fernet

    security = "/usr/bin/security"
    if sys.platform == "darwin" and Path(security).exists():
        try:
            found = subprocess.run(
                [security, "find-generic-password", "-s", service,
                 "-a", XHANGGE_ENTITY_KEYCHAIN_ACCOUNT, "-w"],
                capture_output=True, text=True, timeout=10)
            if found.returncode == 0 and found.stdout.strip():
                key = found.stdout.strip().encode("ascii")
                Fernet(key)  # 校验格式，坏密钥直接走下面的异常分支
                return key
            key = Fernet.generate_key()
            added = subprocess.run(
                [security, "add-generic-password", "-U", "-s", service,
                 "-a", XHANGGE_ENTITY_KEYCHAIN_ACCOUNT, "-w", key.decode("ascii")],
                capture_output=True, text=True, timeout=10)
            if added.returncode == 0:
                return key
        except Exception as error:
            xhangge_log.warning("钥匙串不可用喵，改用本地密钥文件：%s", error)
    if fallback_file is None:
        raise RuntimeError("没有可用的实体密钥来源喵")
    path = Path(fallback_file)
    if path.exists():
        return path.read_bytes().strip()
    key = Fernet.generate_key()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key)
    xhangge_secure_file(path)
    return key


class XhanggeEntityStore:
    """实体记忆存储 + 抽取 + 管理 API。"""

    def __init__(self, db_path, key=None, *, keychain_service=None, confirm_count=2, now=None):
        from cryptography.fernet import Fernet

        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now or (lambda: datetime.now().timestamp())
        self._confirm_count = max(1, int(confirm_count))
        if key is None:
            key = xhangge_load_keychain_key(
                keychain_service, fallback_file=self.db_path.parent / ".entity_key")
        if isinstance(key, str):
            key = key.encode("ascii")
        self._fernet = Fernet(key)
        self._hmac_key = hashlib.sha256(b"xh-entity-evidence:" + key).digest()
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._create_tables()
        xhangge_secure_file(self.db_path)

    # ---------------- 底层 ----------------
    @property
    def conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 10000")
            self._local.conn = conn
        return conn

    def _create_tables(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
                created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS attributes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT NOT NULL, key TEXT NOT NULL,
                value_enc TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                count INTEGER NOT NULL DEFAULT 1, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
                source_session INTEGER, source_message_id TEXT, evidence_hash TEXT);
            CREATE INDEX IF NOT EXISTS ix_attr_ek ON attributes(entity, key);
            CREATE TABLE IF NOT EXISTS evidence (
                attr_id INTEGER NOT NULL, evidence_hash TEXT NOT NULL, created REAL NOT NULL,
                PRIMARY KEY (attr_id, evidence_hash));
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, attr_id INTEGER, entity TEXT, key TEXT,
                action TEXT NOT NULL, old_value_enc TEXT, new_value_enc TEXT,
                created REAL NOT NULL, source TEXT);
            """
        )
        self.conn.commit()

    def _enc(self, value):
        return self._fernet.encrypt(str(value).encode("utf-8")).decode("ascii")

    def _dec(self, token):
        try:
            return self._fernet.decrypt(str(token).encode("ascii")).decode("utf-8")
        except Exception:
            return None

    def _ts(self):
        return xhangge_ts(self._now())

    def _evidence_hash(self, *parts):
        raw = "\x1f".join(str(p) for p in parts).encode("utf-8")
        return hmac.new(self._hmac_key, raw, hashlib.sha256).hexdigest()

    def _history(self, attr_id, entity, key, action, old=None, new=None, source=""):
        self.conn.execute(
            "INSERT INTO history (attr_id, entity, key, action, old_value_enc, new_value_enc, "
            "created, source) VALUES (?,?,?,?,?,?,?,?)",
            (attr_id, entity, key, action, self._enc(old) if old is not None else None,
             self._enc(new) if new is not None else None, self._ts(), str(source or "")),
        )

    def _ensure_entity(self, name):
        self.conn.execute("INSERT OR IGNORE INTO entities (name, created) VALUES (?, ?)",
                          (name, self._ts()))

    def _rows(self, entity, key):
        rows = self.conn.execute(
            "SELECT * FROM attributes WHERE entity=? AND key=? ORDER BY id ASC", (entity, key),
        ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["value"] = self._dec(r["value_enc"])
            result.append(item)
        return result

    # ---------------- 抽取 ----------------
    @staticmethod
    def rule_candidates(text):
        """规则抽取候选 [(entity, key, value, explicit)]；值都直接取自原文。"""
        out = []
        for sentence in re.split(r"[。！!？?\n；;]", str(text or "")):
            if not sentence.strip():
                continue
            remember = any(h in sentence for h in _XHANGGE_EXPLICIT_HINTS)
            declared_keys = set()
            for m in _XHANGGE_RE_DECLARE.finditer(sentence):
                raw_key = m.group("key")
                key = xhangge_canonical_key(raw_key)
                if key not in XHANGGE_ENTITY_KEYS and not remember:
                    continue  # 不认识的键只有用户说"记住"时才收
                out.append((XHANGGE_ENTITY_SELF, key, m.group("value"), True))
                declared_keys.add(key)
            for m in _XHANGGE_RE_NAME.finditer(sentence):
                if "姓名" not in declared_keys:
                    out.append((XHANGGE_ENTITY_SELF, "姓名", m.group("value"), remember))
            for key, pattern in (("手机号", _XHANGGE_RE_PHONE), ("邮箱", _XHANGGE_RE_EMAIL),
                                 ("身份证号", _XHANGGE_RE_IDCARD)):
                if key in declared_keys:
                    continue
                for m in pattern.finditer(sentence):
                    out.append((XHANGGE_ENTITY_SELF, key, m.group(0), remember))
            for key, pattern in (("学校", _XHANGGE_RE_SCHOOL), ("年级", _XHANGGE_RE_GRADE),
                                 ("城市", _XHANGGE_RE_CITY)):
                if key in declared_keys:
                    continue
                for m in pattern.finditer(sentence):
                    out.append((XHANGGE_ENTITY_SELF, key, m.group("value"), remember))
        return out

    def verify_candidate(self, text, entity, key, value):
        """verbatim + 格式校验；通过返回规范值，否则 None。"""
        text = str(text or "")
        entity = str(entity or XHANGGE_ENTITY_SELF).strip()[:30] or XHANGGE_ENTITY_SELF
        key = xhangge_canonical_key(key)
        if not key or len(key) > 8 or not isinstance(value, str):
            return None
        value = value.strip()
        if not value or value not in text:
            return None  # 原话里找不到 → 是推断出来的，丢弃
        checked = xhangge_validate_value(key, value, datetime.fromtimestamp(self._ts()).year)
        if not checked or checked not in text:
            return None
        return entity, key, checked

    def observe(self, text, *, session_id=None, message_id=None, llm_candidates=None):
        """处理一条用户消息：规则候选 + 模型候选 → 校验 → 记账。返回实际记录的条目列表。"""
        candidates = {}
        for entity, key, value, explicit in self.rule_candidates(text):
            ok = self.verify_candidate(text, entity, key, value)
            if ok:
                ident = (ok[0], ok[1], xhangge_norm_text(ok[2]))
                previous_explicit = candidates.get(ident, (None, False))[1]
                candidates[ident] = (ok, explicit or previous_explicit)
        for cand in llm_candidates or []:
            if not isinstance(cand, dict):
                continue
            ok = self.verify_candidate(text, cand.get("entity"), cand.get("key"), cand.get("value"))
            if ok:
                ident = (ok[0], ok[1], xhangge_norm_text(ok[2]))
                candidates.setdefault(ident, (ok, False))  # 模型候选从不算"明确声明"
        recorded = []
        for (ok, explicit) in candidates.values():
            entity, key, value = ok
            try:
                status = self._record(entity, key, value, explicit, session_id, message_id)
                if status:
                    recorded.append({"entity": entity, "key": key, "status": status})
            except Exception as error:
                xhangge_log.warning("实体记录失败喵：%s", error)
        return recorded

    def _record(self, entity, key, value, explicit, session_id, message_id):
        with self._write_lock:
            now_ts = self._ts()
            norm = xhangge_norm_text(value)
            evidence = self._evidence_hash(session_id, message_id, entity, key, norm)
            rows = self._rows(entity, key)
            same = next((r for r in rows if xhangge_norm_text(r["value"] or "") == norm), None)
            confirmed = [r for r in rows if r["status"] == "confirmed" and r is not same]
            if same is not None:
                seen = self.conn.execute(
                    "SELECT 1 FROM evidence WHERE attr_id=? AND evidence_hash=?",
                    (same["id"], evidence)).fetchone()
                if seen:
                    return same["status"]  # 同一条消息重复处理，不重复计数
                count = same["count"] + 1
                status = same["status"]
                if status == "pending" and (count >= self._confirm_count or explicit):
                    status = "conflict" if confirmed else "confirmed"
                    self._history(same["id"], entity, key, status, new=value, source=session_id)
                self.conn.execute(
                    "UPDATE attributes SET count=?, status=?, last_seen=?, source_session=?, "
                    "source_message_id=?, evidence_hash=? WHERE id=?",
                    (count, status, now_ts, session_id, str(message_id), evidence, same["id"]))
                self.conn.execute("INSERT INTO evidence VALUES (?,?,?)", (same["id"], evidence, now_ts))
                self.conn.commit()
                xhangge_secure_file(self.db_path)
                return status
            if confirmed:
                status = "conflict"
            elif explicit or self._confirm_count <= 1:
                status = "confirmed"
            else:
                status = "pending"
            self._ensure_entity(entity)
            cur = self.conn.execute(
                "INSERT INTO attributes (entity, key, value_enc, status, count, first_seen, last_seen, "
                "source_session, source_message_id, evidence_hash) VALUES (?,?,?,?,1,?,?,?,?,?)",
                (entity, key, self._enc(value), status, now_ts, now_ts, session_id,
                 str(message_id), evidence))
            self.conn.execute("INSERT INTO evidence VALUES (?,?,?)", (cur.lastrowid, evidence, now_ts))
            self._history(cur.lastrowid, entity, key, "add" if status != "conflict" else "conflict",
                          old=confirmed[0]["value"] if confirmed else None, new=value, source=session_id)
            self.conn.commit()
            xhangge_secure_file(self.db_path)
            return status

    # ---------------- 管理 API（界面"记忆管理"页用） ----------------
    @staticmethod
    def _public(row):
        return {k: row[k] for k in ("id", "entity", "key", "value", "status", "count",
                                    "first_seen", "last_seen", "source_session",
                                    "source_message_id") if k in row}

    def list_entities(self):
        try:
            rows = self.conn.execute("SELECT * FROM attributes ORDER BY entity, key, id").fetchall()
        except Exception:
            return []
        result = []
        for r in rows:
            item = dict(r)
            item["value"] = self._dec(r["value_enc"])
            result.append(self._public(item))
        return result

    def set(self, entity, key, value, *, source="manual"):
        """手动设置（直接 confirmed）；同键其它待确认/冲突值作废。返回是否成功。"""
        entity = str(entity or XHANGGE_ENTITY_SELF).strip() or XHANGGE_ENTITY_SELF
        key = xhangge_canonical_key(key)
        value = str(value or "").strip()
        if not key or not value:
            return False
        if key in ("手机号", "邮箱", "身份证号", "生日"):
            checked = xhangge_validate_value(key, value)
            if not checked:
                return False
            value = checked
        with self._write_lock:
            now_ts = self._ts()
            rows = self._rows(entity, key)
            norm = xhangge_norm_text(value)
            keep = next((r for r in rows if xhangge_norm_text(r["value"] or "") == norm), None)
            if keep is None:
                keep = next((r for r in rows if r["status"] == "confirmed"), None)
            self._ensure_entity(entity)
            if keep is None:
                cur = self.conn.execute(
                    "INSERT INTO attributes (entity, key, value_enc, status, count, first_seen, "
                    "last_seen, source_session, source_message_id, evidence_hash) "
                    "VALUES (?,?,?,'confirmed',1,?,?,NULL,?,NULL)",
                    (entity, key, self._enc(value), now_ts, now_ts, str(source)))
                keep_id = cur.lastrowid
                self._history(keep_id, entity, key, "manual_set", new=value, source=source)
            else:
                keep_id = keep["id"]
                self.conn.execute(
                    "UPDATE attributes SET value_enc=?, status='confirmed', last_seen=?, "
                    "source_message_id=? WHERE id=?", (self._enc(value), now_ts, str(source), keep_id))
                self._history(keep_id, entity, key, "manual_set", old=keep["value"], new=value,
                              source=source)
            for r in rows:
                if r["id"] != keep_id:
                    self._delete_row(r, "superseded", source)
            self.conn.commit()
            xhangge_secure_file(self.db_path)
            return True

    def _delete_row(self, row, action, source=""):
        self._history(row["id"], row["entity"], row["key"], action, old=row.get("value"),
                      source=source)
        self.conn.execute("DELETE FROM attributes WHERE id=?", (row["id"],))
        self.conn.execute("DELETE FROM evidence WHERE attr_id=?", (row["id"],))

    def delete(self, entity, key=None):
        with self._write_lock:
            if key is None:
                rows = self.conn.execute("SELECT * FROM attributes WHERE entity=?", (entity,)).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM attributes WHERE entity=? AND key=?",
                                         (entity, xhangge_canonical_key(key))).fetchall()
            for r in rows:
                item = dict(r)
                item["value"] = self._dec(r["value_enc"])
                self._delete_row(item, "delete", "manual")
            if key is None:
                self.conn.execute("DELETE FROM entities WHERE name=?", (entity,))
            self.conn.commit()
            return len(rows)

    def pending_conflicts(self):
        """所有冲突条目，附带当前已确认值，供界面让用户选。"""
        result = []
        for item in self.list_entities():
            if item["status"] != "conflict":
                continue
            current = next((r["value"] for r in self._rows(item["entity"], item["key"])
                            if r["status"] == "confirmed"), None)
            item["current_value"] = current
            result.append(item)
        return result

    def resolve_conflict(self, attr_id, accept_new):
        """accept_new=True：新值转正、旧确认值作废；False：丢弃新值。"""
        with self._write_lock:
            row = self.conn.execute("SELECT * FROM attributes WHERE id=?", (attr_id,)).fetchone()
            if row is None or row["status"] != "conflict":
                return False
            item = dict(row)
            item["value"] = self._dec(row["value_enc"])
            if accept_new:
                for old in self._rows(item["entity"], item["key"]):
                    if old["status"] == "confirmed":
                        self._delete_row(old, "replaced", "user")
                self.conn.execute("UPDATE attributes SET status='confirmed', last_seen=? WHERE id=?",
                                  (self._ts(), attr_id))
                self._history(attr_id, item["entity"], item["key"], "accept", new=item["value"],
                              source="user")
            else:
                self._delete_row(item, "reject", "user")
            self.conn.commit()
            return True

    def history(self, limit=200):
        rows = self.conn.execute(
            "SELECT id, attr_id, entity, key, action, created, source FROM history "
            "ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 注入与脱敏 ----------------
    def relevant_for(self, query):
        """与本轮问题相关、且已确认的条目（未确认/冲突的绝不返回）。"""
        query = str(query or "")
        if not query.strip():
            return []
        # 解密失败（如密钥被更换）的条目 value 为 None：不能注入"None"误导模型
        confirmed = [e for e in self.list_entities()
                     if e["status"] == "confirmed" and e.get("value") is not None]
        if not confirmed:
            return []
        about_me = any(h in query for h in _XHANGGE_ALL_ABOUT_ME)
        result = []
        for item in confirmed:
            key = item["key"]
            aliases, triggers = XHANGGE_ENTITY_KEYS.get(key, ((key,), (key,)))
            hit = key in query or any(t in query for t in triggers) or any(a in query for a in aliases)
            if item["entity"] != XHANGGE_ENTITY_SELF:
                # 其他实体（如"小红"）：问题里点名了才注入
                hit = len(item["entity"]) >= 2 and item["entity"] in query
            elif about_me:
                hit = True
            if hit:
                result.append(item)
        return result

    def all_values(self):
        """所有已记录值（含未确认），供脱敏/去标识用。"""
        return [e["value"] for e in self.list_entities() if e.get("value")]

    def redact(self, text, values=None):
        """把实体值替换成占位符，返回 (脱敏文本, {占位符: 原值})。"""
        text = str(text or "")
        mapping = {}
        values = sorted({v for v in (values if values is not None else self.all_values())
                         if v and len(v) >= 2}, key=len, reverse=True)
        for i, value in enumerate(values, start=1):
            if value in text:
                placeholder = f"〔实体{i}〕"
                text = text.replace(value, placeholder)
                mapping[placeholder] = value
        return text, mapping

    @staticmethod
    def restore(text, mapping):
        """把模型回答里的占位符还原成真实值（只在本地界面显示）。"""
        text = str(text or "")
        for placeholder, value in (mapping or {}).items():
            text = text.replace(placeholder, value)
        return text

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local = threading.local()
