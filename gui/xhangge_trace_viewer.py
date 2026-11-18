# Author: xhangge
# This project is created by xhangge
"""
xhangge_trace_viewer —— 🧭 Agent 执行轨迹（思维链）的界面

1. XhanggeTraceCard：挂在某条回答气泡下面的可折叠小卡片。
   折叠时只有一行摘要：「▸ 🧭 plan_execute · 3 个 agent · 7 次工具调用 · 12.3s」
   展开后：路由信息（模式 / 单多 agent / 协作模式 / 参与 agent / 档位 / 理由与来源）
   + 一条条实时事件（步骤、派给谁、谁返回了什么、工具与耗时、评估、租约、推理折叠块）。
2. XhanggeTraceViewerDialog：完整查看器。左边运行列表（本会话 / 全部），
   顶上筛选（全文、agent、工具、事件类型、只看错误），右边时间线 + 选中事件的完整 JSON，
   可以「导出 JSON」。

分层：store（agent_runtime/trace.py 的 XhanggeTraceStore）由调用方传进来，
这里只调用它的查询接口，不 import 运行时模块。
所有来自轨迹的文字都按纯文本显示（工具输出里可能有 < > 之类，不能当 HTML 渲染）。
"""

import json
import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from gui.xhangge_avatars import xhangge_hand_cursor, xhangge_ibeam_cursor
from gui.xhangge_dialogs import show_ok_dialog, show_warning_dialog
from gui.xhangge_task_panel import (
    XHANGGE_STEP_STATUS,
    XhanggePanelDialog,
    xhangge_clip,
    xhangge_fmt_seconds,
)

# ============================================================
# 文案对照表
# ============================================================
XHANGGE_KIND_LABELS = {
    "run_start": "🚀 开始", "route": "🧭 路由", "plan": "🗺 计划", "replan": "🔁 重新规划",
    "step_start": "▶️ 步骤开始", "step_end": "🏁 步骤结束", "agent_input": "📨 派给 agent",
    "agent_output": "💬 agent 返回", "tool_call": "🔧 工具调用", "tool_result": "📦 工具结果",
    "evaluation": "🧪 评估", "lesson": "📒 经验教训", "lease": "🔐 租约",
    "reasoning": "💭 推理内容", "llm_call": "🤖 模型调用", "error": "❌ 错误", "run_end": "🏁 结束",
}
XHANGGE_MODE_LABELS = {
    "react": ("⚡", "边想边做"), "workflow": ("🧩", "固定流程"),
    "plan_execute": ("🧭", "规划执行"), "hybrid": ("🔀", "混合"),
}
XHANGGE_COLLAB_LABELS = {"linear": "接力", "parallel": "并行", "dynamic": "动态派发", "auto": "自动"}
XHANGGE_SOURCE_LABELS = {"rule": "规则层", "embedding": "向量层", "llm": "模型层", "default": "兜底"}
XHANGGE_RUN_STATUS = {
    "running": "🏃 进行中", "done": "✅ 完成", "error": "❌ 出错", "failed": "❌ 失败",
    "cancelled": "🚫 已取消",
}
XHANGGE_LEASE_LABELS = {
    "acquired": "拿到租约", "released": "释放租约", "wait": "等别人的租约", "wait_timeout": "等租约超时",
    "reuse_result": "复用已有结果", "degraded": "拿不到租约，无保护执行", "lost": "心跳丢失",
    "resume_checkpoint": "从检查点续跑", "committed": "提交结果", "commit_rejected": "提交被拒",
    "parallel_code": "并行改代码", "worktree_created": "建好工作树", "merge_conflict": "合并冲突",
    "idempotent_call": "幂等调用", "acquire_error": "获取租约出错", "heartbeat_error": "心跳出错",
    "commit_error": "提交出错", "idempotent_error": "幂等调用出错",
}
_XHANGGE_LEASE_ERRORS = {"acquire_error", "heartbeat_error", "commit_error", "idempotent_error",
                         "lost", "wait_timeout", "commit_rejected", "merge_conflict"}
# 错误行在三套主题里都用同一种醒目的红（和设置窗的危险按钮一致）
_XHANGGE_ERROR_COLOR = "#E5544B"
_XHANGGE_META_KEYS = ("id", "run_id", "kind", "ts", "agent", "tool", "step_id", "is_error",
                      "session_id", "goal")


def xhangge_flat_event(event):
    """把两种来源的事件统一成一个扁平 dict。

    - 运行时实时回调：{run_id, kind, ts, ...data}
    - 库里读出来的：{id, run_id, ts, kind, agent, tool, step_id, is_error, data: {...}}
    """
    if not isinstance(event, dict):
        return {}
    data = event.get("data")
    if isinstance(data, dict) and "kind" in event:
        flat = dict(data)
        for key in _XHANGGE_META_KEYS:
            if key in event and event[key] not in (None, ""):
                flat[key] = event[key]
    else:
        flat = dict(event)
    flat["is_error"] = bool(flat.get("is_error")) or flat.get("kind") == "error" or bool(
        flat.get("error"))
    return flat


