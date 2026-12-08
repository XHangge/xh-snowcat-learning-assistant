# Author: xhangge
"""「/」调用 skill 的回归：解析 / 同名覆盖 / 排序 / 读文件只读放开 / 运行时注入 / 提示框 / 主窗口接线。

样例 skill 全部在临时目录里现造，不读项目以外的真实 skill。
"""

import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication([])

from config import xhangge_settings as cfg
from services import xhangge_skill_registry as reg

# 关掉 Agent 的状态栏 / 上下文压缩中间件，运行时测试只看 skill 相关的行为
_QUIET_SETTINGS = {
    "username": "测试喵",
    "agent_status": {k: False for k in ("timestamp", "tool_counter", "todo",
                                        "detailed_error", "system_state")},
    "agent_compaction": {k: False for k in ("tool_result_budget", "noise_deletion",
                                            "api_layer", "archival_summary",
                                            "full_compression")},
}


def _write_skill(root, folder, name=None, description="", body="# 正文\n按步骤做事。",
                 raw_head=None):
    """在 root/folder 下造一个 SKILL.md；raw_head 给了就原样当开头配置。"""
    path = Path(root) / folder
    path.mkdir(parents=True, exist_ok=True)
    head = raw_head if raw_head is not None else (
        f"name: {name or folder}\ndescription: {description}\n")
    (path / "SKILL.md").write_text(f"---\n{head}---\n\n{body}\n", encoding="utf-8")
    return path


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="xhangge_skill_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class SkillParseTests(unittest.TestCase):
    def test_multiline_description_and_nested_metadata(self):
        text = ("---\nname: demo-skill\ndescription: |\n  第一行说明\n  - 第二行要点\n"
                "metadata:\n  short-description: 短说明\n  cli_version: \"0.2.5\"\n"
                "---\n\n# 标题\n正文")
        meta, body = reg.xhangge_parse_skill_text(text)
        self.assertEqual(meta["name"], "demo-skill")
        self.assertIn("第一行说明", meta["description"])
        self.assertIn("第二行要点", meta["description"])
        self.assertEqual(meta["metadata"]["short-description"], "短说明")
        self.assertNotIn("short-description", meta)   # 嵌套字段不能被拆到顶层
        self.assertTrue(body.startswith("# 标题"))

    def test_broken_yaml_falls_back_to_lines(self):
        meta, body = reg.xhangge_parse_skill_text("---\nname: broken\ndescription: [没闭合\n---\n正文")
        self.assertEqual(meta["name"], "broken")
        self.assertEqual(body, "正文")

    def test_bom_crlf_and_no_front_matter(self):
        meta, body = reg.xhangge_parse_skill_text("\ufeff---\r\nname: crlf\r\n---\r\n正文")
        self.assertEqual((meta["name"], body), ("crlf", "正文"))
        self.assertEqual(reg.xhangge_parse_skill_text("# 只有正文"), ({}, "# 只有正文"))


