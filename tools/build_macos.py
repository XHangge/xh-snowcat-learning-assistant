"""Build and verify the standalone Apple Silicon application (no Python needed to run)."""

import importlib.util
import os
import platform
import subprocess
import sys
from pathlib import Path


def _build_env():
    """打包环境：SOCKS 形式的 ALL_PROXY 会让 httpx 在导入时就报缺 socksio，
    PyInstaller 收集 langchain_ollama 等子模块时会因此失败、静默漏打包。"""
    env = dict(os.environ)
    if importlib.util.find_spec("socksio") is None:
        for key in ("ALL_PROXY", "all_proxy"):
            if env.get(key, "").lower().startswith("socks"):
                env.pop(key)
    return env


def main():
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("Please build using native arm64 Python on macOS.")
    if sys.version_info[:2] != (3, 12):
        raise SystemExit("Use Python 3.12 for this tested build configuration.")
    root = Path(__file__).resolve().parent.parent
    env = _build_env()
    subprocess.run([sys.executable, "-m", "pip", "check"], cwd=root, check=True, env=env)
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "snowcat.spec"],
        cwd=root, check=True, env=env,
    )
    bundle = root / "dist" / "snowcat.app"
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(bundle)],
        check=True,
    )
    subprocess.run(
        [str(bundle / "Contents" / "MacOS" / "snowcat"), "--selftest",
         "--selftest-output", str(root / "build" / "selftest-build.json")],
        cwd="/", check=True, timeout=180,
    )
    print(f"Verified application: {bundle}")
    print("Copy the complete .app to Applications; the source folder and Python are not needed.")
    print("This local build is ad-hoc signed, not Apple Developer ID notarized.")


if __name__ == "__main__":
    main()
