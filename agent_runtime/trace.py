# Author: xhangge
"""执行轨迹 / 思维链持久化（SQLite，WAL，每线程一条连接）。

- XhanggeTraceStore：存 run 与事件，支持按会话/类型/agent/工具/错误筛选、搜索、导出 JSON
- XhanggeTraceRecorder：一次运行的记录器，event() 落库并回调界面（大字段截断、敏感信息脱敏）
- XhanggeToolTraceMiddleware：LangChain middleware，记录每次工具调用（同步 + 异步）

事件 kind 约定：run_start、route、plan、replan、step_start、step_end、agent_input、
agent_output、tool_call、tool_result、evaluation、lesson、lease、reasoning、llm_call、
error、run_end。
"""

import json
import sqlite3
import threading
import time
from pathlib import Path

from langchain.agents.middleware import AgentMiddleware

from agent_runtime.state import xhangge_brief, xhangge_redact_obj

XHANGGE_TRACE_KINDS = (
    "run_start", "route", "plan", "replan", "step_start", "step_end", "agent_input",
    "agent_output", "tool_call", "tool_result", "evaluation", "lesson", "lease",
    "reasoning", "llm_call", "error", "run_end",
)

# 单个字符串字段最多保留多少字（推理内容允许更长）
_FIELD_LIMIT = 4000
_REASONING_LIMIT = 8000


def _default_trace_path():
    from config import xhangge_settings as xhangge_config

    return xhangge_config.XHANGGE_TRACE_DB