class SkillRegistryTests(_TmpCase):
    def test_builtin_only_by_default(self):
        with patch.object(cfg, "SETTINGS_PATH", self.tmp / "none.json"):
            self.assertEqual(cfg.load_xhangge_settings()["skill_dirs"], [])
        entries = reg.xhangge_list_all_skills([])
        names = [e.name for e in entries]
        self.assertEqual(names[:4], ["doc", "qa-shallow", "qa-medium", "qa-deep"])
        builtin = [p for p in reg.XHANGGE_SNOWCODING_SKILLS_DIR.iterdir()
                   if (p / "SKILL.md").is_file()]
        self.assertEqual(len(entries), 4 + len(builtin))
        self.assertIn("python-basics", names)
        self.assertFalse(any(e.source == "external" or e.shadowed_by for e in entries))

    def test_external_order_hidden_and_shadowing(self):
        a, b = self.tmp / "A", self.tmp / "B"
        _write_skill(a, "alpha", description="A 的 alpha")
        _write_skill(a, "python-basics", description="和内置同名")
        _write_skill(a, ".hidden", name="hidden-skill")
        (a / "no-skill").mkdir()
        _write_skill(b, "alpha", description="B 的 alpha")
        _write_skill(b, "beta", description="B 的 beta")
        entries = reg.xhangge_list_all_skills([str(a), str(b), str(a) + "/", ""])
        ext = [(e.name, Path(e.root_dir).name, e.shadowed_by)
               for e in entries if e.source == "external"]
        self.assertEqual([x[:2] for x in ext], [("alpha", "A"), ("python-basics", "A"),
                                                ("alpha", "B"), ("beta", "B")])
        self.assertEqual(ext[0][2], "")
        self.assertIn("snowcoding", ext[1][2])        # 和内置同名：内置优先
        self.assertIn(str(a.resolve()), ext[2][2])    # 和 A 同名：靠前的目录优先
        self.assertEqual(ext[3][2], "")
        self.assertNotIn("hidden-skill", [e.name for e in entries])
        swapped = reg.xhangge_available_skills([str(b), str(a)])
        self.assertEqual(Path(reg.xhangge_find_skill("alpha", swapped).root_dir).name, "B")

    def test_name_fallback_and_missing_dir(self):
        _write_skill(self.tmp, "my folder", raw_head="name: has space\ndescription: x\n")
        _write_skill(self.tmp, "no-name", raw_head="description: 没写名字\n")
        self.assertEqual([e.name for e in reg.xhangge_scan_skill_root(self.tmp)],
                         ["my-folder", "no-name"])
        self.assertEqual(reg.xhangge_scan_skill_root(self.tmp / "nope"), [])


class SkillCommandAndRankTests(_TmpCase):
    def setUp(self):
        super().setUp()
        _write_skill(self.tmp, "alpha", description="alpha 说明")
        _write_skill(self.tmp, "beta", description="beta 说明")
        for i in range(10):
            _write_skill(self.tmp, f"zz-{i}")
        self.entries = reg.xhangge_available_skills([str(self.tmp)])

    def test_parse_command(self):
        entry, rest = reg.xhangge_parse_skill_command("/alpha 跑一下 a.csv", self.entries)
        self.assertEqual((entry.name, rest), ("alpha", "跑一下 a.csv"))
        self.assertEqual(reg.xhangge_parse_skill_command("/ALPHA", self.entries)[0].name, "alpha")
        entry, rest = reg.xhangge_parse_skill_command("/浅浅学喵 重点讲第二部分", self.entries)
        self.assertEqual((entry.name, entry.learning_key, rest),
                         ("qa-shallow", "qa_shallow", "重点讲第二部分"))
        for text in ("/usr/bin 是啥", "先说一句 /alpha", "/", "alpha"):
            self.assertIsNone(reg.xhangge_parse_skill_command(text, self.entries), text)

    def test_suggest_top3_prefix_and_ranking(self):
        names = lambda prefix, usage=None: [  # noqa: E731
            e.name for e in reg.xhangge_suggest_skills(prefix, self.entries, usage)]
        self.assertEqual(names(""), ["doc", "qa-shallow", "qa-medium"])   # 都没用过：内置在前
        usage = {"beta": (3, "2026-11-01 10:00:00"), "alpha": (3, "2026-11-02 10:00:00"),
                 "doc": (1, "2026-11-03 10:00:00")}
        self.assertEqual(names("", usage), ["alpha", "beta", "doc"])      # 次数一样看最近使用
        self.assertEqual(names("a", usage)[:2], ["alpha", "agent-dev"])
        self.assertEqual(names("浅"), ["qa-shallow"])                     # 中文别名也能前缀匹配
        self.assertEqual(names("QA"), ["qa-shallow", "qa-medium", "qa-deep"])
        self.assertEqual(len(names("zz")), cfg.XHANGGE_SKILL_POPUP_MAX)   # 有前缀最多 8 条
        self.assertEqual(names("nothing-like-this"), [])

    def test_skill_context_modes_and_truncation(self):
        alpha = reg.xhangge_find_skill("alpha", self.entries)
        chat = reg.xhangge_build_skill_context(alpha, "chat")
        self.assertIn("当前挂载的 skill：alpha", chat)
        self.assertIn("按步骤做事", chat)
        self.assertIn("聊天模式", chat)
        self.assertNotIn(alpha.skill_dir, chat)
        agent = reg.xhangge_build_skill_context(alpha, "agent")
        self.assertIn(f"skill 目录（只读）：{alpha.skill_dir}", agent)
        self.assertEqual(cfg.XHANGGE_SKILL_BODY_LIMIT, 30000)
        with patch.object(cfg, "XHANGGE_SKILL_BODY_LIMIT", 5):
            cut = reg.xhangge_build_skill_context(alpha, "agent")
        self.assertIn("后面截掉了", cut)
        self.assertIn(str(Path(alpha.skill_dir) / "SKILL.md"), cut)

