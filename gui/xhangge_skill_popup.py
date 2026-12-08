# Author: xhangge
# This project is created by xhangge
"""
xhangge_skill_popup —— 输入框开头打「/」时弹出的 skill 提示框

长相：输入框上方一张圆角小卡片，一行一个候选：
    /doc   📄 普通学习文档喵：把本会话聊过的内容整理成复习资料
    /python-basics   Python 基础教学脚手架……

为什么做成聊天区的"子控件"，而不是独立的弹出小窗口：
独立弹窗（Qt.Popup）会把键盘抢走，用户就没法继续往输入框里打字了。
做成浮在聊天区上面的子控件，焦点一直留在输入框里，
↑↓ / 回车 / Tab / Esc 由输入框转交给这里处理。
"""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QListWidget, QListWidgetItem, QVBoxLayout

from gui.xhangge_avatars import xhangge_hand_cursor
from services.xhangge_skill_registry import (
    xhangge_skill_short_desc,
    xhangge_skill_source_label,
)


class XhanggeSkillPopup(QFrame):
    """「/」提示框：显示候选 skill，选中（点击 / 回车 / Tab）后发出 skill_chosen(名字)。"""

    skill_chosen = Signal(str)

    _ROW_HEIGHT = 30   # 每行高度（和 QSS 里 item 的上下内边距配套）
    _MARGIN = 6

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("XhSkillPopup")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(self._MARGIN, self._MARGIN, self._MARGIN, self._MARGIN)
        self.list = QListWidget()
        self.list.setObjectName("XhSkillPopupList")
        self.list.setCursor(xhangge_hand_cursor())
        # 列表不接焦点：点它的时候输入框也不会失去焦点，可以接着打字
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.itemClicked.connect(self._on_item_clicked)
        layout.addWidget(self.list)
        self.hide()

    def set_entries(self, entries):
        """换一批候选（XhanggeSkillEntry 列表），默认选中第一个。返回有没有候选。"""
        self.list.clear()
        for entry in entries:
            desc = xhangge_skill_short_desc(entry, 46)
            item = QListWidgetItem(f"/{entry.name}" + (f"   {desc}" if desc else ""))
            item.setData(Qt.ItemDataRole.UserRole, entry.name)
            item.setToolTip(f"{xhangge_skill_source_label(entry)}\n{entry.description}".strip())
            item.setSizeHint(QSize(0, self._ROW_HEIGHT))
            self.list.addItem(item)
        if entries:
            self.list.setCurrentRow(0)
        return bool(entries)

    def names(self):
        """当前显示的候选名字（按显示顺序）。"""
        return [self.list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.list.count())]

    def move_selection(self, step):
        """↑↓ 换选中项，到头了绕回另一头。"""
        count = self.list.count()
        if count:
            self.list.setCurrentRow((self.list.currentRow() + step) % count)

    def current_name(self):
        """当前选中的 skill 名；没有选中返回 None。"""
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def preferred_height(self):
        """按行数算需要多高（行数本身已被限制在 3 或 8 以内）。"""
        return self.list.count() * self._ROW_HEIGHT + 2 * self._MARGIN + 8

    def _on_item_clicked(self, item):
        name = item.data(Qt.ItemDataRole.UserRole)
        if name:
            self.skill_chosen.emit(name)
