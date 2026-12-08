"""新增界面组件回归：轨迹卡片/查看器、后台任务面板、记忆管理窗、设置窗记忆页、主窗口接线。"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from gui.xhangge_themes import XHANGGE_THEMES

_APP = QApplication.instance() or QApplication([])


def _wait(predicate, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        _APP.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class NewWidgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _store_with_run(self):
        from agent_runtime.trace import XhanggeTraceStore

        store = XhanggeTraceStore(self.dir / "trace.db")
        store.start_run("run-1", 7, "写一篇作文", "general", "high")
        store.add_event("run-1", "route", {"execution": "plan_execute", "reason": "多步任务"})
        store.add_event("run-1", "tool_call", {"tool": "xhangge_read_file", "agent": "writing",
                                               "args": {"path": "a.txt"}})
        store.add_event("run-1", "error", {"message": "读文件失败"})
        store.finish_run("run-1", "done", "完成", {"execution": "plan_execute"})
        store.link_message("run-1", 42)
        return store

    def test_trace_card_and_viewer(self):
        from gui.xhangge_trace_viewer import XhanggeTraceCard, XhanggeTraceViewerDialog

        store = self._store_with_run()
        card = XhanggeTraceCard()
        card.set_run_info({"run_id": "run-1", "tier": "high", "execution": "plan_execute",
                           "multi_agent": True, "collab_mode": "parallel",
                           "agents": ["writing", "reviewer"], "reason": "多步任务", "source": "llm"})
        for kind in ("step_start", "tool_call", "tool_result", "agent_output", "evaluation",
                     "lease", "reasoning", "error", "step_end"):
            card.add_event({"kind": kind, "data": {"step_id": "s1", "agent": "writing",
                                                   "tool": "xhangge_read_file", "text": "思考"}})
        self.assertTrue(card.summary_text())
        card.set_expanded(True)
        self.assertTrue(card.is_expanded())
        restored = XhanggeTraceCard()
        restored.load_from_store(store, "run-1")
        self.assertGreaterEqual(restored.tool_call_count, 1)

        viewer = XhanggeTraceViewerDialog(None, store, session_id=7, run_id="run-1")
        viewer.refresh()
        self.assertEqual(viewer.current_run_id(), "run-1")
        self.assertTrue(viewer.timeline_events())
        out = self.dir / "export.json"
        with patch("gui.xhangge_trace_viewer.show_ok_dialog"), \
                patch("gui.xhangge_trace_viewer.show_warning_dialog"):
            self.assertEqual(viewer.export_json(str(out)), str(out))
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["run"]["run_id"], "run-1")
        for qss in XHANGGE_THEMES.values():
            _APP.setStyleSheet(qss)
            self.assertFalse(card.grab().isNull())
            self.assertFalse(viewer.grab().isNull())
        viewer.close()
        store.close()

    def test_task_panel(self):
        from gui.xhangge_task_panel import XhanggeTaskPanel
        from services.xhangge_background import XhanggeBackgroundScheduler

        scheduler = XhanggeBackgroundScheduler(max_workers=1)
        panel = XhanggeTaskPanel(None, scheduler=scheduler)
        scheduler.submit("长期记忆化", lambda ctx: time.sleep(0.05), category="memory",
                         wait_idle=False)
        self.assertTrue(scheduler.wait_all(5))
        self.assertTrue(_wait(lambda: "长期记忆化" in json.dumps(
            [t["name"] for t in scheduler.tasks()], ensure_ascii=False)))
        panel.update_plan({"run_id": "r", "goal": "目标", "version": 2, "steps": [
            {"step_id": "s1", "description": "查资料", "agent": "research",
             "depends_on": [], "status": "done"},
            {"step_id": "s2", "description": "写报告", "agent": "writing",
             "depends_on": ["s1"], "status": "running"},
        ]})
        self.assertEqual(panel.current_plan()["version"], 2)
        panel.clear_plan()
        self.assertFalse(panel.grab().isNull())
        panel.close()
        scheduler.shutdown(wait=True, timeout=2)

    def test_memory_dialog_with_mock_service(self):
        from gui.xhangge_memory_page import XhanggeMemoryDialog
        from models.xhangge_db import XhanggeDatabase

        svc = MagicMock()
        svc.short_term.return_value = {
            "current_goals": [{"text": "学会 Java 循环"}],
            "confirmed_facts": [{"text": "用户叫小明"}],
            "pending_facts": [{"text": "可能在准备考试"}],
        }
        svc.entities.list_entities.return_value = [
            {"id": 1, "entity": "用户本人", "key": "姓名", "value": "小明", "status": "confirmed",
             "count": 2, "last_seen": time.time()},
        ]
        svc.entities.pending_conflicts.return_value = []
        db = XhanggeDatabase(self.dir / "chat.db")
        sid = db.create_session()
        with patch("memory.service.xhangge_get_memory_service", return_value=svc):
            dialog = XhanggeMemoryDialog(None, db, sid)
            dialog.refresh()
            self.assertFalse(dialog.grab().isNull())
            dialog.close()
        db.close()

    def test_settings_memory_page_saves(self):
        import config.xhangge_settings as cfg
        from gui.xhangge_settings_page import XhanggeSettingsDialog
        from models.xhangge_db import XhanggeDatabase

        db = XhanggeDatabase(self.dir / "chat.db")
        cache = {"model_id": cfg.XHANGGE_MODEL_NAME, "ollama_ok": True, "version": "t",
                 "models": [cfg.XHANGGE_MODEL_NAME]}
        settings = cfg.load_xhangge_settings()
        saved = []
        with patch("gui.xhangge_settings_page.xhangge_get_cached_status", return_value=cache), \
                patch("gui.xhangge_settings_page.show_ok_dialog"):
            dialog = XhanggeSettingsDialog(None, db, settings)
            dialog.settings_saved.connect(lambda s: saved.append(dict(s)))
            dialog.memory_enabled_check.setChecked(False)
            dialog.memory_weekly_radio.setChecked(True)
            dialog.online_ctx_spin.setValue(131072)
            dialog._on_save_memory_clicked()
            dialog.reject()
        self.assertTrue(saved)
        self.assertFalse(saved[-1]["memory"]["enabled"])
        self.assertEqual(saved[-1]["memory"]["deep_consolidation"], "weekly")
        self.assertEqual(saved[-1]["online_context_window"], 131072)
        db.close()


if __name__ == "__main__":
    unittest.main()
