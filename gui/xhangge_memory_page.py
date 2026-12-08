# Author: xhangge
# This project is created by xhangge
"""
xhangge_memory_page —— 🧠 记忆管理窗（设置窗「🧠 记忆喵」页里的「🗂 管理记忆喵」打开它）

    ┌──────────────────────────────────────────────┐
    │ 🧠 记忆喵                                  ✕ │
    ├──────────────────────────────────────────────┤
    │ 实体信息加密保存在本机……                     │
    │ [📝 本会话短期记忆] [🗂 实体记忆]             │
    │ ┌实体──键──值──状态──次数──最近出现┐         │
    │ │用户  昵称 小雪 ✅已确认 3  10-15 19:30│     │
    │ └──────────────────────────────────┘         │
    │ [✏️ 改选中的值] [🗑 删除选中的喵] [🔄 刷新喵] │
    │ ┌ ⚠️ 需要你拍板的冲突喵 ─────────────────┐   │
    │ │「用户」的「城市」：旧「北京」新「上海」 │   │
    │ │                    [用新值喵][保留旧值喵]│  │
    │ └────────────────────────────────────────┘   │
    └──────────────────────────────────────────────┘

分层：只调用 memory/service.py 门面（xhangge_get_memory_service()）的展示/管理接口。
记忆服务由同事维护、可能还在改：所有调用都包 try/except，失败时显示「暂时读不到喵」，绝不让界面崩。
没有会话 id（比如从设置窗打开）时只显示实体页。
"""

import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from gui.xhangge_avatars import xhangge_hand_cursor
from gui.xhangge_dialogs import show_confirm_dialog, show_warning_dialog
from gui.xhangge_task_panel import XhanggePanelDialog

XHANGGE_MEMORY_PRIVACY_HINT = "实体信息加密保存在本机，只有已确认的信息才会在记忆开关打开时被用到喵"
XHANGGE_MEMORY_READ_FAIL = "暂时读不到喵 😿"

XHANGGE_ENTITY_STATUS = {
    "confirmed": "✅ 已确认",
    "pending": "🕐 待确认",
    "conflict": "⚠️ 有冲突",
}
XHANGGE_SHORT_TERM_GROUPS = (
    ("current_goals", "🎯 当前目标"),
    ("confirmed_facts", "✅ 已确认的事实"),
    ("pending_facts", "🤔 还没确认的事实"),
)


def xhangge_memory_service():
    """取记忆服务单例（每次都走模块属性，方便测试替换；失败返回 None）。"""
    try:
        import memory.service as xhangge_memory_module

        return xhangge_memory_module.xhangge_get_memory_service()
    except Exception:
        return None


def _xhangge_fmt_ts(value):
    if value in (None, ""):
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(value)))
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


def _xhangge_label(text, object_name):
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _xhangge_btn(text, object_name="SettingsGhostBtn"):
    btn = QPushButton(text)
    btn.setObjectName(object_name)
    btn.setCursor(xhangge_hand_cursor())
    return btn


