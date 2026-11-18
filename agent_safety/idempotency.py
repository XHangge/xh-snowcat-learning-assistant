# Author: xhangge
"""idempotency —— 有副作用操作的幂等执行。

流程（以 ops 表为准）：
- 已 done              → 直接返回已存结果，不再执行；
- 无记录 / 上次 failed → 先写 pending 再执行，成功写 done，异常写 failed 并原样抛出；
- 遗留 pending         → 上次执行中崩溃，结果不确定：
    verify() 返回 True  → 标 done（结果取 verify 提供的，否则 None）
    verify() 返回 False → 重新执行
    verify() 返回 None  → 问人 ask_human(question) -> bool
                          True 视为已完成，False 重新执行；
                          没有 ask_human 时安全起见抛 XhanggeUncertainOpError。
"""
import hashlib
import json
import logging
import sqlite3

from ._db import xhangge_dumps, xhangge_loads

_log = logging.getLogger("agent_safety")


class XhanggeSafetyError(Exception):
    """agent_safety 的基础异常（安全层无法给出可靠保证时抛出）。"""


class XhanggeUncertainOpError(XhanggeSafetyError):
    """遗留 pending 操作无法确认是否已执行，且没有人可以问。"""

    def __init__(self, task_id, step_id, op_id, message=None):
        self.task_id, self.step_id, self.op_id = task_id, step_id, op_id
        super().__init__(message or f"操作 {op_id} 在 {task_id}/{step_id} 中状态不确定，拒绝盲目重放")


def xhangge_op_id(tool_name, args_dict, step_id):
    """生成稳定幂等键：sha256(规范化 JSON)。参数顺序不同但内容相同 → 同一个键。"""
    payload = json.dumps({"tool": tool_name, "args": args_dict or {}, "step": step_id},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _xhangge_parse_verify(value):
    """verify() 允许返回 True/False/None，或 (True, 结果) 二元组。"""
    if isinstance(value, tuple) and len(value) == 2:
        return value[0], value[1]
    return value, None


class XhanggeIdempotencyStore:
    """ops 表读写 + run_idempotent 主逻辑。"""

    def __init__(self, db):
        self.db = db

    def get_op(self, task_id, step_id, op_id):
        """返回 {'status', 'result'} 或 None。"""
        rows = self.db.query(
            "SELECT status, result_json FROM ops WHERE task_id=? AND step_id=? AND op_id=?",
            (task_id, step_id, op_id))
        if not rows:
            return None
        return {"status": rows[0]["status"], "result": xhangge_loads(rows[0]["result_json"])}

    def _set(self, task_id, step_id, op_id, status, result=None):
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO ops(task_id, step_id, op_id, status, result_json, updated)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(task_id, step_id, op_id) DO UPDATE SET"
                " status=excluded.status, result_json=excluded.result_json,"
                " updated=excluded.updated",
                (task_id, step_id, op_id, status,
                 xhangge_dumps(result) if result is not None else None, self.db.now()))

    def _safe_set(self, task_id, step_id, op_id, status, result=None):
        try:
            self._set(task_id, step_id, op_id, status, result)
        except sqlite3.Error as exc:
            raise XhanggeSafetyError(f"写入幂等日志失败({status}): {exc}") from exc

    def run_idempotent(self, task_id, step_id, op_id, fn, verify=None, ask_human=None):
        """幂等执行 fn()。

        fn 自身抛出的异常会原样上抛（交给重试策略）；
        幂等日志读写失败时抛 XhanggeSafetyError —— 宁可不做，也不重复做。
        """
        try:
            rec = self.get_op(task_id, step_id, op_id)
        except sqlite3.Error as exc:
            raise XhanggeSafetyError(f"读取幂等日志失败: {exc}") from exc

        if rec is not None and rec["status"] == "done":
            return rec["result"]

        if rec is not None and rec["status"] == "pending":
            done, result = self._resolve_pending(task_id, step_id, op_id, verify, ask_human)
            if done:
                self._safe_set(task_id, step_id, op_id, "done", result)
                self.db.record_event(task_id, step_id, "op_recovered_done",
                                     detail={"op_id": op_id})
                return result
            self.db.record_event(task_id, step_id, "op_replay", detail={"op_id": op_id})

        # 先落 pending 再执行：崩溃后才能识别"执行到一半"的操作
        self._safe_set(task_id, step_id, op_id, "pending")
        try:
            result = fn()
        except Exception as exc:
            try:
                self._set(task_id, step_id, op_id, "failed", {"error": repr(exc)})
            except sqlite3.Error as db_exc:
                _log.warning("记录 failed 失败 %s: %s", op_id, db_exc)
            raise
        self._safe_set(task_id, step_id, op_id, "done", result)
        return result

    def _resolve_pending(self, task_id, step_id, op_id, verify, ask_human):
        """处理遗留 pending，返回 (是否视为已完成, 结果)。"""
        state, result = None, None
        if verify is not None:
            try:
                state, result = _xhangge_parse_verify(verify())
            except Exception as exc:  # noqa: BLE001 —— verify 出错按"不确定"处理
                _log.warning("verify 异常，按不确定处理: %s", exc)
                state, result = None, None
        if state is True:
            return True, result
        if state is False:
            return False, None
        # 不确定：只能问人；没人可问就拒绝盲目重放
        if ask_human is None:
            raise XhanggeUncertainOpError(task_id, step_id, op_id)
        question = (f"步骤 {step_id} 的一个操作（幂等键 {op_id[:12]}…）上次执行到一半中断，"
                    "无法自动确认是否已生效。它已经完成了吗？选“是”将跳过，选“否”将重新执行。")
        try:
            answer = bool(ask_human(question))
        except Exception as exc:  # noqa: BLE001
            raise XhanggeUncertainOpError(task_id, step_id, op_id,
                                          f"询问用户失败: {exc}") from exc
        return answer, None