def _xhangge_secs(value):
    try:
        return f"{float(value):.2f}".rstrip("0").rstrip(".") + "s"
    except (TypeError, ValueError):
        return ""


def _xhangge_hms(ts):
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "--:--:--"


def _xhangge_date_hm(ts):
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "--"


def xhangge_mode_text(execution):
    icon, label = XHANGGE_MODE_LABELS.get(str(execution or ""), ("🧭", ""))
    return f"{icon} {label}（{execution}）" if label else f"{icon} {execution or '未知'}"


def xhangge_describe_event(event):
    """一条事件 → (一行中文描述, 是否错误)。event 可以是原始事件或扁平事件。"""
    ev = xhangge_flat_event(event)
    g = ev.get
    kind = str(g("kind") or "")
    agent = str(g("agent") or "")
    is_error = bool(g("is_error"))
    if kind == "run_start":
        text = f"🚀 开始干活喵：{xhangge_clip(g('goal'), 60)}"
        if g("tier"):
            text += f"（档位 {g('tier')}）"
    elif kind == "route":
        layer = g("layer")
        if layer == "final":
            text = "🧭 路由决定：" + xhangge_mode_text(g("execution"))
            if g("multi_agent"):
                text += " · 多 agent " + XHANGGE_COLLAB_LABELS.get(g("collab_mode"), str(g("collab_mode")))
            text += f"（{XHANGGE_SOURCE_LABELS.get(g('source'), g('source') or '?')}）"
            if g("reason"):
                text += "：" + xhangge_clip(g("reason"), 60)
        elif layer == "rule":
            text = "📏 规则层：" + ("命中" if g("hit") else "没命中")
            if g("complexity"):
                text += f" · 复杂度 {g('complexity')}"
            if g("workflow"):
                text += f" · 流程 {g('workflow')}"
        elif layer == "embedding":
            if g("skipped"):
                text = "🧲 向量层跳过：" + xhangge_clip(g("reason"), 50)
            else:
                names = [str(t.get("name")) for t in (g("top") or []) if isinstance(t, dict)]
                text = "🧲 向量层：" + ("有把握" if g("confident") else "没把握")
                if names:
                    text += " · " + "、".join(names[:3])
        elif layer == "llm":
            text = "🤖 模型层路由：" + ("给出了方案" if g("ok") else "没给出可用方案")
        else:
            text = f"🧭 路由：{layer or '?'}"
    elif kind == "plan":
        steps = g("steps") or g("dispatch") or []
        if g("workflow"):
            text = f"🧩 流程「{g('workflow')}」"
            if steps:
                text += f"：{len(steps)} 步"
            if g("subflow"):
                text += f" · 子流程 {g('subflow')}"
            if g("outline"):
                text += " · 大纲 " + xhangge_clip("、".join(map(str, g("outline"))), 40)
        elif g("mode") == "dynamic":
            text = f"🗺 动态派发第 {g('round') or '?'} 轮：{len(steps)} 个任务"
            if g("done"):
                text += "（准备收尾）"
            if g("reason"):
                text += " · " + xhangge_clip(g("reason"), 40)
        else:
            text = f"🗺 计划 v{g('version') or 1}：{len(steps)} 步"
            if g("mode"):
                text += f"（{XHANGGE_COLLAB_LABELS.get(g('mode'), g('mode'))}）"
    elif kind == "replan":
        if g("accepted") is False:
            text = "🔁 新计划没被采纳：" + xhangge_clip(g("reason"), 60)
        else:
            text = f"🔁 重新规划 v{g('version') or '?'}：" + xhangge_clip(g("reason"), 60)
            if g("added"):
                text += " · 新增 " + ", ".join(map(str, g("added")))
    elif kind == "step_start":
        text = f"▶️ {g('step_id') or '?'} 开始 · {agent or 'general'}"
        if g("description"):
            text += "：" + xhangge_clip(g("description"), 50)
        if g("depends_on"):
            text += "（依赖 " + ", ".join(map(str, g("depends_on"))) + "）"
    elif kind == "step_end":
        status = str(g("status") or "")
        label = XHANGGE_STEP_STATUS.get(status, (status, ""))[0]
        text = f"{label} · {g('step_id') or '?'}"
        if agent:
            text += f" · {agent}"
        if g("attempts"):
            text += f" · 尝试 {g('attempts')} 次"
        if g("error"):
            text += " · " + xhangge_clip(g("error"), 50)
        is_error = is_error or status == "failed"
    elif kind == "agent_input":
        task = g("task_preview") or g("task") or g("user_text") or ""
        text = f"📨 派给 {agent or '?'}：" + xhangge_clip(task, 60)
    elif kind == "agent_output":
        out = g("output_preview") or g("text") or ""
        text = f"💬 {agent or '?'} 返回：" + xhangge_clip(out, 60)
        if g("seconds") is not None:
            text += f"（{_xhangge_secs(g('seconds'))}）"
    elif kind == "tool_call":
        tool = g("tool") or "tool"
        if g("hitl"):
            text = f"🙋 {tool} 需要你点头：" + ("同意了喵" if g("approved") else "被拒绝了喵")
            if g("target"):
                text += " · " + xhangge_clip(g("target"), 40)
        else:
            text = f"🔧 {agent or '?'} 调用 {tool}"
            args = g("args")
            if args:
                text += " · " + xhangge_clip(json.dumps(args, ensure_ascii=False, default=str), 50)
    elif kind == "tool_result":
        tool = g("tool") or "tool"
        secs = _xhangge_secs(g("seconds"))
        if g("error"):
            text = f"❌ {tool} 出错" + (f"（{secs}）" if secs else "") + "：" + xhangge_clip(g("error"), 60)
        else:
            text = f"📦 {tool} 返回" + (f"（{secs}）" if secs else "") + "：" + xhangge_clip(g("preview"), 60)
    elif kind == "evaluation":
        text = f"🧪 评估 {g('step_id') or ''}：" + ("通过喵" if g("passed") else "没通过喵")
        if g("score") is not None:
            text += f" · 分数 {g('score')}"
        if g("feedback"):
            text += " · " + xhangge_clip(g("feedback"), 50)
        is_error = is_error or g("passed") is False
    elif kind == "lesson":
        text = "📒 记下经验" + ("" if g("stored", True) else "（重复了，没再存）") + "："
        text += xhangge_clip(g("scene") or g("fix") or g("error") or "", 60)
    elif kind == "lease":
        action = str(g("action") or "")
        text = "🔐 租约 · " + XHANGGE_LEASE_LABELS.get(action, action or "?")
        if g("step_id"):
            text += f" · {g('step_id')}"
        if g("mode"):
            text += f" · {g('mode')}"
        if g("reason") or g("message"):
            text += " · " + xhangge_clip(g("reason") or g("message"), 50)
        is_error = is_error or action in _XHANGGE_LEASE_ERRORS
    elif kind == "reasoning":
        text = f"💭 推理内容（{len(str(g('text') or ''))} 字）"
        if g("purpose"):
            text += f" · {g('purpose')}"
    elif kind == "llm_call":
        text = f"🤖 模型调用 {g('purpose') or ''}".rstrip()
        if g("seconds") is not None:
            text += f"（{_xhangge_secs(g('seconds'))}）"
    elif kind == "error":
        text = f"❌ 出错（{g('where') or '?'}）：" + xhangge_clip(g("message"), 80)
        is_error = True
    elif kind == "run_end":
        status = str(g("status") or "")
        text = "🏁 结束：" + XHANGGE_RUN_STATUS.get(status, status or "?")
        is_error = is_error or status in ("error", "failed")
    else:
        text = f"• {kind or '未知事件'}"
    return text, is_error


