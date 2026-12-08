# Author: xhangge
# This project is created by xhangge
"""
xhangge_task_panel —— 🐾 后台任务 & 当前计划面板（非模态，可以一直开着）

    ┌──────────────────────────────────────────────┐
    │ 🐾 后台任务喵                              ✕ │
    ├──────────────────────────────────────────────┤
    │ 后台任务  进行中 1 · 排队 2 · 已结束 5         │
    │ ┌名称──────类别───状态────耗时──详情/错误──┐ │
    │ │记忆更新喵 🧠记忆 [运行中] 3.2s 更新短期… │ │
    │ └──────────────────────────────────────────┘ │
    │ [🛑 取消选中任务喵] [🔄 刷新喵]              │
    │ 当前计划  [v2] 🔁 重新规划过了喵            │
    │ 🎯 目标：……                                 │
    │ ┌步骤─描述──────agent──依赖──状态──尝试/错误┐ │
    │ │s1  查资料     general  —    ✅ 完成   1    │ │
    │ │s2  写总结     general  ←s1  🏃 进行中 1    │ │
    │ └──────────────────────────────────────────┘ │
    └──────────────────────────────────────────────┘

分层：这里只订阅 services/xhangge_background.py 调度器的 task_changed 信号、
调用它的 tasks()/cancel()，以及展示主窗口推过来的计划快照，不含业务逻辑。

本文件还放了新功能窗口共用的无边框外壳 XhanggePanelDialog
（轨迹查看器、记忆管理窗也用它），保证三个窗口长得一样。
"""

import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizeGrip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from gui.xhangge_avatars import xhangge_apply_paw_cursor, xhangge_hand_cursor
from gui.xhangge_resize import XhanggeResizeHelper
from services.xhangge_worker_lifecycle import XhanggeWorkerOwner

# ============================================================
# 共用小工具
# ============================================================
# 后台任务状态 → (图标+中文, QSS 里的 status 属性值)
XHANGGE_TASK_STATUS = {
    "queued": ("⏳ 排队中", "queued"),
    "running": ("🏃 运行中", "running"),
    "done": ("✅ 完成", "done"),
    "failed": ("❌ 失败", "failed"),
    "cancelled": ("🚫 已取消", "cancelled"),
}
# 计划步骤状态 → (图标+中文, status 属性值)
XHANGGE_STEP_STATUS = {
    "pending": ("⏳ 待执行", "pending"),
    "running": ("🏃 进行中", "running"),
    "done": ("✅ 完成", "done"),
    "failed": ("❌ 失败", "failed"),
    "skipped": ("⏭ 跳过", "skipped"),
}
# 任务类别 → 中文
XHANGGE_TASK_CATEGORY = {
    "memory": "🧠 记忆",
    "plan": "🗺 计划",
    "context": "🗜 上下文",
    "general": "🐾 通用",
}


def xhangge_fmt_seconds(seconds):
    """秒数 → 好读的耗时：0.8s / 12.3s / 3m05s / 1h02m。"""
    try:
        seconds = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "—"
    if seconds < 60:
        return f"{seconds:.1f}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"
    return f"{int(seconds // 3600)}h{int(seconds % 3600 // 60):02d}m"


def xhangge_clip(text, limit=80):
    """单行预览：去换行、超长截断加省略号。"""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def xhangge_status_tag(text, status):
    """造一个彩色状态小标签（颜色由 QSS 的 QLabel#XhStatusTag[status=...] 决定）。"""
    label = QLabel(text)
    label.setObjectName("XhStatusTag")
    label.setProperty("status", status)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    return label


def _xhangge_set_tag(label, text, status):
    """更新已有状态标签的文字和颜色（属性变了要重新 polish 才会换色）。"""
    label.setText(text)
    if label.property("status") != status:
        label.setProperty("status", status)
        label.style().unpolish(label)
        label.style().polish(label)


def _xhangge_btn(text, object_name="SettingsBtn"):
    btn = QPushButton(text)
    btn.setObjectName(object_name)
    btn.setCursor(xhangge_hand_cursor())
    return btn


def _xhangge_label(text, object_name):
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)  # 任务名/错误可能带 < >，一律按纯文本显示
    return label


