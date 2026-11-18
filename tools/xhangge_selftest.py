"""Isolated checks used by the standalone macOS application and CI-like smoke runs."""

from __future__ import annotations

import importlib
import json
import tempfile
from pathlib import Path


def _check(checks, failures, name, function):
    try:
        value = function()
        checks.append({"name": name, "ok": True, "detail": str(value or "ok")})
        return value
    except Exception as error:  # keep every failure visible in the report
        import traceback
        failures.append(f"{name}: {type(error).__name__}: {error}")
        checks.append({"name": name, "ok": False, "detail": traceback.format_exc()})
        return None


def run_selftest(with_ollama=False, screenshot_dir=None) -> dict:
    checks = []
    failures = []

    import config.xhangge_settings as settings

    _check(checks, failures, "platform", lambda: {
        "python": __import__("sys").version.split()[0],
        "machine": __import__("platform").machine(),
        "frozen": bool(getattr(__import__("sys"), "frozen", False)),
    })

    def assets_check():
        required = [
            settings.XHANGGE_CATGIRL_DIR / name
            for name in ("avatar.png", "stand.png", "run_1.png", "run_2.png", "turn.png")
        ]
        required += [settings.xhangge_assets_dir() / name for name in (
            "icon.icns", "xhangge_checkmark.png", "xhangge_splash_text.png",
        )]
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise FileNotFoundError(", ".join(missing))
        from PIL import Image
        for path in required:
            if path.suffix.lower() in {".png", ".jpg", ".jpeg"}:
                with Image.open(path) as image:
                    image.verify()
        return f"{len(required)} assets"

    _check(checks, failures, "bundle resources", assets_check)

    def imports_check():
        modules = (
            "pydantic_core", "PySide6", "chromadb", "langchain",
            "langchain_ollama", "langchain_openai", "langgraph",
            "llama_index.core", "llama_index.embeddings.ollama",
            "pypdf", "docx2txt", "ddgs", "tiktoken", "certifi",
        )
        for module in modules:
            importlib.import_module(module)
        return f"{len(modules)} runtime modules"

    _check(checks, failures, "runtime imports", imports_check)

    with tempfile.TemporaryDirectory(prefix="snowcat-selftest-") as temp:
        temp_path = Path(temp)
        original = {
            name: getattr(settings, name)
            for name in (
                "XHANGGE_DATA_DIR", "DB_PATH", "SETTINGS_PATH",
                "XHANGGE_CHROMA_DIR", "XHANGGE_KB_FILES_DIR",
                "XHANGGE_USER_AVATAR", "XHANGGE_LOCAL_MODEL_DIR",
                "XHANGGE_MEMORY_DB", "XHANGGE_MEMORY_CHROMA_DIR", "XHANGGE_ENTITY_DB",
                "XHANGGE_TRACE_DB", "XHANGGE_SAFETY_DB",
            )
        }
        settings.XHANGGE_DATA_DIR = temp_path
        settings.DB_PATH = temp_path / "chat.db"
        settings.SETTINGS_PATH = temp_path / "settings.json"
        settings.XHANGGE_CHROMA_DIR = temp_path / "chroma"
        settings.XHANGGE_KB_FILES_DIR = temp_path / "kb-files"
        settings.XHANGGE_USER_AVATAR = temp_path / "avatar.png"
        settings.XHANGGE_LOCAL_MODEL_DIR = temp_path / "local-model"
        settings.XHANGGE_MEMORY_DB = temp_path / "memory.db"
        settings.XHANGGE_MEMORY_CHROMA_DIR = temp_path / "memory-chroma"
        settings.XHANGGE_ENTITY_DB = temp_path / "entity.db"
        settings.XHANGGE_TRACE_DB = temp_path / "trace.db"
        settings.XHANGGE_SAFETY_DB = temp_path / "safety.db"
        # 记忆单例：用临时路径 + 临时密钥，自检绝不触碰真实钥匙串与用户记忆
        try:
            from cryptography.fernet import Fernet
            import memory.service as memory_service

            memory_service._xhangge_memory_service = memory_service.XhanggeMemoryService(
                entity_key=Fernet.generate_key())
        except Exception:
            pass
        try:
            def db_check():
                from models.xhangge_db import XhanggeDatabase
                db = XhanggeDatabase(settings.DB_PATH)
                session_id = db.create_session()
                db.add_message(session_id, "user", "selftest")
                if not db.get_messages(session_id):
                    raise AssertionError("message CRUD failed")
                db.close()
                return "SQLite session/message CRUD"

            _check(checks, failures, "isolated SQLite", db_check)

            def settings_check():
                settings.xhangge_ensure_dirs()
                settings.save_xhangge_settings({"theme": "dark"})
                loaded = settings.load_xhangge_settings()
                if loaded["theme"] != "dark":
                    raise AssertionError("settings roundtrip failed")
                return str(temp_path)

            _check(checks, failures, "isolated settings paths", settings_check)

            def parser_check():
                from services.xhangge_kb_service import xhangge_chunk_text, xhangge_parse_file
                text = temp_path / "sample.txt"
                text.write_text("macOS arm64 独立应用测试。知识库解析测试。", encoding="utf-8")
                if not xhangge_parse_file(text) or not xhangge_chunk_text("测试文本"):
                    raise AssertionError("text parser/chunker failed")
                return "text parse and chunk"

            _check(checks, failures, "document parser", parser_check)

            def path_check():
                from services.xhangge_ollama_deploy import xhangge_scan_local_models
                settings.XHANGGE_LOCAL_MODEL_DIR.mkdir()
                (settings.XHANGGE_LOCAL_MODEL_DIR / "sample.gguf").touch()
                if "sample.gguf" not in xhangge_scan_local_models():
                    raise AssertionError("model path check failed")
                return str(settings.XHANGGE_LOCAL_MODEL_DIR)

            _check(checks, failures, "writable model path", path_check)

            def snowcoding_skills_check():
                # 冻结 app 里也要能加载到技术栈脚手架 .md（验证打包是否带上）
                from snowcoding.skills.registry import (
                    xhangge_list_skills,
                    xhangge_load_skill,
                )
                names = [n for n, _ in xhangge_list_skills()]
                if len(names) < 5:
                    raise AssertionError(f"too few skills loaded: {names}")
                if not xhangge_load_skill(names[0]):
                    raise AssertionError("skill body empty")
                return f"{len(names)} tech-stack skills on demand"

            _check(checks, failures, "snowcoding skills", snowcoding_skills_check)
            from tools.xhangge_regression import run_checks

            run_checks(lambda name, fn: _check(checks, failures, name, fn),
                       temp_path, with_ollama, screenshot_dir)
        finally:
            for name, value in original.items():
                setattr(settings, name, value)

    def ollama_check():
        from services.xhangge_chat_service import check_ollama_status
        alive, ready = check_ollama_status(model=settings.XHANGGE_MODEL_NAME)
        if not alive:
            raise RuntimeError("Ollama is not reachable")
        return {"alive": alive, "model_ready": ready}

    if with_ollama:
        _check(checks, failures, "Ollama service", ollama_check)

    return {"ok": not failures, "checks": checks, "failures": failures}


if __name__ == "__main__":
    print(json.dumps(run_selftest(), ensure_ascii=False, indent=2))