class SkillDbTests(_TmpCase):
    def test_usage_and_session_skill(self):
        from models.xhangge_db import XhanggeDatabase

        db = XhanggeDatabase(self.tmp / "chat.db")
        sid = db.create_session()
        self.assertEqual(db.xhangge_get_session_state(sid).active_skill, "")
        db.xhangge_set_session_skill(sid, "alpha")
        self.assertEqual(db.xhangge_get_session_state(sid).active_skill, "alpha")
        db.xhangge_set_session_skill(sid, "")
        self.assertEqual(db.xhangge_get_session_state(sid).active_skill, "")
        for name in ("alpha", "alpha", "doc"):
            db.xhangge_record_skill_use(name)
        usage = db.xhangge_get_skill_usage()
        self.assertEqual((usage["alpha"][0], usage["doc"][0]), (2, 1))
        db.close()

    def test_old_database_gets_new_column(self):
        from models.xhangge_db import XhanggeDatabase

        path = self.tmp / "old.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "title TEXT NOT NULL, created_at TEXT NOT NULL)")
        con.execute("INSERT INTO sessions (title, created_at) VALUES ('老会话', '2026-01-01 00:00:00')")
        con.commit()
        con.close()
        db = XhanggeDatabase(path)
        self.assertEqual(db.xhangge_get_session_state(1).active_skill, "")
        db.close()


class SkillReadGuardTests(_TmpCase):
    def setUp(self):
        super().setUp()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.skill = _write_skill(self.tmp / "skills", "alpha")
        (self.skill / "references").mkdir()
        (self.skill / "references" / "schema.md").write_text("字段映射表", encoding="utf-8")
        self.other = _write_skill(self.tmp / "skills", "beta")

    def _agent_tools(self, read_dirs):
        from services.xhangge_agent_service import xhangge_build_tools

        tools = xhangge_build_tools(MagicMock(), 1, {"agent_work_dir": str(self.work)},
                                    lambda *_: None, extra_read_dirs=read_dirs)
        return {t.name: t for t in tools}

    def test_agent_tools_read_only_skill_dir(self):
        tools = self._agent_tools([str(self.skill)])
        read, write = tools["xhangge_read_file"], tools["xhangge_write_file"]
        target = str(self.skill / "references" / "schema.md")
        self.assertEqual(read.invoke({"path": target}), "字段映射表")
        # 相对路径：工作目录里没有，就按挂着的 skill 目录找
        self.assertEqual(read.invoke({"path": "references/schema.md"}), "字段映射表")
        # 没挂的 skill、绕路 ../ 出去的，都读不了
        self.assertIn("工作目录外面", read.invoke({"path": str(self.other / "SKILL.md")}))
        self.assertIn("工作目录外面", read.invoke(
            {"path": str(self.skill / ".." / "beta" / "SKILL.md")}))
        # skill 目录写不进去
        self.assertIn("工作目录外面", write.invoke({"path": target, "content": "改坏"}))
        self.assertEqual(Path(target).read_text(encoding="utf-8"), "字段映射表")

    def test_without_skill_dir_nothing_changes(self):
        tools = self._agent_tools(None)
        self.assertIn("工作目录外面", tools["xhangge_read_file"].invoke(
            {"path": str(self.skill / "SKILL.md")}))

    def test_coding_tools_read_only_skill_dir(self):
        from snowcoding.tools.builder import xhangge_build_coding_tools

        tools = {t.name: t for t in xhangge_build_coding_tools(
            {}, str(self.work), lambda *_: None, lambda *_: None, lambda *_: True,
            extra_read_dirs=[str(self.skill)])}
        self.assertEqual(tools["xhangge_read_file"].invoke(
            {"path": str(self.skill / "references" / "schema.md")}), "字段映射表")
        self.assertIn("工作目录外面", tools["xhangge_write_file"].invoke(
            {"path": str(self.skill / "x.md"), "content": "x"}))
        self.assertFalse((self.skill / "x.md").exists())