class XhanggeMemoryDialog(XhanggePanelDialog):
    """XhanggeMemoryDialog(parent, db, session_id)

    公开方法：refresh()、refresh_short_term()、refresh_entities()、
             save_value(row, value) -> bool、delete_selected() -> bool、
             resolve(attr_id, accept_new) -> bool
    """

    COLUMNS = ("实体", "键", "值", "状态", "次数", "最近出现")
    COL_VALUE = 2

    def __init__(self, parent, db, session_id):
        super().__init__(parent, "🧠 记忆喵", "雪花喵记住的东西都在这里，可以改也可以删喵",
                         modal=True, size=(880, 640), min_size=(700, 520))
        self.db = db
        self.session_id = session_id
        self._rows = []          # 表格每一行对应的实体条目 dict
        self._filling = False
        self.short_lists = {}
        self.short_titles = {}
        self.short_term_page = None
        self._build_ui()
        self.refresh()

    # ---------------- 界面 ----------------
    def _build_ui(self):
        lay = self.body_layout
        self.privacy_label = _xhangge_label("🔒 " + XHANGGE_MEMORY_PRIVACY_HINT, "XhMutedText")
        lay.addWidget(self.privacy_label)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("XhMemoryTabs")
        self.tabs.tabBar().setCursor(xhangge_hand_cursor())
        if self.session_id is not None:
            self.short_term_page = self._build_short_term_page()
            self.tabs.addTab(self.short_term_page, "📝 本会话短期记忆")
        self.entity_page = self._build_entity_page()
        self.tabs.addTab(self.entity_page, "🗂 实体记忆")
        lay.addWidget(self.tabs, 1)

    def _build_short_term_page(self):
        page = QWidget()
        page.setObjectName("XhTabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_xhangge_label(
            "这是雪花喵对这次聊天的「便签」：只读展示，每轮回答后在后台自动更新喵。", "XhMutedText"))
        for kind, title in XHANGGE_SHORT_TERM_GROUPS:
            label = _xhangge_label(title, "XhSectionTitle")
            lst = QListWidget()
            lst.setObjectName("XhMemoryList")
            lst.setWordWrap(True)
            lst.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
            self.short_titles[kind] = label
            self.short_lists[kind] = lst
            lay.addWidget(label)
            lay.addWidget(lst, 1)
        self.short_status = _xhangge_label("", "XhMutedText")
        lay.addWidget(self.short_status)
        refresh_btn = _xhangge_btn("🔄 刷新喵")
        refresh_btn.clicked.connect(self.refresh_short_term)
        row = QHBoxLayout()
        row.addWidget(refresh_btn)
        row.addStretch(1)
        lay.addLayout(row)
        return page

    def _build_entity_page(self):
        page = QWidget()
        page.setObjectName("XhTabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(8)
        lay.addWidget(_xhangge_label(
            "双击「值」那一格就能改，改完会保存成「已确认」喵；删掉的信息雪花喵就不再记得了。",
            "XhMutedText"))
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setObjectName("XhMemoryTable")
        self.table.setHorizontalHeaderLabels(list(self.COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked
                                   | QAbstractItemView.EditTrigger.EditKeyPressed)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        for col, width in enumerate((90, 90, 220, 90, 56)):
            header.resizeSection(col, width)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        lay.addWidget(self.table, 3)

        self.edit_btn = _xhangge_btn("✏️ 改选中的值")
        self.edit_btn.clicked.connect(self._edit_selected)
        self.delete_btn = _xhangge_btn("🗑 删除选中的喵", "SettingsDangerBtn")
        self.delete_btn.clicked.connect(self.delete_selected)
        self.refresh_btn = _xhangge_btn("🔄 刷新喵")
        self.refresh_btn.clicked.connect(self.refresh_entities)
        row = QHBoxLayout()
        row.addWidget(self.edit_btn)
        row.addWidget(self.delete_btn)
        row.addWidget(self.refresh_btn)
        row.addStretch(1)
        lay.addLayout(row)
        self.entity_status = _xhangge_label("", "XhMutedText")
        lay.addWidget(self.entity_status)

        # ---- 冲突区 ----
        card = QFrame()
        card.setObjectName("SettingsCard")
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(14, 10, 14, 10)
        card_lay.setSpacing(6)
        title = QLabel("⚠️ 需要你拍板的冲突喵")
        title.setObjectName("SettingsCardTitle")
        card_lay.addWidget(title)
        self.conflict_box = QVBoxLayout()
        self.conflict_box.setSpacing(6)
        card_lay.addLayout(self.conflict_box)
        self.conflict_empty = _xhangge_label("没有冲突，雪花喵记得清清楚楚喵～", "SettingsHint")
        card_lay.addWidget(self.conflict_empty)
        lay.addWidget(card, 0)
        self.conflict_card = card
        return page

    # ---------------- 刷新 ----------------
    def refresh(self):
        if self.short_term_page is not None:
            self.refresh_short_term()
        self.refresh_entities()

    def refresh_short_term(self):
        if self.short_term_page is None:
            return
        data = None
        service = xhangge_memory_service()
        if service is not None:
            try:
                data = service.short_term(self.session_id)
            except Exception:
                data = None
        ok = isinstance(data, dict)
        for kind, title in XHANGGE_SHORT_TERM_GROUPS:
            lst = self.short_lists[kind]
            lst.clear()
            items = data.get(kind) if ok else None
            items = [i for i in (items or []) if isinstance(i, (dict, str))]
            self.short_titles[kind].setText(f"{title}（{len(items)}）" if ok else title)
            if not ok:
                self._placeholder(lst, XHANGGE_MEMORY_READ_FAIL)
                continue
            if not items:
                self._placeholder(lst, "这一类还空空的喵～")
                continue
            for entry in items:
                lst.addItem(QListWidgetItem(self._short_text(entry)))
        self.short_status.setText("" if ok else "记忆服务" + XHANGGE_MEMORY_READ_FAIL)

    @staticmethod
    def _short_text(entry):
        if isinstance(entry, str):
            return "• " + entry
        text = "• " + str(entry.get("text") or entry.get("content") or "")
        conf = entry.get("confidence")
        try:
            if conf is not None:
                text += f"（把握 {int(round(float(conf) * 100))}%）"
        except (TypeError, ValueError):
            pass
        return text

    @staticmethod
    def _placeholder(lst, text):
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        lst.addItem(item)

    def refresh_entities(self):
        rows, conflicts, ok = [], [], True
        service = xhangge_memory_service()
        try:
            entities = service.entities
            rows = [r for r in (entities.list_entities() or []) if isinstance(r, dict)]
            conflicts = [c for c in (entities.pending_conflicts() or []) if isinstance(c, dict)]
        except Exception:
            ok = False
            rows, conflicts = [], []
        self._rows = rows
        self._filling = True
        self.table.setRowCount(0)
        for r in rows:
            self._append_row(r)
        self._filling = False
        if not ok:
            self.entity_status.setText("实体记忆" + XHANGGE_MEMORY_READ_FAIL)
        elif not rows:
            self.entity_status.setText("雪花喵还没记住关于你的事情喵～")
        else:
            confirmed = sum(1 for r in rows if r.get("status") == "confirmed")
            self.entity_status.setText(f"一共 {len(rows)} 条，其中 {confirmed} 条已确认喵")
        self._fill_conflicts(conflicts, ok)
        self._update_buttons()

    def _append_row(self, r):
        row = self.table.rowCount()
        self.table.insertRow(row)
        value = r.get("value")
        status = str(r.get("status") or "")
        cells = (
            str(r.get("entity") or ""),
            str(r.get("key") or ""),
            "（解不开喵）" if value is None else str(value),
            XHANGGE_ENTITY_STATUS.get(status, status or "?"),
            str(r.get("count") if r.get("count") is not None else "—"),
            _xhangge_fmt_ts(r.get("last_seen")),
        )
        for col, text in enumerate(cells):
            item = QTableWidgetItem(text)
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            if col == self.COL_VALUE and value is not None:
                flags |= Qt.ItemFlag.ItemIsEditable
            item.setFlags(flags)
            if col == self.COL_VALUE:
                item.setToolTip(text)
            self.table.setItem(row, col, item)

    def _fill_conflicts(self, conflicts, ok):
        while self.conflict_box.count():
            item = self.conflict_box.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.conflict_rows = []
        for c in conflicts:
            frame = QFrame()
            frame.setObjectName("XhConflictRow")
            lay = QHBoxLayout(frame)
            lay.setContentsMargins(10, 6, 10, 6)
            current = c.get("current_value")
            text = (f"「{c.get('entity') or ''}」的「{c.get('key') or ''}」：现在记的是"
                    f"「{current if current not in (None, '') else '（没有）'}」，"
                    f"新听到的是「{c.get('value') if c.get('value') is not None else '？'}」")
            lay.addWidget(_xhangge_label(text, "XhBodyText"), 1)
            attr_id = c.get("id")
            new_btn = _xhangge_btn("用新值喵", "SettingsBtn")
            old_btn = _xhangge_btn("保留旧值喵")
            new_btn.clicked.connect(lambda _=False, a=attr_id: self.resolve(a, True))
            old_btn.clicked.connect(lambda _=False, a=attr_id: self.resolve(a, False))
            lay.addWidget(new_btn)
            lay.addWidget(old_btn)
            self.conflict_box.addWidget(frame)
            self.conflict_rows.append((attr_id, new_btn, old_btn))
        if not ok:
            self.conflict_empty.setText("冲突列表" + XHANGGE_MEMORY_READ_FAIL)
        else:
            self.conflict_empty.setText("没有冲突，雪花喵记得清清楚楚喵～")
        self.conflict_empty.setVisible(not conflicts)

    def _update_buttons(self):
        row = self._selected_row()
        has = row is not None
        self.delete_btn.setEnabled(has)
        self.edit_btn.setEnabled(has and self._rows[row].get("value") is not None)

    def _selected_row(self):
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        row = rows[0].row() if rows else self.table.currentRow()
        return row if 0 <= row < len(self._rows) else None

    # ---------------- 编辑 / 删除 / 冲突 ----------------
    def _edit_selected(self):
        row = self._selected_row()
        if row is not None:
            self.table.editItem(self.table.item(row, self.COL_VALUE))

    def _on_item_changed(self, item):
        if self._filling or item.column() != self.COL_VALUE:
            return
        row, text = item.row(), item.text()
        # 编辑器还没完全退出，延后一拍再保存并重画表格
        QTimer.singleShot(0, lambda: self.save_value(row, text))

    def save_value(self, row, value):
        """把第 row 行的值改成 value（经记忆服务 set 保存为已确认）。返回是否成功。"""
        if not (0 <= row < len(self._rows)):
            return False
        entry = self._rows[row]
        value = str(value or "").strip()
        if value == str(entry.get("value") or ""):
            return False
        if not value:
            self.refresh_entities()
            show_warning_dialog(self, "值不能是空的喵", "想让雪花喵忘掉这条，请用「🗑 删除选中的喵」～")
            return False
        ok = False
        service = xhangge_memory_service()
        try:
            ok = bool(service.entities.set(entry.get("entity"), entry.get("key"), value,
                                           source="manual"))
        except Exception:
            ok = False
        self.refresh_entities()
        if ok:
            self.entity_status.setText(f"「{entry.get('key')}」已经改好并确认喵 ✅")
        else:
            show_warning_dialog(self, "没保存上喵",
                                "格式好像不对（手机号、邮箱、生日要写规范），或者记忆库暂时打不开喵 😿")
        return ok

    def delete_selected(self):
        """删除选中的那条实体信息（先确认）。返回是否删了。"""
        row = self._selected_row()
        if row is None:
            return False
        entry = self._rows[row]
        if not show_confirm_dialog(
            self, "要删掉这条记忆吗喵？",
            f"「{entry.get('entity')}」的「{entry.get('key')}」：{entry.get('value') or ''}\n"
            "删掉之后雪花喵就不记得了喵，确定吗？",
        ):
            return False
        ok = False
        service = xhangge_memory_service()
        try:
            service.entities.delete(entry.get("entity"), entry.get("key"))
            ok = True
        except Exception:
            ok = False
        self.refresh_entities()
        if not ok:
            show_warning_dialog(self, "没删掉喵", "记忆库暂时打不开喵 😿，等一下再试试～")
        return ok

    def resolve(self, attr_id, accept_new):
        """冲突拍板：accept_new=True 用新值，False 保留旧值。返回是否成功。"""
        ok = False
        service = xhangge_memory_service()
        try:
            ok = bool(service.entities.resolve_conflict(attr_id, bool(accept_new)))
        except Exception:
            ok = False
        self.refresh_entities()
        if not ok:
            show_warning_dialog(self, "没处理成功喵", "这条冲突可能已经被处理过了，或者记忆库暂时打不开喵")
        return ok
