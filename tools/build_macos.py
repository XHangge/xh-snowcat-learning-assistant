"""Build and verify the standalone Apple Silicon application (no Python needed to run)."""

import platform
import subprocess
import sys
from pathlib import Path


def main():
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("Please build using native arm64 Python on macOS.")
    if sys.version_info[:2] != (3, 12):
        raise SystemExit("Use Python 3.12 for this tested build configuration.")
    root = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, "-m", "pip", "check"], cwd=root, check=True)
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "snowcat.spec"],
        cwd=root, check=True,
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