class XhanggeTraceStore:
    """轨迹存储。db_path 可注入（测试用临时目录），默认 config.XHANGGE_TRACE_DB。"""

    def __init__(self, db_path=None):
        self.db_path = Path(db_path) if db_path else Path(_default_trace_path())
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._all_conns = []
        self._conns_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._create_tables()

    # ---------------- 连接 ----------------
    @property
    def _conn(self):
        """当前线程专属连接（首次使用时创建，WAL + busy_timeout）。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 10000")
            self._local.conn = conn
            with self._conns_lock:
                self._all_conns.append(conn)
        return conn

    def close(self):
        with self._conns_lock:
            for conn in self._all_conns:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._all_conns = []
        self._local = threading.local()

    def _write(self, sql, params=()):
        with self._write_lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _create_tables(self):
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS xhangge_trace_runs (
                run_id TEXT PRIMARY KEY,
                session_id INTEGER,
                goal TEXT,
                domain TEXT,
                tier TEXT,
                status TEXT DEFAULT 'running',
                summary TEXT DEFAULT '',
                route_json TEXT DEFAULT '',
                started_at REAL,
                finished_at REAL
            );
            CREATE TABLE IF NOT EXISTS xhangge_trace_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT,
                ts REAL,
                kind TEXT,
                agent TEXT DEFAULT '',
                tool TEXT DEFAULT '',
                step_id TEXT DEFAULT '',
                is_error INTEGER DEFAULT 0,
                data_json TEXT
            );
            CREATE TABLE IF NOT EXISTS xhangge_trace_messages (
                message_id INTEGER PRIMARY KEY,
                run_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_xhangge_trace_ev_run
                ON xhangge_trace_events(run_id);
            CREATE INDEX IF NOT EXISTS idx_xhangge_trace_run_session
                ON xhangge_trace_runs(session_id);
            """
        )
        self._conn.commit()

    # ---------------- run ----------------
    def start_run(self, run_id, session_id, goal, domain, tier):
        self._write(
            "INSERT OR REPLACE INTO xhangge_trace_runs "
            "(run_id, session_id, goal, domain, tier, status, summary, route_json, "
            "started_at, finished_at) VALUES (?, ?, ?, ?, ?, 'running', '', '', ?, NULL)",
            (run_id, session_id, xhangge_redact_obj(goal or "", _FIELD_LIMIT),
             domain, tier, time.time()),
        )

    def finish_run(self, run_id, status, summary="", route=None):
        route_json = json.dumps(xhangge_redact_obj(route), ensure_ascii=False) if route else ""
        self._write(
            "UPDATE xhangge_trace_runs SET status = ?, summary = ?, route_json = ?, "
            "finished_at = ? WHERE run_id = ?",
            (status, xhangge_redact_obj(summary or "", _FIELD_LIMIT), route_json,
             time.time(), run_id),
        )

    def link_message(self, run_id, message_id):
        """把一次运行和它产出的那条助手消息关联起来（界面"查看轨迹"用）。"""
        self._write(
            "INSERT OR REPLACE INTO xhangge_trace_messages (message_id, run_id) VALUES (?, ?)",
            (int(message_id), run_id),
        )

    # ---------------- 事件 ----------------
    def add_event(self, run_id, kind, data):
        """落一条事件；data 中的 agent/tool/step_id 会冗余到列上方便筛选。返回事件 id。"""
        data = dict(data or {})
        is_error = 1 if kind == "error" or data.get("error") else 0
        cur = self._write(
            "INSERT INTO xhangge_trace_events "
            "(run_id, ts, kind, agent, tool, step_id, is_error, data_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, data.get("ts") or time.time(), kind, str(data.get("agent") or ""),
             str(data.get("tool") or ""), str(data.get("step_id") or ""), is_error,
             json.dumps(data, ensure_ascii=False, default=str)),
        )
        return cur.lastrowid

    # ---------------- 查询 ----------------
    @staticmethod
    def _run_row(row):
        if row is None:
            return None
        run = dict(row)
        try:
            run["route"] = json.loads(run.pop("route_json") or "null")
        except ValueError:
            run["route"] = None
        return run

    @staticmethod
    def _event_row(row):
        ev = dict(row)
        try:
            ev["data"] = json.loads(ev.pop("data_json") or "{}")
        except ValueError:
            ev["data"] = {}
        ev["is_error"] = bool(ev.get("is_error"))
        return ev

    def list_runs(self, session_id=None, limit=50):
        if session_id is None:
            rows = self._conn.execute(
                "SELECT * FROM xhangge_trace_runs ORDER BY started_at DESC LIMIT ?",
                (int(limit),)).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM xhangge_trace_runs WHERE session_id = ? "
                "ORDER BY started_at DESC LIMIT ?", (session_id, int(limit))).fetchall()
        return [self._run_row(r) for r in rows]

    def get_run(self, run_id):
        row = self._conn.execute(
            "SELECT * FROM xhangge_trace_runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._run_row(row)

    def get_events(self, run_id, kinds=None):
        sql = "SELECT * FROM xhangge_trace_events WHERE run_id = ?"
        params = [run_id]
        if kinds:
            kinds = [kinds] if isinstance(kinds, str) else list(kinds)
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            params.extend(kinds)
        sql += " ORDER BY id"
        return [self._event_row(r) for r in self._conn.execute(sql, params).fetchall()]

    def run_for_message(self, message_id):
        row = self._conn.execute(
            "SELECT run_id FROM xhangge_trace_messages WHERE message_id = ?",
            (int(message_id),)).fetchone()
        return self.get_run(row["run_id"]) if row else None

    def search(self, text="", session_id=None, kind=None, agent=None, tool=None,
               errors_only=False, limit=200):
        """搜事件：全文（事件数据或 run 目标）+ 各种筛选，按时间倒序。"""
        sql = ("SELECT e.*, r.session_id AS session_id, r.goal AS goal "
               "FROM xhangge_trace_events e JOIN xhangge_trace_runs r ON e.run_id = r.run_id "
               "WHERE 1 = 1")
        params = []
        if text:
            sql += " AND (e.data_json LIKE ? OR r.goal LIKE ?)"
            like = f"%{text}%"
            params += [like, like]
        if session_id is not None:
            sql += " AND r.session_id = ?"
            params.append(session_id)
        if kind:
            sql += " AND e.kind = ?"
            params.append(kind)
        if agent:
            sql += " AND e.agent = ?"
            params.append(agent)
        if tool:
            sql += " AND e.tool = ?"
            params.append(tool)
        if errors_only:
            sql += " AND e.is_error = 1"
        sql += " ORDER BY e.id DESC LIMIT ?"
        params.append(int(limit))
        return [self._event_row(r) for r in self._conn.execute(sql, params).fetchall()]

    def export_json(self, run_id):
        """导出一次运行的完整轨迹（run + 全部事件）为 JSON 字符串。"""
        payload = {"run": self.get_run(run_id), "events": self.get_events(run_id)}
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)

    def delete_session(self, session_id):
        """删掉某会话的全部轨迹（会话被删时调用）；返回删掉的 run 数。"""
        with self._write_lock:
            conn = self._conn
            run_ids = [r["run_id"] for r in conn.execute(
                "SELECT run_id FROM xhangge_trace_runs WHERE session_id = ?",
                (session_id,)).fetchall()]
            for rid in run_ids:
                conn.execute("DELETE FROM xhangge_trace_events WHERE run_id = ?", (rid,))
                conn.execute("DELETE FROM xhangge_trace_messages WHERE run_id = ?", (rid,))
            conn.execute("DELETE FROM xhangge_trace_runs WHERE session_id = ?", (session_id,))
            conn.commit()
        return len(run_ids)


