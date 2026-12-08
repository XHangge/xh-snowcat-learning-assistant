# Author: xhangge
"""全局后台任务调度器：记忆写入、上下文压缩、记忆整理、计划步骤并发等都走这里。

- 线程池执行，界面不卡；
- wait_idle=True 的任务会等前台回答结束再跑，避免和前台抢本地模型；
- 每个任务有状态（queued/running/done/failed/cancelled），通过 Qt 信号推给"后台任务面板"；
- 取消是协作式的：任务函数收到一个 XhanggeTaskContext，自己检查 ctx.cancelled。
"""

import itertools
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal


class XhanggeTaskContext:
    """传给任务函数的上下文：可查询是否被取消、可上报进度。"""

    def __init__(self, scheduler, task_id):
        self._scheduler = scheduler
        self.task_id = task_id
        self._cancel = threading.Event()

    @property
    def cancelled(self):
        return self._cancel.is_set()

    def progress(self, text):
        self._scheduler._update(self.task_id, detail=str(text)[:200])


class XhanggeBackgroundScheduler(QObject):
    """进程内唯一的后台任务调度器（用 xhangge_get_scheduler() 获取）。"""

    task_changed = Signal(dict)  # 任一任务新增/状态变化：面板据此刷新

    def __init__(self, max_workers=3):
        super().__init__()
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="xh-bg")
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._tasks = {}      # task_id -> dict（对外展示的快照）
        self._contexts = {}   # task_id -> XhanggeTaskContext
        self._idle = threading.Event()
        self._idle.set()
        self._shutdown = False

    # ---------------- 前台忙闲（主窗口在生成开始/结束时调用） ----------------
    def set_foreground_busy(self, busy):
        if busy:
            self._idle.clear()
        else:
            self._idle.set()

    # ---------------- 提交 / 取消 / 查询 ----------------
    def submit(self, name, fn, *args, category="general", session_id=None,
               wait_idle=True, **kwargs):
        """提交后台任务。fn(ctx, *args, **kwargs)；返回 task_id。"""
        if self._shutdown:
            return None
        task_id = next(self._ids)
        ctx = XhanggeTaskContext(self, task_id)
        info = {
            "id": task_id, "name": name, "category": category,
            "session_id": session_id, "status": "queued", "detail": "",
            "created": time.time(), "started": None, "finished": None, "error": "",
        }
        with self._lock:
            self._tasks[task_id] = info
            self._contexts[task_id] = ctx
        self.task_changed.emit(dict(info))

        def run():
            if wait_idle:
                # 等前台空闲；最多等 10 分钟，避免永远挂起
                deadline = time.time() + 600
                while not self._idle.wait(0.5):
                    # 主线程已退出（解释器在收尾）也要放手，否则线程池会拖住退出
                    if (ctx.cancelled or self._shutdown or time.time() > deadline
                            or not threading.main_thread().is_alive()):
                        break
            if ctx.cancelled or self._shutdown:
                self._update(task_id, status="cancelled", finished=time.time())
                return None
            self._update(task_id, status="running", started=time.time())
            try:
                result = fn(ctx, *args, **kwargs)
            except Exception as error:
                self._update(task_id, status="failed", finished=time.time(),
                             error=f"{type(error).__name__}: {error}",
                             detail=traceback.format_exc()[-400:])
                return None
            status = "cancelled" if ctx.cancelled else "done"
            self._update(task_id, status=status, finished=time.time())
            return result

        return task_id if self._pool.submit(run) else None

    def cancel(self, task_id):
        ctx = self._contexts.get(task_id)
        if ctx is not None:
            ctx._cancel.set()

    def tasks(self, limit=200):
        with self._lock:
            items = sorted(self._tasks.values(), key=lambda t: -t["id"])
            return [dict(t) for t in items[:limit]]

    def wait_all(self, timeout=None):
        """等待当前所有任务结束（测试与退出用）。"""
        deadline = None if timeout is None else time.time() + timeout
        while True:
            with self._lock:
                busy = [t for t in self._tasks.values() if t["status"] in ("queued", "running")]
            if not busy:
                return True
            if deadline is not None and time.time() > deadline:
                return False
            time.sleep(0.05)

    def shutdown(self, wait=True, timeout=20):
        """退出时调用：先在时限内等已提交的任务跑完（如关窗前的记忆落盘），
        超时仍未结束的再协作式取消。"""
        self._idle.set()
        if wait:
            self.wait_all(timeout)
        self._shutdown = True
        for ctx in list(self._contexts.values()):
            ctx._cancel.set()
        if wait:
            self.wait_all(5)
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ---------------- 内部 ----------------
    def _update(self, task_id, **fields):
        with self._lock:
            info = self._tasks.get(task_id)
            if info is None:
                return
            info.update(fields)
            snapshot = dict(info)
        try:
            self.task_changed.emit(snapshot)
        except RuntimeError:
            pass  # 退出时 QObject 已销毁


_xhangge_scheduler = None
_xhangge_scheduler_lock = threading.Lock()


def xhangge_get_scheduler():
    """获取全局后台调度器（首次调用时创建）。"""
    global _xhangge_scheduler
    with _xhangge_scheduler_lock:
        if _xhangge_scheduler is None:
            _xhangge_scheduler = XhanggeBackgroundScheduler()
        return _xhangge_scheduler