def _stub_read_model(path):
    """桩模型：第一次调 xhangge_read_file 读 path，拿到结果后把读到的内容当回答。"""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class _Stub(BaseChatModel):
        calls: list = []

        @property
        def _llm_type(self):
            return "skill-stub"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls.append(list(messages))
            done = [m for m in messages if isinstance(m, ToolMessage)]
            if done:
                msg = AIMessage(content="读到了：" + str(done[-1].content))
            else:
                msg = AIMessage(content="", tool_calls=[{
                    "name": "xhangge_read_file", "args": {"path": path}, "id": "call-1"}])
            return ChatResult(generations=[ChatGeneration(message=msg)])

    return _Stub(calls=[])

class SkillRuntimeTests(_TmpCase):
    def test_system_prompt_includes_skill_context(self):
        from agent_runtime.agents import xhangge_get_agent_spec
        from agent_runtime.context import XhanggeRunContext
        from agent_runtime.runner import _xhangge_system_prompt

        ctx = XhanggeRunContext(db=None, session_id=1, settings={}, goal="x", run_id="r",
                                skill_context="【🧩 当前挂载的 skill：alpha】测试")
        prompt = _xhangge_system_prompt(ctx, xhangge_get_agent_spec("general"), "", False)
        self.assertIn("当前挂载的 skill：alpha", prompt)

    def test_worker_with_skill_skips_router_and_reads_skill_file(self):
        from agent_runtime import worker as rt_worker
        from agent_runtime.trace import XhanggeTraceStore

        class _StubDb:
            def xhangge_get_active_model_config(self):
                return None

            def xhangge_get_session_kb_ids(self, session_id):
                return []

        real_import = rt_worker._xhangge_import

        def fake_import(name):
            if name in ("agent_runtime.reflection", "agent_runtime.safety_bridge",
                        "agent_runtime.workflows"):
                return None, "测试里屏蔽喵"
            return real_import(name)

        work = self.tmp / "work"
        work.mkdir()
        skill = _write_skill(self.tmp / "skills", "alpha")
        (skill / "references").mkdir()
        (skill / "references" / "schema.md").write_text("字段映射表", encoding="utf-8")
        entry = reg.xhangge_find_skill("alpha", reg.xhangge_available_skills([str(self.tmp / "skills")]))
        model = _stub_read_model(str(Path(entry.skill_dir) / "references" / "schema.md"))
        store = XhanggeTraceStore(self.tmp / "trace.db")
        # high 档本来会走 LLM 路由；挂着 skill 时应该直接单 agent 执行
        w = rt_worker.XhanggeAgentRuntimeWorker(
            _StubDb(), 5, [{"role": "user", "content": "/alpha 开始"}],
            dict(_QUIET_SETTINGS, agent_work_dir=str(work)), tier="high",
            trace_store=store, embedder=False,
            skill_context=reg.xhangge_build_skill_context(entry, "agent"), skill_dir=entry.skill_dir)
        got = {"info": [], "finished": [], "errors": []}
        w.run_info.connect(got["info"].append)
        w.stream_finished.connect(got["finished"].append)
        w.stream_error.connect(got["errors"].append)
        with patch("services.xhangge_llm_router.xhangge_get_llm",
                   lambda db, streaming=True, fresh=False, temperature=0.7: model), \
                patch.object(rt_worker, "_xhangge_import", fake_import):
            w.run()
        store.close()
        self.assertEqual(got["errors"], [])
        self.assertEqual((got["info"][0]["execution"], got["info"][0]["source"]), ("react", "skill"))
        self.assertIn("字段映射表", got["finished"][0])
        self.assertIn("当前挂载的 skill：alpha", model.calls[0][0].content)

