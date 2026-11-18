"""Behavioral checks for both source and frozen runtimes, using temporary data only."""

from pathlib import Path
from unittest.mock import patch


def run_checks(check, temp_path, with_ollama=False, screenshot_dir=None):
    from config import xhangge_settings as cfg
    from models.xhangge_db import XhanggeDatabase
    from services import xhangge_agent_service as agent
    from services import xhangge_kb_service as kb

    db = XhanggeDatabase(temp_path / "regression.db")
    session = db.create_session()
    cfg.save_xhangge_settings(cfg.load_xhangge_settings())

    def document_formats():
        import zipfile
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        text = "Snowcat PDF verification"
        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        fonts = DictionaryObject({NameObject("/F1"): font})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
        pdf = temp_path / "中文 PDF 文件.pdf"
        writer.write(pdf)
        assert text in kb.xhangge_parse_file(pdf)
        docx = temp_path / "中文 Word 文件.docx"
        with zipfile.ZipFile(docx, "w") as archive:
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>snowcat word</w:t></w:r></w:p></w:body></w:document>",
            )
        assert "snowcat word" in kb.xhangge_parse_file(docx)
        return "PDF and DOCX extracted text; Chinese/space paths"

    def chroma_storage():
        import chromadb
        from chromadb.config import Settings
        client = chromadb.PersistentClient(path=str(temp_path / "vector-smoke"),
                                           settings=Settings(anonymized_telemetry=False))
        collection = client.create_collection("macos_selftest", embedding_function=None)
        collection.add(ids=["one"], documents=["Snowcat"], embeddings=[[1.0, 0.0, 0.0]])
        assert collection.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=1)["ids"] == [["one"]]
        client.delete_collection("macos_selftest")
        return "persistent Chroma add/query/delete"

    def model_clients():
        from langchain.agents import create_agent
        from langchain.agents.middleware import HumanInTheLoopMiddleware
        from langchain_ollama import ChatOllama
        from langchain_openai import ChatOpenAI
        from llama_index.embeddings.ollama import OllamaEmbedding
        from langgraph.checkpoint.memory import InMemorySaver
        from ddgs.engines.duckduckgo import Duckduckgo
        ChatOllama(model=cfg.XHANGGE_MODEL_NAME)
        ChatOpenAI(model="selftest", api_key="selftest-not-a-real-key")
        OllamaEmbedding(model_name=cfg.XHANGGE_EMBED_MODEL)
        Duckduckgo()
        assert create_agent and HumanInTheLoopMiddleware and InMemorySaver
        return "local/online model, embedding, Agent and search providers constructed"

    def agent_approval():
        from langchain.agents import create_agent
        from langchain.agents.middleware import HumanInTheLoopMiddleware
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from langchain_core.outputs import ChatGeneration, ChatResult
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        class TestModel(BaseChatModel):
            @property
            def _llm_type(self):
                return "selftest"

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                if any(isinstance(message, ToolMessage) for message in messages):
                    message = AIMessage(content="Finished")
                else:
                    message = AIMessage(content="", tool_calls=[{
                        "name": "xhangge_write_file", "args": {"path": "approved.txt", "content": "approved"},
                        "id": "selftest-call", "type": "tool_call",
                    }])
                return ChatResult(generations=[ChatGeneration(message=message)])

        workspace = temp_path / "agent workspace"
        workspace.mkdir(exist_ok=True)
        tools = agent.xhangge_build_tools(db, session, {"agent_work_dir": str(workspace)}, lambda *_: None)
        runner = create_agent(TestModel(), tools,
                              middleware=[HumanInTheLoopMiddleware({name: True for name in cfg.XHANGGE_HITL_TOOLS})],
                              checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "approve"}}
        initial = runner.invoke({"messages": [HumanMessage(content="test")]}, config)
        assert initial.get("__interrupt__") and not (workspace / "approved.txt").exists()
        runner.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
        assert (workspace / "approved.txt").read_text() == "approved"
        (workspace / "approved.txt").unlink()
        config = {"configurable": {"thread_id": "reject"}}
        runner.invoke({"messages": [HumanMessage(content="test")]}, config)
        runner.invoke(Command(resume={"decisions": [{"type": "reject", "message": "test rejection"}]}), config)
        assert not (workspace / "approved.txt").exists()
        assert agent._xhangge_guard_path(workspace, "../outside.txt")[0] is None
        return "tool approval/rejection and directory boundary enforced"

    def skills():
        from services.xhangge_skill_service import build_skill_messages
        for key in ("doc", "qa_shallow", "qa_medium", "qa_deep"):
            messages = build_skill_messages([{"role": "user", "content": "学习测试"}], key)
            assert messages and messages[0]["role"] == "system"
        return "all four learning document prompts"

    def gui():
        from PySide6.QtCore import QEvent, QThread, QTimer
        from PySide6.QtGui import QFont
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QDialog
        from gui.xhangge_dialogs import CuteDialog, show_warning_dialog
        from gui.xhangge_main_window import XhanggeMainWindow
        from gui.xhangge_settings_page import XhanggeSettingsDialog
        from gui.xhangge_kb_page import XhanggeKbDialog
        from gui.xhangge_themes import XHANGGE_THEMES
        from services.xhangge_worker_lifecycle import XhanggeWorkerOwner

        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        font = QFont()
        font.setFamilies(cfg.get_font_families())
        font.setPointSize(13)
        app.setFont(font)
        out = Path(screenshot_dir) if screenshot_dir else None
        if out:
            out.mkdir(parents=True, exist_ok=True)
        window = XhanggeMainWindow(cfg.load_xhangge_settings())
        try:
            for theme, qss in XHANGGE_THEMES.items():
                app.setStyleSheet(qss)
                window.show()
                QTest.qWait(60)
                pixmap = window.grab()
                assert not pixmap.isNull()
                if out:
                    assert pixmap.save(str(out / f"main-{theme}.png"))
            cache = {"model_id": cfg.XHANGGE_MODEL_NAME, "ollama_ok": True,
                     "version": "selftest", "models": [cfg.XHANGGE_MODEL_NAME]}
            with patch("gui.xhangge_settings_page.xhangge_get_cached_status", return_value=cache):
                dialog = XhanggeSettingsDialog(window, window.db, cfg.load_xhangge_settings())
            dialog.show()
            for page in range(dialog.pages.count()):
                dialog.pages.setCurrentIndex(page)
                QTest.qWait(30)
                assert not dialog.grab().isNull()
                if out:
                    assert dialog.grab().save(str(out / f"settings-{page}.png"))
            dialog.reject()
            knowledge = XhanggeKbDialog(window, window.db, window.current_session_id, "pink")
            knowledge.show()
            QTest.qWait(30)
            if out:
                assert knowledge.grab().save(str(out / "knowledge.png"))
            knowledge.reject()
            with patch.object(CuteDialog, "exec", return_value=QDialog.DialogCode.Accepted):
                show_warning_dialog(window, "Selftest", "Ollama unavailable test")

            import threading
            class SlowWorker(QThread):
                def __init__(self):
                    super().__init__()
                    self.release = threading.Event()

                def request_stop(self):
                    self.release.set()

                def run(self):
                    self.release.wait(timeout=5)

            for dialog_type, args in (
                (XhanggeSettingsDialog, (window, window.db, cfg.load_xhangge_settings())),
                (XhanggeKbDialog, (window, window.db, window.current_session_id, "pink")),
            ):
                with patch("gui.xhangge_settings_page.xhangge_get_cached_status", return_value=cache):
                    current = dialog_type(*args)
                worker = SlowWorker()
                current._xhangge_track_worker(worker)
                worker.start()
                current.show()
                current.reject()
                assert current.isVisible() and current._xhangge_workers
                QTest.qWait(250)
                assert not current._xhangge_workers and not current.isVisible()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            return f"3 themes, {dialog.pages.count()} settings pages, KB, warning and deferred thread closure"
        finally:
            window.close()
            app.processEvents()

    def live_models():
        from services.xhangge_llm_router import _xhangge_build_llm
        llm = _xhangge_build_llm(None, cfg.XHANGGE_MODEL_NAME, temperature=0)
        llm.num_predict = 32
        llm.client_kwargs = {"timeout": 90}
        chunks = list(llm.stream("Reply with just the word OK."))
        assert any(chunk.content for chunk in chunks)
        embedding = kb._xhangge_make_embedding()
        vector = embedding.get_text_embedding("测试文档")
        assert len(vector) == cfg.XHANGGE_EMBED_DIM
        kb_id = db.xhangge_create_kb("macOS 自检")
        source = temp_path / "真实知识库测试.txt"
        source.write_text(
            "雪花喵测试专用编号是 MACOS-728。此文本只用于临时知识库测试。",
            encoding="utf-8",
        )
        with patch.object(kb, "_xhangge_chroma_client", None):
            worker = kb.XhanggeKbImportWorker(db, kb_id, source)
            results = []
            worker.import_finished.connect(lambda ok, message: results.append((ok, message)))
            worker.run()
            assert results and results[0][0], results
            # Keep the production default LLM reranker enabled.
            results = kb.xhangge_retrieve(db, "测试专用编号是什么？", [kb_id])
            assert results and any("MACOS-728" in item.text for item in results)

        # snowcoding 真实教学一轮：用本机模型跑通回合制 worker，产出非空回答。
        from snowcoding.agents.xhangge_coding_agent import XhanggeSnowcodingWorker
        sc_sid = db.create_session()
        sc_proj = temp_path / "live snowcoding"
        sc_proj.mkdir(exist_ok=True)
        db.xhangge_set_session_mode(sc_sid, "snowcoding")
        db.xhangge_ensure_course(sc_sid, str(sc_proj))
        sc_worker = XhanggeSnowcodingWorker(
            db, sc_sid, [{"role": "user", "content": "我想学 python 基础"}],
            {"username": "杂狗"}, db.xhangge_get_course(sc_sid), str(sc_proj))
        sc_final = []
        sc_err = []
        sc_worker.stream_finished.connect(lambda t: sc_final.append(t))
        sc_worker.stream_error.connect(lambda e: sc_err.append(e))
        sc_worker.run()
        # 真实 7B 输出有随机性：这里只保证"跑通不报错且正常收尾"，不强求文本长度
        assert not sc_err, f"snowcoding live turn errored: {sc_err[:1]}"
        assert sc_final, "snowcoding live turn did not finish"
        return ("real qwen2.5 stream, bge-m3 embedding, import and retrieval/rerank, "
                "snowcoding turn with context middleware")

    def snowcoding():
        from snowcoding.skills.registry import xhangge_load_skill, xhangge_skills_catalog_text
        from snowcoding.prompts import build_snowcoding_system_prompt
        from snowcoding.tools.builder import (
            XHANGGE_SNOWCODING_HITL_TOOLS,
            xhangge_build_coding_tools,
        )
        from snowcoding.agents.xhangge_coding_agent import XhanggeSnowcodingWorker
        from services.xhangge_agent_service import XhanggeAgentWorker

        # 课程状态机：建课 → 存大纲 → 推进章节（标记完成）
        sc_session = db.create_session()
        db.xhangge_set_session_mode(sc_session, "snowcoding")
        assert db.xhangge_get_session_state(sc_session).chat_mode == "snowcoding"
        proj = temp_path / "snowcoding project"
        proj.mkdir(exist_ok=True)
        db.xhangge_ensure_course(sc_session, str(proj))
        db.xhangge_save_course_outline(sc_session, "Java 基础", ["变量", "分支", "循环"])
        assert db.xhangge_set_course_chapter(sc_session, 2) is True
        assert db.xhangge_set_course_chapter(sc_session, 99) is False
        course = db.xhangge_get_course(sc_session)
        assert course.current_chapter == 2 and course.chapters[0]["done"]

        # 教学提示词注入了阶段与项目目录
        prompt = build_snowcoding_system_prompt(
            "杂狗", course, xhangge_skills_catalog_text(), str(proj))
        assert "snowcoding" in prompt and "第 2" in prompt and str(proj) in prompt

        # 工具：沙箱内写文件自动放行、越界被拦、危险命令黑名单、HITL 集合正确
        saved = {}
        tools = {t.name: t for t in xhangge_build_coding_tools(
            {}, str(proj), lambda *a: None,
            lambda t, ch: saved.update(ch=ch), lambda i: 1 <= i <= 3)}
        assert "xhangge_write_file" not in XHANGGE_SNOWCODING_HITL_TOOLS
        assert set(XHANGGE_SNOWCODING_HITL_TOOLS) == {"xhangge_delete_file", "xhangge_run_command"}
        tools["xhangge_write_file"].invoke(
            {"path": "第01章-变量/Ex.java", "content": "// 练习\nclass Ex {}"})
        assert (proj / "第01章-变量/Ex.java").is_file()
        assert "class Ex" in tools["xhangge_read_file"].invoke({"path": "第01章-变量/Ex.java"})
        assert "工作目录外" in tools["xhangge_write_file"].invoke({"path": "../evil", "content": "x"})
        assert not (temp_path / "evil").exists()
        assert "黑名单" in tools["xhangge_run_command"].invoke({"command": "rm -rf /"})
        assert "Java" in tools["xhangge_load_skill"].invoke({"name": "java-basics"})

        assert issubclass(XhanggeSnowcodingWorker, XhanggeAgentWorker)

        # 验证 worker 的进度回写回调（工具 → 数据库 → course_updated 信号）这条集成链路。
        run_session = db.create_session()
        db.xhangge_set_session_mode(run_session, "snowcoding")
        db.xhangge_ensure_course(run_session, str(proj))
        run_course = db.xhangge_get_course(run_session)
        worker = XhanggeSnowcodingWorker(
            db, run_session, [{"role": "user", "content": "想学 python 基础"}],
            {"username": "杂狗"}, run_course, str(proj))
        updated = []
        worker.course_updated.connect(lambda: updated.append(True))
        worker._save_outline("Python 基础", ["变量", "函数"])
        assert worker._set_chapter(2) is True
        assert worker._set_chapter(99) is False
        assert len(updated) == 2  # 两次有效回写各发一次信号；越界不发
        after = db.xhangge_get_course(run_session)
        assert after.total_chapters == 2 and after.current_chapter == 2
        return "snowcoding course state, prompt, sandbox tools, HITL set, worker callbacks"



    def agent_context_and_rag():
        import config.xhangge_settings as cfg
        from agent_context.builder import build_agent_middlewares, xhangge_decorate_user_text
        from services.xhangge_kb_service import (
            _xhangge_bm25_rank, _xhangge_online_rerank, _xhangge_tokenize,
        )

        settings = cfg.load_xhangge_settings()
        # 用户消息装饰：时间戳前缀 + 系统状态（不进系统提示词）
        decorated = xhangge_decorate_user_text("读个文件", settings, str(temp_path))
        assert decorated.startswith("[") and "系统状态" in decorated

        # 五状态栏 + 五层压缩 → middleware（桩模型即可构造）
        from langchain_core.language_models.fake_chat_models import FakeListChatModel
        stub = FakeListChatModel(responses=["ok"])
        names = [type(m).__name__ for m in build_agent_middlewares(settings, stub, str(temp_path))]
        assert "XhanggeDetailedErrorMiddleware" in names
        assert "XhanggeToolCounterMiddleware" in names
        assert "XhanggeTimestampMiddleware" in names
        assert "TodoListMiddleware" in names
        assert any("Summariz" in n for n in names)
        # 全部关掉 → 空列表
        off = dict(settings)
        off["agent_status"] = {k: False for k in settings["agent_status"]}
        off["agent_compaction"] = {k: False for k in settings["agent_compaction"]}
        assert build_agent_middlewares(off, stub, str(temp_path)) == []

        # 真实分词 + 真实 BM25（jieba + rank_bm25）
        toks = _xhangge_tokenize("雪花喵学习 Java 变量 variable")
        assert "java" in toks and "变量" in toks
        docs = ["Java 变量用来存数据喵", "Python 列表很好用", "变量和常量的区别"]
        ranked = _xhangge_bm25_rank(docs, "变量是什么", 2)
        assert ranked and "变量" in ranked[0]
        # 在线 rerank 未配置 → None（走本地回退）
        assert _xhangge_online_rerank("x", [], 10) is None

        # 状态栏 middleware 真正包裹工具调用：计数 + 时间戳前缀、详细错误
        from langchain.agents import create_agent
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from langchain_core.outputs import ChatGeneration, ChatResult
        from langchain_core.tools import tool

        @tool
        def ping(x: str) -> str:
            """返回 pong。"""
            return "pong-" + x

        class OneToolModel(BaseChatModel):
            @property
            def _llm_type(self):
                return "mw-selftest"

            def bind_tools(self, tools, **k):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **k):
                if any(isinstance(m, ToolMessage) for m in messages):
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="", tool_calls=[{"name": "ping", "args": {"x": "a"},
                                             "id": "p1", "type": "tool_call"}]))])

        only_status = dict(settings)
        only_status["agent_status"] = {"timestamp": True, "tool_counter": True,
                                       "detailed_error": True, "todo": False, "system_state": False}
        only_status["agent_compaction"] = {k: False for k in settings["agent_compaction"]}
        mws = build_agent_middlewares(only_status, None, str(temp_path))
        agent = create_agent(OneToolModel(), [ping], middleware=mws)
        result = agent.invoke({"messages": [HumanMessage(content="hi")]})
        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert tool_msgs and "Tool call #1 for 'ping'" in tool_msgs[0].content
        assert "pong-a" in tool_msgs[0].content
        return "status middlewares, 5-layer compaction toggles, real jieba+bm25, online-rerank fallback"

    class _SyncScheduler:
        """同步执行的桩调度器：自检里后台记忆任务立即跑完，便于断言。"""

        def submit(self, name, fn, *args, category=None, session_id=None, wait_idle=True, **kw):
            class _Ctx:
                cancelled = False

                def progress(self, text):
                    pass

            fn(_Ctx(), *args, **kw)
            return 1

    class _HashEmbedder:
        """确定性哈希向量：不连 Ollama 也能跑通长期记忆的向量存取。"""

        def _vec(self, text):
            import hashlib
            vec = [0.0] * 64
            for token in str(text):
                vec[int(hashlib.md5(token.encode()).hexdigest(), 16) % 64] += 1.0
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            return [v / norm for v in vec]

        def get_text_embedding(self, text):
            return self._vec(text)

        def get_query_embedding(self, text):
            return self._vec(text)

    def _memory_service(embedder=None, llm_factory=None, scheduler=None, tag="check"):
        from cryptography.fernet import Fernet
        from langchain_core.language_models.fake_chat_models import FakeListChatModel
        from memory.service import XhanggeMemoryService

        return XhanggeMemoryService(
            memory_db_path=temp_path / f"mem-{tag}.db",
            chroma_dir=temp_path / f"mem-{tag}-chroma",
            entity_db_path=temp_path / f"entity-{tag}.db",
            entity_key=Fernet.generate_key(),
            embedder=embedder or _HashEmbedder(),
            llm_factory=llm_factory or (lambda _db: FakeListChatModel(responses=["{}"] * 200)),
            scheduler=scheduler or _SyncScheduler(),
        )

    def memory_system():
        settings = cfg.load_xhangge_settings()
        svc = _memory_service()
        sid = db.create_session()
        db.xhangge_set_session_memory_enabled(sid, True)
        for user_text in ("我叫小明，我的生日是2001.06.20", "再强调一次，我叫小明"):
            db.add_message(sid, "user", user_text)
            db.add_message(sid, "assistant", "记住啦喵")
            svc.on_turn_finished(db, sid, settings)
        names = [e for e in svc.entities.list_entities() if "小明" in str(e.get("value", ""))]
        assert names and names[0].get("status") == "confirmed", svc.entities.list_entities()
        raw = (temp_path / "entity-check.db").read_bytes()
        assert "小明".encode("utf-8") not in raw, "实体值未加密"
        message = svc.build_memory_message(db, sid, "我叫什么名字？", settings)
        assert message and "小明" in message, message
        other = db.create_session()
        db.xhangge_set_session_memory_enabled(other, True)
        assert not svc.short_term(other)["confirmed_facts"], "会话短期记忆未隔离"
        usage = svc.context_usage(db, sid, system_prompt="系统提示", messages=db.get_messages(sid),
                                  window=32768)
        assert usage["used"] > 0 and 0 < usage["ratio"] < 1
        assert svc.budget._get_encoder() is not None, "tiktoken 编码表不可用（未随应用打包？）"
        svc.on_session_deleted(sid)
        return "short-term, encrypted entity confirm, retrieval gate, isolation, token budget"

    def agent_runtime_flow():
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration, ChatResult
        from agent_runtime.trace import XhanggeTraceStore
        from agent_runtime.worker import XhanggeAgentRuntimeWorker

        class StepModel(BaseChatModel):
            @property
            def _llm_type(self):
                return "runtime-selftest"

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                return ChatResult(generations=[ChatGeneration(
                    message=AIMessage(content="这一步完成啦喵"))])

        store = XhanggeTraceStore(temp_path / "trace-check.db")
        results = {}
        for tier, text in (("low", "你好呀"), ("high", "帮我写一篇关于春天的作文")):
            sid = db.create_session()
            db.add_message(sid, "user", text)
            worker = XhanggeAgentRuntimeWorker(
                db, sid, db.get_messages(sid),
                dict(cfg.load_xhangge_settings(), agent_work_dir=str(temp_path)),
                tier=tier, trace_store=store, embedder=False)
            got = {"info": [], "finished": [], "errors": []}
            worker.run_info.connect(got["info"].append)
            worker.stream_finished.connect(got["finished"].append)
            worker.stream_error.connect(got["errors"].append)
            with patch("services.xhangge_llm_router.xhangge_get_llm",
                       lambda _db, streaming=True, fresh=False, temperature=0.7: StepModel()):
                worker.run()
            assert not got["errors"] and got["finished"] and got["finished"][0], got
            kinds = {e["kind"] for e in store.get_events(worker.run_id)}
            assert {"run_start", "route", "run_end"} <= kinds, kinds
            results[tier] = got["info"][0]["execution"]
        assert results["low"] == "react" and results["high"] == "workflow", results
        store.close()
        return f"react + workflow runs with trace ({results})"

    def safety_mechanisms():
        from agent_safety import XhanggeSafetyCoordinator, XhanggeWorkspaceManager

        coord = XhanggeSafetyCoordinator(db_path=temp_path / "safety-check.db")
        lease = coord.acquire("task", "s1", expected_seconds=20)
        assert lease is not None and lease.generation == 1
        assert coord.acquire("task", "s1", expected_seconds=20) is None, "未过期租约被抢占"
        assert coord.commit_result(lease, "ok") and coord.get_result("task", "s1")[1] == "ok"
        coord.release(lease)
        repo = temp_path / "safety repo"
        repo.mkdir(exist_ok=True)
        (repo / "a.py").write_text("print(1)\n", encoding="utf-8")
        workspace = XhanggeWorkspaceManager(repo)
        assert workspace.ensure_repo(ask_human=lambda question: True)
        assert (repo / ".gitignore").is_file()
        created = workspace.create_worktree("task", "s1")
        assert created is not None and Path(created[0]).is_dir()
        workspace.remove_worktree(created[0], created[1])
        coord.close()
        return "lease/generation/fencing, git repo init with .gitignore, worktree"

    def live_runtime_and_memory():
        settings = cfg.load_xhangge_settings()
        from services.xhangge_llm_router import xhangge_get_llm
        svc = _memory_service(
            embedder=kb._xhangge_make_embedding(), tag="live",
            llm_factory=lambda d: xhangge_get_llm(d, streaming=False, fresh=True, temperature=0))
        sid = db.create_session()
        db.xhangge_set_session_memory_enabled(sid, True)
        db.add_message(sid, "user", "我叫小红，我在学 Python 循环")
        db.add_message(sid, "assistant", "好的喵")
        svc.on_turn_finished(db, sid, settings)
        message = svc.build_memory_message(db, sid, "你还记得我叫什么吗？", settings)
        assert message and "小红" in message, message

        from agent_runtime.trace import XhanggeTraceStore
        from agent_runtime.worker import XhanggeAgentRuntimeWorker

        store = XhanggeTraceStore(temp_path / "trace-live.db")
        rid = db.create_session()
        db.add_message(rid, "user", "用一句话介绍你自己")
        worker = XhanggeAgentRuntimeWorker(
            db, rid, db.get_messages(rid), dict(settings, agent_work_dir=str(temp_path)),
            tier="low", trace_store=store, embedder=False, memory_context=message)
        finished, errors = [], []
        worker.stream_finished.connect(finished.append)
        worker.stream_error.connect(errors.append)
        worker.run()
        store.close()
        assert not errors and finished, errors
        return "real bge-m3 memory retrieval + real qwen2.5 runtime turn"

    try:
        check("PDF/DOCX parsing", document_formats)
        check("Chroma persistent operations", chroma_storage)
        check("dynamic model/search providers", model_clients)
        check("Agent HITL and sandbox", agent_approval)
        check("agent context + real RAG", agent_context_and_rag)
        check("memory system", memory_system)
        check("agent runtime (router/workflow/trace)", agent_runtime_flow)
        check("max-tier safety (lease/git worktree)", safety_mechanisms)
        check("learning document workflows", skills)
        check("snowcoding teaching mode", snowcoding)
        check("GUI rendering and lifecycle", gui)
        if with_ollama:
            check("live local model and RAG", live_models)
            check("live memory + agent runtime", live_runtime_and_memory)
    finally:
        db.close()