def _xhangge_plain_label(text, object_name):
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def _xhangge_fold_btn(text):
    btn = QPushButton(text)
    btn.setObjectName("XhTraceFoldBtn")
    btn.setFlat(True)
    btn.setCursor(xhangge_hand_cursor())
    return btn


# ============================================================
# 回答气泡下方的可折叠轨迹卡片
# ============================================================
class XhanggeTraceCard(QFrame):
    """XhanggeTraceCard(run_info: dict | None = None, parent=None)

    公开方法：set_run_info(dict)、add_event(dict)、load_from_store(store, run_id) -> bool、
             set_expanded(bool)、toggle()、is_expanded()、summary_text()
    信号：open_viewer(str run_id) —— 点「在查看器里打开」时发出
    """

    open_viewer = Signal(str)

    MAX_LINES = 200          # 卡片里最多画多少行，再多就请去查看器看
    REASONING_HEIGHT = 160

    def __init__(self, run_info=None, parent=None):
        super().__init__(parent)
        self.setObjectName("XhTraceCard")
        self.run_id = None
        self._info = {}
        self._agents = []
        self._tool_calls = 0
        self._started = None
        self._finished = None
        self._last_ts = None
        self._status = None
        self._events = []
        self._seen_ids = set()
        self._hidden_lines = 0
        self._expanded = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 8)
        layout.setSpacing(4)
        self.header_btn = QPushButton("")
        self.header_btn.setObjectName("XhTraceCardHeader")
        self.header_btn.setFlat(True)
        self.header_btn.setCursor(xhangge_hand_cursor())
        self.header_btn.clicked.connect(self.toggle)
        layout.addWidget(self.header_btn)

        self.body = QFrame()
        self.body.setObjectName("XhTraceCardBody")
        body = QVBoxLayout(self.body)
        body.setContentsMargins(6, 0, 6, 0)
        body.setSpacing(3)
        self.info_label = _xhangge_plain_label("", "XhTraceInfo")
        body.addWidget(self.info_label)
        self._events_box = QVBoxLayout()
        self._events_box.setSpacing(2)
        body.addLayout(self._events_box)
        self.overflow_label = _xhangge_plain_label("", "XhMutedText")
        self.overflow_label.setVisible(False)
        body.addWidget(self.overflow_label)
        self.open_btn = QPushButton("🔍 在轨迹查看器里看完整内容喵")
        self.open_btn.setObjectName("SettingsGhostBtn")
        self.open_btn.setCursor(xhangge_hand_cursor())
        self.open_btn.clicked.connect(self._emit_open)
        self.open_btn.setEnabled(False)
        row = QHBoxLayout()
        row.addWidget(self.open_btn)
        row.addStretch(1)
        body.addLayout(row)
        self.body.setVisible(False)
        layout.addWidget(self.body)

        if run_info:
            self.set_run_info(run_info)
        self._refresh_header()

    # ---------------- 对外 ----------------
    def set_run_info(self, run_info):
        """设置/合并路由信息。接受路由 dict（execution/agents/...）或库里的 run 行（带 route）。"""
        if not isinstance(run_info, dict):
            return
        info = dict(run_info)
        route = info.pop("route", None)
        if isinstance(route, dict):
            # 档位以路由实际选的为准（run 行里的 tier 是用户选的上限）
            info = {**{k: v for k, v in info.items() if v not in (None, "")}, **route}
        if "mode" in info and "execution" not in info:
            info["execution"] = info["mode"]
        self._info.update({k: v for k, v in info.items() if v is not None})
        if info.get("run_id"):
            self.run_id = str(info["run_id"])
            self.open_btn.setEnabled(True)
        for agent in info.get("agents") or []:
            self._note_agent(agent)
        if info.get("started_at"):
            self._started = float(info["started_at"])
        if info.get("finished_at"):
            self._finished = float(info["finished_at"])
        if info.get("status"):
            self._status = str(info["status"])
        self._refresh_info()
        self._refresh_header()

    def add_event(self, event):
        """实时追加一条事件（运行时回调或库里读出来的都行）。"""
        ev = xhangge_flat_event(event)
        if not ev:
            return
        if ev.get("id") is not None:
            if ev["id"] in self._seen_ids:
                return
            self._seen_ids.add(ev["id"])
        if self.run_id is None and ev.get("run_id"):
            self.run_id = str(ev["run_id"])
            self.open_btn.setEnabled(True)
        self._events.append(ev)
        kind = ev.get("kind")
        ts = ev.get("ts")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        if ts is not None:
            self._last_ts = ts if self._last_ts is None else max(self._last_ts, ts)
        if ev.get("agent"):
            self._note_agent(ev["agent"])
        if kind == "run_start":
            if ts is not None and self._started is None:
                self._started = ts
            self._status = self._status or "running"
            if ev.get("tier") and "tier" not in self._info:
                self._info["tier"] = ev["tier"]
            self._refresh_info()
        elif kind == "route" and ev.get("layer") == "final":
            self.set_run_info({k: v for k, v in ev.items()
                               if k not in ("kind", "ts", "id", "layer", "is_error")})
        elif kind == "tool_call" and not ev.get("hitl"):
            self._tool_calls += 1
        elif kind == "run_end":
            if ts is not None:
                self._finished = ts
            self._status = str(ev.get("status") or "done")
        self._add_line(ev)
        self._refresh_header()

    def load_from_store(self, store, run_id):
        """应用重启后：从轨迹库把这次运行恢复出来。成功返回 True。"""
        self._reset()
        self.run_id = str(run_id) if run_id else None
        self.open_btn.setEnabled(bool(self.run_id))
        try:
            run = store.get_run(run_id)
            events = store.get_events(run_id)
        except Exception:
            self.info_label.setText("暂时读不到这次的轨迹喵 😿")
            self._refresh_header()
            return False
        if run is None:
            self.info_label.setText("这次运行的轨迹已经找不到了喵（可能被清理了）")
            self._refresh_header()
            return False
        self.set_run_info(run)
        for ev in events:
            self.add_event(ev)
        # 库里的 run 行才是最终状态（run_end 事件可能缺失）
        if run.get("status"):
            self._status = str(run["status"])
        if run.get("finished_at"):
            self._finished = float(run["finished_at"])
        self._refresh_header()
        return True

    def set_expanded(self, expanded):
        self._expanded = bool(expanded)
        self.body.setVisible(self._expanded)
        self._refresh_header()

    def toggle(self):
        self.set_expanded(not self._expanded)

    def is_expanded(self):
        return self._expanded

    @property
    def tool_call_count(self):
        return self._tool_calls

    @property
    def agents(self):
        return list(self._agents)

    def events(self):
        return [dict(e) for e in self._events]

    # ---------------- 内部 ----------------
    def _reset(self):
        self._info = {}
        self._agents = []
        self._tool_calls = 0
        self._started = self._finished = self._last_ts = None
        self._status = None
        self._events = []
        self._seen_ids = set()
        self._hidden_lines = 0
        while self._events_box.count():
            item = self._events_box.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.overflow_label.setVisible(False)
        self.info_label.setText("")

    def _note_agent(self, agent):
        agent = str(agent or "").strip()
        if agent and agent not in self._agents:
            self._agents.append(agent)

    def _duration(self):
        if self._started is None:
            return None
        end = self._finished or self._last_ts
        return None if end is None else max(0.0, end - self._started)

    def summary_text(self):
        """折叠时那一行摘要（不含 ▸/▾ 箭头）。"""
        execution = self._info.get("execution")
        if not execution and not self._events:
            return "🧭 执行轨迹 · 准备中喵…"
        icon = XHANGGE_MODE_LABELS.get(str(execution or ""), ("🧭", ""))[0]
        parts = [f"{icon} {execution or '执行轨迹'}",
                 f"{len(self._agents)} 个 agent",
                 f"{self._tool_calls} 次工具调用"]
        duration = self._duration()
        if duration is not None:
            parts.append(xhangge_fmt_seconds(duration))
        text = " · ".join(parts)
        if self._status in (None, "running"):
            text += " · 进行中喵…"
        elif self._status in ("error", "failed"):
            text += " · ❌ 出错了"
        elif self._status == "cancelled":
            text += " · 🚫 已停止"
        return text

    def _refresh_header(self):
        arrow = "▾" if self._expanded else "▸"
        self.header_btn.setText(f"{arrow} {self.summary_text()}")
        self.header_btn.setToolTip("点一下收起喵" if self._expanded else "点一下展开看雪花喵是怎么想的喵")

    def _refresh_info(self):
        info = self._info
        lines = []
        if info.get("execution"):
            line = "模式：" + xhangge_mode_text(info["execution"])
            if info.get("workflow"):
                line += f" · 流程「{info['workflow']}」"
            lines.append(line)
        if "multi_agent" in info:
            if info.get("multi_agent"):
                collab = info.get("collab_mode") or "linear"
                lines.append(f"协作：👥 多 agent · {XHANGGE_COLLAB_LABELS.get(collab, collab)}（{collab}）")
            else:
                lines.append("协作：🐱 单 agent")
        if self._agents:
            lines.append("参与 agent：" + "、".join(self._agents))
        if info.get("tier"):
            lines.append(f"档位：{info['tier']}" + (" · 关键步骤会评估" if info.get("reflection") else ""))
        if info.get("reason") or info.get("source"):
            source = XHANGGE_SOURCE_LABELS.get(info.get("source"), info.get("source") or "?")
            lines.append(f"路由理由：{info.get('reason') or '（没写理由）'}（来源：{source}）")
        self.info_label.setText("\n".join(lines))
        self.info_label.setVisible(bool(lines))

    def _add_line(self, ev):
        if self._events_box.count() >= self.MAX_LINES:
            self._hidden_lines += 1
            self.overflow_label.setText(f"…还有 {self._hidden_lines} 条，去查看器里看全部喵")
            self.overflow_label.setVisible(True)
            return
        text, is_error = xhangge_describe_event(ev)
        if ev.get("kind") == "reasoning":
            self._events_box.addWidget(self._reasoning_block(text, str(ev.get("text") or "")))
            return
        label = _xhangge_plain_label(text, "XhTraceEventError" if is_error else "XhTraceEventLine")
        label.setToolTip(f"{_xhangge_hms(ev.get('ts'))} · {XHANGGE_KIND_LABELS.get(ev.get('kind'), ev.get('kind'))}")
        self._events_box.addWidget(label)

    def _reasoning_block(self, title, content):
        """推理内容默认折起来：一个小按钮，点开才显示全文。"""
        box = QWidget()
        box.setObjectName("XhPanelBody")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        btn = _xhangge_fold_btn(f"{title} ▸ 点开看看喵")
        text = QPlainTextEdit()
        text.setObjectName("XhTraceReasoning")
        text.setReadOnly(True)
        text.setPlainText(content)
        text.setMaximumHeight(self.REASONING_HEIGHT)
        text.setVisible(False)

        def flip():
            show = not text.isVisible()
            text.setVisible(show)
            btn.setText(f"{title} {'▾ 收起喵' if show else '▸ 点开看看喵'}")

        btn.clicked.connect(flip)
        lay.addWidget(btn)
        lay.addWidget(text)
        return box

    def _emit_open(self):
        if self.run_id:
            self.open_viewer.emit(self.run_id)