class SkillChatAreaTests(_TmpCase):
    def test_popup_complete_send_and_tag(self):
        from gui.xhangge_chat_area import XhanggeChatArea
        from gui.xhangge_themes import XHANGGE_THEMES

        _write_skill(self.tmp, "alpha", description="alpha 说明")
        entries = reg.xhangge_available_skills([str(self.tmp)])
        area = XhanggeChatArea()
        area.skill_provider = lambda prefix: reg.xhangge_suggest_skills(
            prefix, entries, {"alpha": (2, "2026-11-18 10:00:00")})
        sent, unmounted = [], []
        area.send_requested.connect(sent.append)
        area.skill_unmount_requested.connect(lambda: unmounted.append(True))
        area.resize(900, 600)
        area.show()
        _APP.processEvents()
        popup, edit = area._skill_popup, area.input_edit

        edit.setPlainText("/")                       # 只打 /：最常用的 3 个
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.names(), ["alpha", "doc", "qa-shallow"])
        edit.setPlainText("/py")                     # 打了前缀：前缀匹配
        self.assertEqual(popup.names(), ["python-basics", "python-data"])
        QTest.keyClick(edit, Qt.Key.Key_Down)
        self.assertEqual(popup.current_name(), "python-data")
        QTest.keyClick(edit, Qt.Key.Key_Return)      # 提示框开着：回车只补全，不发送
        self.assertEqual(edit.toPlainText(), "/python-data ")
        self.assertFalse(popup.isVisible())
        self.assertEqual(sent, [])
        QTest.keyClick(edit, Qt.Key.Key_Return)      # 再按一次才发出去
        self.assertEqual(sent, ["/python-data"])

        edit.setPlainText("/d")
        self.assertTrue(popup.isVisible())
        QTest.keyClick(edit, Qt.Key.Key_Escape)      # Esc 收起
        self.assertFalse(popup.isVisible())
        for text in ("/nothing-like-this", "你好 /alpha", "/alpha 已经打了空格"):
            edit.setPlainText(text)
            self.assertFalse(popup.isVisible(), text)

        area.set_active_skill("alpha", "alpha 说明")  # 挂载标签：显示、点一下卸下、生成中灰掉
        self.assertTrue(area.skill_tag_btn.isVisible())
        self.assertIn("alpha", area.skill_tag_btn.text())
        area.skill_tag_btn.click()
        self.assertEqual(unmounted, [True])
        area.set_streaming(True)
        self.assertFalse(area.skill_tag_btn.isEnabled())
        area.set_streaming(False)
        for qss in XHANGGE_THEMES.values():
            _APP.setStyleSheet(qss)
            edit.setPlainText("/")
            self.assertFalse(area.grab().isNull())
        area.set_active_skill("")
        self.assertFalse(area.skill_tag_btn.isVisible())
        area.close()