# ============================================================
# 新功能窗口共用外壳：无边框 + 圆角粉色描边 + 可拖动标题栏 + 右下角把手
# ============================================================
class XhanggePanelDialog(XhanggeWorkerOwner, QDialog):
    """和设置窗/知识库窗同款外壳。子类往 self.body_layout 里放内容即可。"""

    def __init__(self, parent=None, title="", hint="", modal=True,
                 size=(820, 600), min_size=(600, 420)):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setModal(modal)
        self.setWindowTitle(title)
        self.resize(*size)
        self.setMinimumSize(*min_size)
        self._drag_pos = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = QFrame(self)
        frame.setObjectName("SettingsFrame")  # 复用设置窗的圆角描边
        outer.addWidget(frame)
        root = QVBoxLayout(frame)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._xhangge_title_bar(title, hint))

        self.body = QWidget()
        self.body.setObjectName("XhPanelBody")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(16, 12, 16, 16)
        self.body_layout.setSpacing(10)
        root.addWidget(self.body, 1)

        # 无边框窗口没有系统边框可拖：右下角把手 + 边缘拖拽
        self._size_grip = QSizeGrip(self)
        self._size_grip.setFixedSize(16, 16)
        self._size_grip.raise_()
        self._resize_helper = XhanggeResizeHelper(self)
        xhangge_apply_paw_cursor(self)

    def _xhangge_title_bar(self, title, hint):
        bar = QFrame()
        bar.setObjectName("SettingsTitleBar")
        bar.setFixedHeight(44)
        title_label = QLabel(title)
        title_label.setObjectName("SettingsTitleLabel")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 8, 0)
        layout.addWidget(title_label)
        if hint:
            hint_label = QLabel(hint)
            hint_label.setObjectName("SettingsHint")
            layout.addWidget(hint_label)
        layout.addStretch(1)
        self.close_btn = QPushButton("✕")
        self.close_btn.setObjectName("CloseBtn")
        self.close_btn.setFixedSize(34, 26)
        self.close_btn.setCursor(xhangge_hand_cursor())
        self.close_btn.clicked.connect(self.close)
        layout.addWidget(self.close_btn)
        bar.mousePressEvent = self._bar_mouse_press
        bar.mouseMoveEvent = self._bar_mouse_move
        bar.mouseReleaseEvent = self._bar_mouse_release
        return bar

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._size_grip.move(self.width() - 18, self.height() - 18)

    def center_on_parent(self):
        parent = self.parentWidget()
        if parent is None:
            return
        geo = parent.geometry()
        self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)

    # ---- 拖动窗口 ----
    def _bar_mouse_press(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def _bar_mouse_move(self, event):
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def _bar_mouse_release(self, event):
        self._drag_pos = None

    # ---- 关窗：和知识库窗一样，等后台线程收尾再关 ----
    def done(self, result):
        self._xhangge_closing = True
        if self._xhangge_wait_before_close(lambda: self.done(result)):
            return
        super().done(result)

    def closeEvent(self, event):
        event.ignore()
        self.reject()

    def showEvent(self, event):
        # 非模态窗口关了还能再打开：重新显示时把"正在关闭"标记复位
        self._xhangge_closing = False
        super().showEvent(event)


# ============================================================
# 后台任务 & 当前计划面板
# ============================================================
class XhanggeTaskPanel(XhanggePanelDialog):
    """非模态面板：上半部分实时显示后台任务，下半部分显示当前计划。

    构造：XhanggeTaskPanel(parent=None, scheduler=None)
        scheduler 默认用 xhangge_get_scheduler()（测试可传独立实例）
    公开方法：refresh_tasks()、cancel_selected()、update_plan(plan)、clear_plan()
    """

    TASK_COLUMNS = ("名称", "类别", "状态", "耗时", "详情 / 错误")
    PLAN_COLUMNS = ("步骤", "描述", "agent", "依赖", "状态", "尝试 / 错误")
    _COL_STATUS = 2
    _PLAN_COL_STATUS = 4
    _MAX_ROWS = 200

    def __init__(self, parent=None, scheduler=None):
        super().__init__(parent, "🐾 后台任务喵", "记忆整理、上下文压缩这些都在后台悄悄跑喵",
                         modal=False, size=(800, 660), min_size=(620, 500))
        if scheduler is None:
            from services.xhangge_background import xhangge_get_scheduler

            scheduler = xhangge_get_scheduler()
        self.scheduler = scheduler
        self._task_items = {}   # task_id -> QTreeWidgetItem
        self._task_info = {}    # task_id -> 最新快照 dict
        self._task_tags = {}    # task_id -> 状态标签
        self._cancel_requested = set()
        self._plan = None
        self._build_ui()
        # 调度器在工作线程里发信号；连到本窗口的方法上，Qt 会自动排队回到界面线程
        self.scheduler.task_changed.connect(self._on_task_changed)
        # 运行中/排队中的任务耗时每秒走一次
        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._refresh_durations)
        self._tick.start()
        self.refresh_tasks()
        self.clear_plan()

    # ---------------- 界面 ----------------
    def _build_ui(self):
        lay = self.body_layout
        head = QHBoxLayout()
        head.addWidget(_xhangge_label("🐾 后台任务", "XhSectionTitle"))
        self.summary_label = _xhangge_label("", "XhMutedText")
        head.addWidget(self.summary_label, 1)
        lay.addLayout(head)

        self.task_tree = QTreeWidget()
        self.task_tree.setObjectName("XhTaskTree")
        self.task_tree.setColumnCount(len(self.TASK_COLUMNS))
        self.task_tree.setHeaderLabels(list(self.TASK_COLUMNS))
        self.task_tree.setRootIsDecorated(False)
        self.task_tree.setUniformRowHeights(True)
        self.task_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.task_tree.setCursor(xhangge_hand_cursor())
        header = self.task_tree.header()
        header.setStretchLastSection(True)
        for col, width in enumerate((170, 80, 90, 70)):
            header.resizeSection(col, width)
        self.task_tree.itemSelectionChanged.connect(self._update_cancel_btn)
        lay.addWidget(self.task_tree, 3)

        self.cancel_btn = _xhangge_btn("🛑 取消选中任务喵", "SettingsGhostBtn")
        self.cancel_btn.clicked.connect(self.cancel_selected)
        self.refresh_btn = _xhangge_btn("🔄 刷新喵", "SettingsGhostBtn")
        self.refresh_btn.clicked.connect(self.refresh_tasks)
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.refresh_btn)
        btn_row.addWidget(_xhangge_label("运行中的任务会在下一个检查点停下喵", "XhMutedText"), 1)
        lay.addLayout(btn_row)

        # ---- 当前计划 ----
        plan_head = QHBoxLayout()
        plan_head.addWidget(_xhangge_label("🗺 当前计划", "XhSectionTitle"))
        self.plan_version_label = QLabel("")
        self.plan_version_label.setObjectName("XhPlanVersion")
        plan_head.addWidget(self.plan_version_label)
        self.replan_badge = QLabel("")
        self.replan_badge.setObjectName("XhReplanBadge")
        plan_head.addWidget(self.replan_badge)
        plan_head.addStretch(1)
        lay.addLayout(plan_head)
        self.goal_label = _xhangge_label("", "XhPlanGoal")
        lay.addWidget(self.goal_label)
        self.plan_empty_label = _xhangge_label("现在没有正在执行的计划喵～", "XhMutedText")
        lay.addWidget(self.plan_empty_label)

        self.plan_tree = QTreeWidget()
        self.plan_tree.setObjectName("XhPlanTree")
        self.plan_tree.setColumnCount(len(self.PLAN_COLUMNS))
        self.plan_tree.setHeaderLabels(list(self.PLAN_COLUMNS))
        self.plan_tree.setRootIsDecorated(False)
        self.plan_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        pheader = self.plan_tree.header()
        pheader.setStretchLastSection(True)
        for col, width in enumerate((56, 220, 80, 80, 90)):
            pheader.resizeSection(col, width)
        pheader.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        lay.addWidget(self.plan_tree, 2)

    # ---------------- 后台任务 ----------------
    def refresh_tasks(self):
        """从调度器重新拉一遍任务快照（打开面板 / 点刷新时）。"""
        try:
            tasks = self.scheduler.tasks(self._MAX_ROWS)
        except Exception:
            tasks = []
        # tasks() 是新→旧；倒着插到顶部，最后顺序仍是新的在上
        for info in reversed(tasks):
            self._upsert_task(info)
        self._update_summary()
        self._update_cancel_btn()

    def _on_task_changed(self, info):
        if not isinstance(info, dict) or info.get("id") is None:
            return
        self._upsert_task(info)
        self._update_summary()
        self._update_cancel_btn()

    def _upsert_task(self, info):
        task_id = info.get("id")
        self._task_info[task_id] = dict(info)
        item = self._task_items.get(task_id)
        if item is None:
            item = QTreeWidgetItem()
            item.setData(0, Qt.ItemDataRole.UserRole, task_id)
            self.task_tree.insertTopLevelItem(0, item)
            tag = xhangge_status_tag("", "queued")
            self.task_tree.setItemWidget(item, self._COL_STATUS, tag)
            self._task_items[task_id] = item
            self._task_tags[task_id] = tag
            self._trim_rows()
        status = str(info.get("status") or "queued")
        text, prop = XHANGGE_TASK_STATUS.get(status, (status, "cancelled"))
        _xhangge_set_tag(self._task_tags[task_id], text, prop)
        item.setText(0, str(info.get("name") or "未命名任务喵"))
        category = str(info.get("category") or "general")
        item.setText(1, XHANGGE_TASK_CATEGORY.get(category, category))
        item.setText(3, self._duration_text(info))
        error = str(info.get("error") or "")
        detail = str(info.get("detail") or "")
        if task_id in self._cancel_requested and status in ("queued", "running"):
            shown = "已请求取消喵…"
        elif error:
            shown = "❗ " + error
        else:
            shown = detail or "—"
        item.setText(4, xhangge_clip(shown, 120))
        tip = [f"任务 #{task_id}：{info.get('name') or ''}"]
        if info.get("session_id") is not None:
            tip.append(f"会话：{info.get('session_id')}")
        if error:
            tip.append(f"错误：{error}")
        if detail:
            tip.append(f"详情：{detail}")
        item.setToolTip(0, "\n".join(tip))
        item.setToolTip(4, "\n".join(tip[1:]) or shown)

    def _trim_rows(self):
        """最多留 _MAX_ROWS 行：从最旧的已结束任务开始删。"""
        while self.task_tree.topLevelItemCount() > self._MAX_ROWS:
            for row in range(self.task_tree.topLevelItemCount() - 1, -1, -1):
                item = self.task_tree.topLevelItem(row)
                task_id = item.data(0, Qt.ItemDataRole.UserRole)
                if self._task_info.get(task_id, {}).get("status") not in ("queued", "running"):
                    self.task_tree.takeTopLevelItem(row)
                    for store in (self._task_items, self._task_info, self._task_tags):
                        store.pop(task_id, None)
                    break
            else:
                return

    @staticmethod
    def _duration_text(info, now=None):
        now = now or time.time()
        status = info.get("status")
        started, finished = info.get("started"), info.get("finished")
        if status == "queued":
            created = info.get("created")
            return "等 " + xhangge_fmt_seconds(now - created) if created else "—"
        if started:
            return xhangge_fmt_seconds((finished or now) - started)
        return "—"

    def _refresh_durations(self):
        if not self.isVisible():
            return
        now = time.time()
        for task_id, info in self._task_info.items():
            if info.get("status") in ("queued", "running"):
                item = self._task_items.get(task_id)
                if item is not None:
                    item.setText(3, self._duration_text(info, now))

    def _update_summary(self):
        counts = {"queued": 0, "running": 0, "ended": 0, "failed": 0}
        for info in self._task_info.values():
            status = info.get("status")
            if status in ("queued", "running"):
                counts[status] += 1
            else:
                counts["ended"] += 1
                if status == "failed":
                    counts["failed"] += 1
        text = f"进行中 {counts['running']} · 排队 {counts['queued']} · 已结束 {counts['ended']}"
        if counts["failed"]:
            text += f"（失败 {counts['failed']}）"
        if not self._task_info:
            text = "后台空空的，雪花喵在摸鱼喵～"
        self.summary_label.setText(text)

    def selected_task_id(self):
        items = self.task_tree.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def _update_cancel_btn(self):
        task_id = self.selected_task_id()
        status = self._task_info.get(task_id, {}).get("status") if task_id is not None else None
        self.cancel_btn.setEnabled(status in ("queued", "running")
                                   and task_id not in self._cancel_requested)

    def cancel_selected(self):
        """取消选中的排队/运行中任务（协作式：任务在下一个检查点停下）。返回是否发出了取消。"""
        task_id = self.selected_task_id()
        info = self._task_info.get(task_id) if task_id is not None else None
        if not info or info.get("status") not in ("queued", "running"):
            return False
        try:
            self.scheduler.cancel(task_id)
        except Exception:
            return False
        self._cancel_requested.add(task_id)
        self._upsert_task(info)
        self._update_cancel_btn()
        return True

    # ---------------- 当前计划 ----------------
    def update_plan(self, plan):
        """展示一份计划快照 {"run_id","goal","steps":[...],"version"}。

        同一个 run 的 version 变大 = 刚重新规划过，顶上会亮出「🔁」提示。
        """
        if not isinstance(plan, dict):
            return
        previous = self._plan
        try:
            version = int(plan.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        prev_version = None
        if previous is not None and previous.get("run_id") == plan.get("run_id"):
            prev_version = previous.get("_version")
        self._plan = dict(plan)
        self._plan["_version"] = version

        self.plan_version_label.setText(f"v{version}")
        self.plan_version_label.setVisible(True)
        if prev_version is not None and version > prev_version:
            self.replan_badge.setText(f"🔁 刚刚重新规划了喵（v{prev_version} → v{version}）")
            self.replan_badge.setVisible(True)
        elif version > 1:
            self.replan_badge.setText(f"🔁 已经重新规划过 {version - 1} 次喵")
            self.replan_badge.setVisible(True)
        else:
            self.replan_badge.setVisible(False)
        goal = str(plan.get("goal") or "").strip()
        self.goal_label.setText("🎯 目标：" + (xhangge_clip(goal, 160) if goal else "（没写目标喵）"))
        self.goal_label.setToolTip(goal)
        self.goal_label.setVisible(True)

        self.plan_tree.clear()
        steps = [s for s in (plan.get("steps") or []) if isinstance(s, dict)]
        for step in steps:
            self._add_step_row(step)
        self.plan_empty_label.setText("" if steps else "这份计划还没有步骤喵～")
        self.plan_empty_label.setVisible(not steps)

    def _add_step_row(self, step):
        item = QTreeWidgetItem(self.plan_tree)
        step_id = str(step.get("step_id") or "?")
        item.setData(0, Qt.ItemDataRole.UserRole, step_id)
        item.setText(0, step_id)
        item.setText(1, xhangge_clip(step.get("description"), 60))
        item.setText(2, str(step.get("agent") or "general"))
        deps = [str(d) for d in (step.get("depends_on") or [])]
        item.setText(3, ("← " + ", ".join(deps)) if deps else "—")
        status = str(step.get("status") or "pending")
        text, prop = XHANGGE_STEP_STATUS.get(status, (status, "pending"))
        self.plan_tree.setItemWidget(item, self._PLAN_COL_STATUS, xhangge_status_tag(text, prop))
        try:
            attempts = int(step.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        error = str(step.get("error") or "")
        tail = f"{attempts} 次" if attempts else "—"
        if error:
            tail += " · ❗ " + xhangge_clip(error, 60)
        item.setText(5, tail)
        tips = [f"{step_id}：{step.get('description') or ''}"]
        if deps:
            tips.append("要等这些步骤先完成：" + ", ".join(deps))
        if step.get("expected_output"):
            tips.append("预期产出：" + str(step["expected_output"]))
        if step.get("result"):
            tips.append("结果预览：" + xhangge_clip(step["result"], 300))
        if error:
            tips.append("错误：" + error)
        tip = "\n".join(tips)
        for col in range(len(self.PLAN_COLUMNS)):
            item.setToolTip(col, tip)

    def current_plan(self):
        """最近一次 update_plan 收到的计划（没有时为 None）。"""
        if self._plan is None:
            return None
        plan = dict(self._plan)
        plan.pop("_version", None)
        return plan

    def clear_plan(self):
        """计划结束 / 换会话时清空下半部分。"""
        self._plan = None
        self.plan_tree.clear()
        self.plan_version_label.setVisible(False)
        self.replan_badge.setVisible(False)
        self.goal_label.setText("")
        self.goal_label.setVisible(False)
        self.plan_empty_label.setText("现在没有正在执行的计划喵～")
        self.plan_empty_label.setVisible(True)