# ============================================================
# 完整轨迹查看器
# ============================================================
class XhanggeTraceViewerDialog(XhanggePanelDialog):
    """XhanggeTraceViewerDialog(parent, store, session_id=None, run_id=None)

    公开方法：refresh()、set_scope("session" | "all")、select_run(run_id) -> bool、
             current_run_id()、timeline_events()、export_json(path=None) -> str | None
    """

    RUN_LIMIT = 200
    SEARCH_LIMIT = 2000

    def __init__(self, parent, store, session_id=None, run_id=None):
        super().__init__(parent, "🧭 执行轨迹喵", "雪花喵每一步是怎么想、怎么做的都在这里喵",
                         modal=False, size=(1080, 680), min_size=(820, 520))
        self.store = store
        self.session_id = session_id
        self._requested_run = run_id
        self._hits = {}              # run_id -> [命中的事件]（有筛选时）
        self._timeline = []          # 当前时间线上的扁平事件
        self._run_cache = {}         # run_id -> run 行
        self._build_ui()
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.refresh)
        self.set_scope("session" if session_id is not None else "all", refresh=False)
        self._reload_choices()
        self.refresh()
        if run_id and not self.select_run(run_id) and session_id is not None:
            # 指定的运行不在本会话里：切到全部再找一次
            self.set_scope("all")
            self.select_run(run_id)
        self._requested_run = None

    # ---------------- 界面 ----------------
    def _build_ui(self):
        lay = self.body_layout
        # ---- 顶部筛选 ----
        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("🔍 全文搜索（事件内容 / 运行目标）喵")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setCursor(xhangge_ibeam_cursor())
        self.search_edit.textChanged.connect(lambda *_: self._search_timer.start())
        self.search_edit.returnPressed.connect(self.refresh)
        filters.addWidget(self.search_edit, 1)
        self.agent_combo = self._combo("全部 agent")
        self.tool_combo = self._combo("全部工具")
        self.kind_combo = self._combo("全部事件类型")
        for kind, label in XHANGGE_KIND_LABELS.items():
            self.kind_combo.addItem(f"{label}（{kind}）", kind)
        for combo in (self.agent_combo, self.tool_combo, self.kind_combo):
            combo.currentIndexChanged.connect(lambda *_: self.refresh())
            filters.addWidget(combo)
        self.errors_check = QCheckBox("只看错误喵")
        self.errors_check.setCursor(xhangge_hand_cursor())
        self.errors_check.toggled.connect(lambda *_: self.refresh())
        filters.addWidget(self.errors_check)
        self.reset_btn = QPushButton("清空筛选")
        self.reset_btn.setObjectName("SettingsGhostBtn")
        self.reset_btn.setCursor(xhangge_hand_cursor())
        self.reset_btn.clicked.connect(self.reset_filters)
        filters.addWidget(self.reset_btn)
        lay.addLayout(filters)

        # ---- 中间：运行列表 | 时间线 / JSON ----
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("XhSplitter")
        left = QWidget()
        left.setObjectName("XhPanelBody")
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)
        scope_row = QHBoxLayout()
        self.scope_session_btn = self._scope_btn("🐱 本会话喵")
        self.scope_all_btn = self._scope_btn("🌐 全部喵")
        self._scope_group = QButtonGroup(self)
        self._scope_group.setExclusive(True)
        self._scope_group.addButton(self.scope_session_btn)
        self._scope_group.addButton(self.scope_all_btn)
        self.scope_session_btn.clicked.connect(lambda: self.set_scope("session"))
        self.scope_all_btn.clicked.connect(lambda: self.set_scope("all"))
        self.scope_session_btn.setEnabled(self.session_id is not None)
        scope_row.addWidget(self.scope_session_btn)
        scope_row.addWidget(self.scope_all_btn)
        scope_row.addStretch(1)
        left_lay.addLayout(scope_row)
        self.run_list = QListWidget()
        self.run_list.setObjectName("XhTraceRunList")
        self.run_list.setCursor(xhangge_hand_cursor())
        self.run_list.setWordWrap(True)
        self.run_list.currentRowChanged.connect(self._on_run_changed)
        left_lay.addWidget(self.run_list, 1)
        self.run_count_label = _xhangge_plain_label("", "XhMutedText")
        left_lay.addWidget(self.run_count_label)
        splitter.addWidget(left)

        right = QSplitter(Qt.Orientation.Vertical)
        right.setObjectName("XhSplitter")
        self.timeline = QListWidget()
        self.timeline.setObjectName("XhTraceTimeline")
        self.timeline.setCursor(xhangge_hand_cursor())
        self.timeline.currentRowChanged.connect(self._on_event_changed)
        right.addWidget(self.timeline)
        self.detail_edit = QPlainTextEdit()
        self.detail_edit.setObjectName("XhTraceJson")
        self.detail_edit.setReadOnly(True)
        self.detail_edit.setPlaceholderText("选中一条事件，这里显示它的完整 JSON 喵")
        right.addWidget(self.detail_edit)
        right.setSizes([380, 220])
        splitter.addWidget(right)
        splitter.setSizes([300, 760])
        lay.addWidget(splitter, 1)

        # ---- 底部 ----
        bottom = QHBoxLayout()
        self.status_label = _xhangge_plain_label("", "XhMutedText")
        bottom.addWidget(self.status_label, 1)
        self.refresh_btn = QPushButton("🔄 刷新喵")
        self.refresh_btn.setObjectName("SettingsGhostBtn")
        self.refresh_btn.setCursor(xhangge_hand_cursor())
        self.refresh_btn.clicked.connect(self._on_refresh_clicked)
        bottom.addWidget(self.refresh_btn)
        self.export_btn = QPushButton("📤 导出 JSON 喵")
        self.export_btn.setObjectName("SettingsBtn")
        self.export_btn.setCursor(xhangge_hand_cursor())
        self.export_btn.clicked.connect(lambda: self.export_json())
        bottom.addWidget(self.export_btn)
        lay.addLayout(bottom)

    @staticmethod
    def _combo(all_text):
        combo = QComboBox()
        combo.setCursor(xhangge_hand_cursor())
        combo.addItem(all_text, "")
        combo.setMinimumWidth(120)
        return combo

    @staticmethod
    def _scope_btn(text):
        btn = QPushButton(text)
        btn.setObjectName("XhScopeBtn")
        btn.setCheckable(True)
        btn.setCursor(xhangge_hand_cursor())
        return btn

    # ---------------- 范围 / 筛选 ----------------
    def set_scope(self, scope, refresh=True):
        """切换「本会话 / 全部」。没有会话 id 时只能看全部。"""
        if scope == "session" and self.session_id is None:
            scope = "all"
        self._scope = scope
        self.scope_session_btn.setChecked(scope == "session")
        self.scope_all_btn.setChecked(scope == "all")
        if refresh:
            self._reload_choices()
            self.refresh()

    def _scope_sid(self):
        return self.session_id if self._scope == "session" else None

    def _reload_choices(self):
        """按当前范围收集出现过的 agent / 工具名，填进两个下拉框（保留原选择）。"""
        agents, tools = set(), set()
        try:
            for ev in self.store.search(session_id=self._scope_sid(), limit=5000):
                if ev.get("agent"):
                    agents.add(str(ev["agent"]))
                if ev.get("tool"):
                    tools.add(str(ev["tool"]))
        except Exception:
            pass
        for combo, values in ((self.agent_combo, agents), (self.tool_combo, tools)):
            keep = combo.currentData()
            combo.blockSignals(True)
            while combo.count() > 1:
                combo.removeItem(1)
            for value in sorted(values):
                combo.addItem(value, value)
            index = combo.findData(keep) if keep else 0
            combo.setCurrentIndex(max(0, index))
            combo.blockSignals(False)

    def _filters(self):
        return {
            "text": self.search_edit.text().strip(),
            "agent": self.agent_combo.currentData() or None,
            "tool": self.tool_combo.currentData() or None,
            "kind": self.kind_combo.currentData() or None,
            "errors_only": self.errors_check.isChecked(),
        }

    def _has_filters(self):
        f = self._filters()
        return bool(f["text"] or f["agent"] or f["tool"] or f["kind"] or f["errors_only"])

    def reset_filters(self):
        widgets = (self.search_edit, self.agent_combo, self.tool_combo, self.kind_combo,
                   self.errors_check)
        for w in widgets:
            w.blockSignals(True)
        self.search_edit.clear()
        for combo in (self.agent_combo, self.tool_combo, self.kind_combo):
            combo.setCurrentIndex(0)
        self.errors_check.setChecked(False)
        for w in widgets:
            w.blockSignals(False)
        self.refresh()

    # ---------------- 刷新 ----------------
    def _on_refresh_clicked(self):
        self._reload_choices()
        self.refresh()

    def refresh(self):
        """按范围 + 筛选重新列出运行；尽量保持原来选中的那次运行。"""
        self._search_timer.stop()
        keep = self.current_run_id() or self._requested_run
        sid = self._scope_sid()
        try:
            runs = self.store.list_runs(session_id=sid, limit=self.RUN_LIMIT)
            self._hits = {}
            if self._has_filters():
                for ev in self.store.search(session_id=sid, limit=self.SEARCH_LIMIT, **self._filters()):
                    self._hits.setdefault(ev.get("run_id"), []).append(ev)
                runs = [r for r in runs if r.get("run_id") in self._hits]
        except Exception as error:
            self.run_list.clear()
            self.timeline.clear()
            self._timeline = []
            self.status_label.setText(f"暂时读不到轨迹喵 😿（{type(error).__name__}）")
            return
        self._run_cache = {r["run_id"]: r for r in runs}
        self.run_list.blockSignals(True)
        self.run_list.clear()
        for run in runs:
            item = QListWidgetItem(self._run_text(run))
            item.setData(Qt.ItemDataRole.UserRole, run["run_id"])
            item.setToolTip(f"{run.get('goal') or ''}\nrun_id：{run['run_id']}")
            if run.get("status") in ("error", "failed"):
                item.setForeground(QBrush(QColor(_XHANGGE_ERROR_COLOR)))
            self.run_list.addItem(item)
        self.run_list.blockSignals(False)
        scope_text = "本会话" if self._scope == "session" else "全部"
        if runs:
            self.run_count_label.setText(f"{scope_text}共 {len(runs)} 次运行喵"
                                         + ("（已筛选）" if self._has_filters() else ""))
        else:
            self.run_count_label.setText("没有符合条件的运行喵～" if self._has_filters()
                                         else f"{scope_text}还没有轨迹喵～")
        if not (keep and self.select_run(keep)):
            if runs:
                self.select_run(runs[0]["run_id"])
            else:
                self._on_run_changed(-1)

    def _run_text(self, run):
        route = run.get("route") or {}
        status = XHANGGE_RUN_STATUS.get(run.get("status"), run.get("status") or "?")
        bits = [_xhangge_date_hm(run.get("started_at")), status]
        if route.get("execution"):
            bits.append(str(route["execution"]))
        hits = self._hits.get(run.get("run_id"))
        if hits:
            bits.append(f"命中 {len(hits)}")
        return f"{xhangge_clip(run.get('goal') or '（没有目标）', 30)}\n" + " · ".join(bits)

    def select_run(self, run_id):
        for row in range(self.run_list.count()):
            if self.run_list.item(row).data(Qt.ItemDataRole.UserRole) == run_id:
                if self.run_list.currentRow() == row:
                    self._on_run_changed(row)
                else:
                    self.run_list.setCurrentRow(row)
                return True
        return False

    def current_run_id(self):
        item = self.run_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def timeline_events(self):
        return [dict(e) for e in self._timeline]

    # ---------------- 时间线 / 详情 ----------------
    def _on_run_changed(self, row):
        self.timeline.blockSignals(True)
        self.timeline.clear()
        self.timeline.blockSignals(False)
        self._timeline = []
        run_id = self.current_run_id() if row >= 0 else None
        self.export_btn.setEnabled(run_id is not None)
        if run_id is None:
            self.detail_edit.setPlainText("")
            self.status_label.setText("选一次运行看看喵～")
            return
        try:
            if self._has_filters():
                events = sorted(self._hits.get(run_id, []), key=lambda e: e.get("id") or 0)
            else:
                events = self.store.get_events(run_id)
        except Exception as error:
            self.status_label.setText(f"暂时读不到这次运行的事件喵 😿（{type(error).__name__}）")
            return
        self._timeline = [xhangge_flat_event(e) for e in events]
        for ev in self._timeline:
            text, is_error = xhangge_describe_event(ev)
            item = QListWidgetItem(f"[{_xhangge_hms(ev.get('ts'))}] {text}")
            item.setToolTip(XHANGGE_KIND_LABELS.get(ev.get("kind"), str(ev.get("kind"))))
            if is_error:
                item.setForeground(QBrush(QColor(_XHANGGE_ERROR_COLOR)))
            self.timeline.addItem(item)
        run = self._run_cache.get(run_id) or {}
        self.detail_edit.setPlainText(json.dumps(run, ensure_ascii=False, indent=2, default=str))
        errors = sum(1 for e in self._timeline if e.get("is_error"))
        text = f"这次运行有 {len(self._timeline)} 条事件"
        if self._has_filters():
            text = f"筛选后剩 {len(self._timeline)} 条事件"
        if errors:
            text += f"，其中 {errors} 条出错"
        self.status_label.setText(text + "喵")

    def _on_event_changed(self, row):
        if 0 <= row < len(self._timeline):
            self.detail_edit.setPlainText(
                json.dumps(self._timeline[row], ensure_ascii=False, indent=2, default=str))

    # ---------------- 导出 ----------------
    def export_json(self, path=None):
        """把当前选中的运行导出为 JSON 文件。path 为空时弹出保存框。返回保存路径或 None。"""
        run_id = self.current_run_id()
        if run_id is None:
            show_warning_dialog(self, "先选一次运行喵", "左边选中一次运行，再点导出喵～")
            return None
        if not path:
            path, _ = QFileDialog.getSaveFileName(
                self, "导出轨迹 JSON 喵", f"snowcat-trace-{run_id}.json", "JSON 文件 (*.json)")
            if not path:
                return None
        try:
            payload = self.store.export_json(run_id)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except Exception as error:
            show_warning_dialog(self, "导出失败喵", f"没能写进这个位置喵 😿\n{type(error).__name__}: {error}")
            return None
        show_ok_dialog(self, "导出好啦喵", f"轨迹已经存到：\n{path}")
        return path