class SkillMainWindowTests(_TmpCase):
    """主窗口接线：临时数据库 / 轨迹库，关掉记忆服务、定时器和后台调度，模型线程换成记录器。"""

    def test_send_flow(self):
        from agent_runtime.trace import XhanggeTraceStore
        from gui import xhangge_main_window as mw

        skill = _write_skill(self.tmp / "skills", "alpha", description="alpha 说明",
                             body="# alpha\n先确认测试集。")
        work = self.tmp / "work"
        work.mkdir()
        store = XhanggeTraceStore(self.tmp / "trace.db")
        with patch.object(cfg, "DB_PATH", self.tmp / "chat.db"), \
                patch.object(cfg, "SETTINGS_PATH", self.tmp / "settings.json"), \
                patch.object(mw, "QTimer", MagicMock()), \
                patch.object(mw, "xhangge_get_scheduler", lambda: MagicMock()), \
                patch.object(mw, "show_warning_dialog") as warn, \
                patch.object(mw.XhanggeMainWindow, "_xhangge_memory_service", lambda self: None), \
                patch.object(mw.XhanggeMainWindow, "_xhangge_trace_store", lambda self: store):
            settings = cfg.load_xhangge_settings()
            settings.update(skill_dirs=[str(self.tmp / "skills")], agent_work_dir=str(work))
            win = mw.XhanggeMainWindow(settings)
            try:
                self._check_send_flow(win, mw, warn, skill)
            finally:
                win.db.close()
                win.deleteLater()
                _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        store.close()

    def _check_send_flow(self, win, mw, warn, skill):
        sent = []
        win._start_chat_worker = sent.append      # 不真的调模型，只记下发给模型的消息
        sid = win.current_session_id
        state = lambda: win.db.xhangge_get_session_state(sid)  # noqa: E731

        # 1. 「/alpha 后面的话」：挂到会话、记一次、聊天模式把正文接在系统提示词后面
        win._on_send_requested("/alpha 用 querit 跑 a.csv")
        self.assertEqual(state().active_skill, "alpha")
        self.assertEqual(win.db.xhangge_get_skill_usage()["alpha"][0], 1)
        self.assertEqual(win.chat_area.active_skill_name(), "alpha")
        self.assertIn("当前挂载的 skill：alpha", sent[-1][0]["content"])
        self.assertIn("先确认测试集", sent[-1][0]["content"])
        self.assertEqual(sent[-1][-1]["content"], "/alpha 用 querit 跑 a.csv")

        # 2. 挂着 skill 时「整理成文档」不触发学习文档关键词，后续消息照样带着 skill
        win._on_send_requested("把结果整理成文档")
        self.assertIsNone(win._active_skill)
        self.assertIn("当前挂载的 skill：alpha", sent[-1][0]["content"])

        # 3. /doc：走学习文档生成流程，一次性，不换掉挂着的 alpha
        win._on_send_requested("/doc")
        self.assertEqual(win._active_skill, "doc")
        self.assertEqual(win.db.xhangge_get_skill_usage()["doc"][0], 1)
        self.assertEqual(state().active_skill, "alpha")
        self.assertNotIn("当前挂载的 skill", sent[-1][0]["content"])
        win._active_skill = None

        # 4. Agent 模式：skill 正文和目录交给运行时（运行时线程换成假的）
        win.db.xhangge_set_session_mode(sid, "agent")
        with patch.object(mw, "XhanggeAgentRuntimeWorker") as worker_cls:
            win._on_send_requested("继续")
        kwargs = worker_cls.call_args.kwargs
        self.assertIn(f"skill 目录（只读）：{skill.resolve()}", kwargs["skill_context"])
        self.assertEqual(kwargs["skill_dir"], str(skill.resolve()))
        win._worker = None
        win.db.xhangge_set_session_mode(sid, "chat")

        # 5. 只发「/alpha」不带内容：照样发给模型，让它按 skill 说明开场；次数再 +1
        count = len(sent)
        win._on_send_requested("/alpha")
        self.assertEqual(len(sent), count + 1)
        self.assertEqual(sent[-1][-1]["content"], "/alpha")
        self.assertEqual(win.db.xhangge_get_skill_usage()["alpha"][0], 2)

        # 6. 「/」提示框的候选：用得最多的 alpha 排第一
        self.assertEqual([e.name for e in win._xhangge_skill_suggestions("")][0], "alpha")

        # 7. 点 ✕ 卸下
        win._on_skill_unmount()
        self.assertEqual(state().active_skill, "")
        self.assertEqual(win.chat_area.active_skill_name(), "")

        # 8. 挂着的 skill 找不到了：提示一次、自动卸下，这条消息按普通聊天回答
        warn.reset_mock()
        win.db.xhangge_set_session_skill(sid, "ghost")
        win._on_send_requested("你好")
        self.assertEqual(warn.call_count, 1)
        self.assertEqual(state().active_skill, "")
        self.assertNotIn("当前挂载的 skill", sent[-1][0]["content"])

        # 9. 标签跟着会话走：新会话没有，切回来又出现
        win.db.xhangge_set_session_skill(sid, "alpha")
        win._new_session()
        self.assertEqual(win.chat_area.active_skill_name(), "")
        win._select_session(sid)
        self.assertEqual(win.chat_area.active_skill_name(), "alpha")


if __name__ == "__main__":
    unittest.main()
