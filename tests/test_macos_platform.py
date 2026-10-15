"""Regression tests for macOS compatibility without user data or downloads."""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import xhangge_settings as cfg
from services import xhangge_ollama_deploy as deploy
from services.xhangge_agent_service import _xhangge_command_env


class MacOSPlatformTests(unittest.TestCase):
    def test_frozen_models_are_outside_bundle(self):
        spec = importlib.util.spec_from_file_location("settings_under_test", cfg.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch.object(sys, "platform", "darwin"), patch.object(sys, "frozen", True, create=True):
            spec.loader.exec_module(module)
        self.assertEqual(module.XHANGGE_LOCAL_MODEL_DIR, Path.home() / ".xh_snowcat/local_model")
        self.assertEqual(module.DB_PATH, cfg.DB_PATH)
        self.assertEqual(
            module.XHANGGE_CATGIRL_DIR,
            Path(sys.executable).resolve().parent.parent / "Resources/assets/xhangge_catgirl",
        )

    def test_development_model_path_is_preserved(self):
        self.assertEqual(cfg.XHANGGE_LOCAL_MODEL_DIR, Path(cfg.__file__).resolve().parent.parent / "local_model")

    def test_finder_path_append_preserves_user_priority(self):
        with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, {"PATH": "/custom/bin:/usr/bin"}):
            result = _xhangge_command_env()["PATH"].split(":")
            self.assertEqual(result[:2], ["/custom/bin", "/usr/bin"])
            self.assertIn("/opt/homebrew/bin", result)
            self.assertIn("/usr/local/bin", result)
            self.assertEqual(os.environ["PATH"], "/custom/bin:/usr/bin")

    def test_finder_discovers_user_app(self):
        with tempfile.TemporaryDirectory(prefix="snowcat user ") as tmp:
            cli = Path(tmp) / "Applications/Ollama.app/Contents/Resources/ollama"
            cli.parent.mkdir(parents=True)
            cli.write_text("#!/bin/sh\nexit 0\n")
            cli.chmod(0o755)
            valid = deploy._xhangge_is_executable

            def only_fixture(path):
                return str(path) == str(cli) and valid(path)

            with patch.object(Path, "home", return_value=Path(tmp)), \
                    patch.object(deploy.shutil, "which", return_value=None), \
                    patch.object(deploy, "_xhangge_is_executable", side_effect=only_fixture):
                self.assertEqual(deploy.xhangge_find_ollama(), str(cli))

    def test_nonexecutable_is_not_an_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ollama"
            target.touch()
            target.chmod(0o644)
            self.assertFalse(deploy._xhangge_is_executable(target))
            self.assertFalse(deploy._xhangge_is_executable(Path(tmp)))

    def test_bare_gguf_does_not_block_pull(self):
        with patch.object(deploy, "xhangge_list_installed_models", return_value=[]), \
                patch.object(deploy, "xhangge_scan_local_models", return_value=["qwen2.5-7b.gguf"]):
            self.assertFalse(deploy.xhangge_is_model_installed("qwen2.5:7b"))

    def test_model_tags_are_not_confused(self):
        self.assertFalse(deploy.xhangge_model_name_matches("qwen2.5:3b", "qwen2.5:7b"))
        self.assertTrue(deploy.xhangge_model_name_matches("bge-m3:latest", "bge-m3"))
        with patch.object(deploy, "xhangge_list_installed_models", return_value=["qwen2.5:7b", "bge-m3:latest"]):
            self.assertTrue(deploy.xhangge_is_model_installed("qwen2.5:7b"))
            self.assertFalse(deploy.xhangge_is_model_installed("qwen2.5:3b"))
            self.assertTrue(deploy.xhangge_is_model_installed("bge-m3"))

    def test_install_cancel_emits_failure(self):
        worker = deploy.XhanggeOllamaInstallWorker()
        results = []
        worker.install_finished.connect(lambda *args: results.append(args))
        worker.request_stop()
        with patch.object(deploy.requests, "get") as network:
            worker.run()
            network.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0][0])

    def test_install_never_overwrites_existing_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "Applications/Ollama.app"
            target.mkdir(parents=True)
            sentinel = target / "existing"
            sentinel.write_text("preserve")
            worker = deploy.XhanggeOllamaInstallWorker()
            results = []
            worker.install_finished.connect(lambda *args: results.append(args))
            with patch.object(sys, "platform", "darwin"), patch.object(Path, "home", return_value=Path(tmp)), \
                    patch.object(deploy.requests, "get") as network:
                worker.run()
                network.assert_not_called()
            self.assertFalse(results[0][0])
            self.assertEqual(sentinel.read_text(), "preserve")

    def test_gguf_directory_error_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / "file"
            blocked.touch()
            worker = deploy.XhanggeModelDownloadWorker("qwen2.5:7b")
            results = []
            worker.download_finished.connect(lambda *args: results.append(args))
            with patch.object(cfg, "XHANGGE_LOCAL_MODEL_DIR", blocked / "models"):
                worker.run()
            self.assertFalse(results[0][0])

    @unittest.skipUnless(sys.platform == "darwin", "requires native ditto")
    def test_ditto_preserves_bundle_permissions_and_links(self):
        with tempfile.TemporaryDirectory(prefix="snowcat install ") as tmp:
            root = Path(tmp)
            source = root / "source/Ollama.app"
            resources = source / "Contents/Resources"
            resources.mkdir(parents=True)
            (source / "Contents/Info.plist").write_text("test-fixture")
            cli = resources / "ollama"
            cli.write_text("#!/bin/sh\nexit 0\n")
            cli.chmod(0o755)
            (resources / "ollama-link").symlink_to("ollama")
            archive = root / "fixture.zip"
            subprocess.run(["/usr/bin/ditto", "-c", "-k", "--keepParent", str(source), str(archive)], check=True)
            real_run = subprocess.run
            calls = []

            def run(args, **kwargs):
                calls.append(args)
                if args[0] == "/usr/bin/open":
                    return subprocess.CompletedProcess(args, 0)
                return real_run(args, **kwargs)

            target = root / "User Applications/Ollama.app"
            with patch.object(deploy.subprocess, "run", side_effect=run):
                deploy.XhanggeOllamaInstallWorker()._install_macos(archive, root / "stage", target)
            installed = target / "Contents/Resources"
            self.assertTrue(os.access(installed / "ollama", os.X_OK))
            self.assertTrue((installed / "ollama-link").is_symlink())
            self.assertIn(["/usr/bin/open", str(target)], calls)


if __name__ == "__main__":
    unittest.main()
