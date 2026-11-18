# Author: xhangge
# Apple Silicon standalone application. Build on macOS with Python 3.12 arm64.
import platform
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

if sys.platform != "darwin" or platform.machine() != "arm64":
    raise SystemExit("snowcat.spec requires a native Apple Silicon macOS build environment")

root = Path(SPECPATH)
datas = [(str(root / "assets"), "assets"), (str(root / "LICENSE"), ".")]
# snowcoding 的技术栈脚手架是 .md 数据文件，必须随包带上（否则 app 里加载不到）。
datas += [(str(root / "snowcoding" / "skills"), "snowcoding/skills")]
hiddenimports = []
# 本项目自己的包里有按名字动态导入的模块（agent_runtime 用 importlib 加载规划/编排/安全），
# 静态分析看不到，全部显式收进来。
for package in ("agent_runtime", "agent_safety", "memory", "agent_context", "snowcoding"):
    hiddenimports += collect_submodules(package)

# These packages load providers, storage implementations and tokenizers by name.
# Keep their resources/metadata instead of relying solely on static import analysis.
for package in (
    "chromadb", "ddgs", "langchain.agents", "langchain_core",
    "langchain_ollama", "langchain_openai", "langgraph",
    "llama_index.core", "llama_index.embeddings.ollama", "tiktoken_ext",
):
    hiddenimports += collect_submodules(
        package, filter=lambda name: ".tests" not in name and ".testing" not in name,
    )

for package in ("chromadb", "ddgs", "llama_index.core", "certifi", "jieba"):
    datas += collect_data_files(package)

for distribution in (
    "chromadb", "ddgs", "langchain", "langchain-core", "langchain-ollama",
    "langchain-openai", "langgraph", "llama-index-core",
    "llama-index-embeddings-ollama", "pypdf", "tiktoken",
):
    datas += copy_metadata(distribution)

a = Analysis(
    [str(root / "main.py")],
    pathex=[str(root)],
    binaries=[],
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # No optional reranker/search backends are removed to reduce bundle size.
    excludes=["tkinter", "PyQt5", "PyQt6", "PySide2"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="snowcat",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    argv_emulation=False,
    target_arch="arm64",
    codesign_identity=None,  # PyInstaller applies an ad-hoc signature for local use.
    entitlements_file=None,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="snowcat")
app = BUNDLE(
    coll,
    name="snowcat.app",
    icon=str(root / "assets" / "icon.icns"),
    bundle_identifier="com.xhangge.snowcat",
    info_plist={
        "CFBundleName": "snowcat",
        "CFBundleDisplayName": "snowcat",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundleVersion": "1.0.0",
        "LSMinimumSystemVersion": "15.0",
        "LSArchitecturePriority": ["arm64"],
        "LSRequiresNativeExecution": True,
        "NSHighResolutionCapable": True,
        "NSPrincipalClass": "NSApplication",
        "NSHumanReadableCopyright": "Created by xhangge",
    },
)