class XhanggeTraceRecorder:
    """一次运行的轨迹记录器：event() = 脱敏截断 → 落库 → 回调界面（任何一步失败都不抛）。

    store 可为 None（只回调不落库）；on_event(dict) 收到 {run_id, kind, ts, ...data}。
    """

    def __init__(self, store, run_id, on_event=None):
        self.store = store
        self.run_id = run_id
        self.on_event = on_event

    def event(self, kind, **data):
        limit = _REASONING_LIMIT if kind == "reasoning" else _FIELD_LIMIT
        try:
            clean = xhangge_redact_obj(data, max_str=limit)
        except Exception:
            clean = {"raw": xhangge_brief(data, limit)}
        clean["ts"] = time.time()
        if self.store is not None:
            try:
                self.store.add_event(self.run_id, kind, clean)
            except Exception:
                pass
        if self.on_event is not None:
            try:
                self.on_event({"run_id": self.run_id, "kind": kind, **clean})
            except Exception:
                pass
        return clean


def _xhangge_result_info(result):
    """从工具返回（ToolMessage / Command / 其他）里取预览文本与错误信息。"""
    content = getattr(result, "content", None)
    if content is None:
        # Command 等：取它的 update 里最后一条消息
        update = getattr(result, "update", None)
        msgs = update.get("messages") if isinstance(update, dict) else None
        content = getattr(msgs[-1], "content", "") if msgs else str(result)
    if not isinstance(content, str):
        content = str(content)
    error = content if getattr(result, "status", "success") == "error" else None
    return content, error


class XhanggeToolTraceMiddleware(AgentMiddleware):
    """记录每次工具调用：tool_call（参数脱敏）+ tool_result（预览、耗时、错误）。

    同时把调用写进 ctx.state（Agent State 的"最近工具调用"），带 agent 名与 step_id 标签。
    必须同时实现同步和异步两个钩子：agent 用 astream 异步运行。
    """

    def __init__(self, ctx, agent_name="general", step_id=None):
        super().__init__()
        self.ctx = ctx
        self.agent_name = agent_name
        self.step_id = step_id

    def _before(self, request):
        call = getattr(request, "tool_call", None) or {}
        name = call.get("name", "tool")
        args = call.get("args", {})
        self.ctx.event("tool_call", agent=self.agent_name, step_id=self.step_id,
                       tool=name, call_id=call.get("id", ""), args=args)
        return name, args, time.time()

    def _after(self, name, args, started, result=None, exc=None):
        seconds = round(time.time() - started, 3)
        if exc is not None:
            preview, error = "", f"{type(exc).__name__}: {exc}"
        else:
            preview, error = _xhangge_result_info(result)
        self.ctx.event("tool_result", agent=self.agent_name, step_id=self.step_id,
                       tool=name, preview=xhangge_brief(preview, 600),
                       seconds=seconds, error=error)
        state = getattr(self.ctx, "state", None)
        if state is not None:
            try:
                state.record_tool(name, args, preview, seconds, error=error)
            except Exception:
                pass

    def wrap_tool_call(self, request, handler):
        name, args, started = self._before(request)
        try:
            result = handler(request)
        except Exception as exc:
            self._after(name, args, started, exc=exc)
            raise
        self._after(name, args, started, result=result)
        return result

    async def awrap_tool_call(self, request, handler):
        name, args, started = self._before(request)
        try:
            result = await handler(request)
        except Exception as exc:
            self._after(name, args, started, exc=exc)
            raise
        self._after(name, args, started, result=result)
        return result
