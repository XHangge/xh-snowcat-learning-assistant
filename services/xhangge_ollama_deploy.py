# Author: xhangge
# This project is created by xhangge
"""
xhangge_ollama_deploy —— 一键部署本地模型

功能：在软件里点一个按钮，就能把大模型下载到本地，
不用让用户自己开终端敲 `ollama pull qwen2.5:7b`。

【怎么实现的】
底层就是调用 Ollama 的命令行工具：
    ollama pull qwen2.5:7b
用 Python 的 subprocess 启动这个命令，然后一行一行读它打印的输出，
从里面把下载进度（百分比）解析出来，通过 Qt 信号发给界面的进度条。

【为什么必须放在后台线程（QThread）】
下载一个模型要好几分钟。如果在界面线程里等，整个窗口会卡死成"白屏无响应"。
放到后台线程后，界面照样能拖动、能聊天，进度条实时跳动。

【安全说明】
调用命令时用的是"参数数组"形式 ["ollama", "pull", 模型名]，
而不是把命令拼成一个字符串交给 shell 执行。
这样即使模型名里包含特殊字符，也不会被当成命令执行（防命令注入）。
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
from PySide6.QtCore import QThread, Signal

from config import xhangge_settings as xhangge_config


def _xhangge_is_executable(path):
    """判断路径是否为可执行文件（允许指向它的符号链接）。"""
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def xhangge_find_ollama():
    """找到 ollama 命令在哪儿，兼容 Finder 启动时的精简 PATH。"""
    found = shutil.which("ollama")
    if _xhangge_is_executable(found):
        return found

    if sys.platform == "win32":
        for name in ("ollama.exe", "ollama.bat", "ollama.cmd"):
            found = shutil.which(name)
            if _xhangge_is_executable(found):
                return found

    home = str(Path.home())
    candidates = (
        "/usr/local/bin/ollama",
        "/opt/homebrew/bin/ollama",
        "/usr/bin/ollama",
        "/Applications/Ollama.app/Contents/Resources/ollama",
        os.path.join(home, "Applications", "Ollama.app", "Contents", "Resources", "ollama"),
        os.path.join(home, "AppData", "Local", "Programs", "Ollama", "ollama.exe"),
        os.path.join(home, "AppData", "Local", "Programs", "Ollama", "ollama app.exe"),
        "C:/Program Files/Ollama/ollama.exe",
    )
    for candidate in candidates:
        if _xhangge_is_executable(candidate):
            return candidate
    return None



def xhangge_list_installed_models():
    """查本地已经装了哪些模型（走 Ollama 的 HTTP 接口，不用命令行）。

    返回模型名列表，例如 ["qwen2.5:7b", "bge-m3:latest"]。
    连不上 Ollama 时返回空列表（而不是报错），
    让界面能平静地显示"一个都没有"。
    """
    try:
        r = requests.get(
            xhangge_config.OLLAMA_BASE_URL + "/api/tags",
            timeout=(3, 10),
        )
        r.raise_for_status()
        return [m.get("name", "") for m in r.json().get("models", [])]
    except (requests.RequestException, ValueError):
        return []


def xhangge_is_model_installed(model_name):
    """兼容旧调用入口：独立 GGUF 不代表已经导入 Ollama。"""
    return xhangge_is_ollama_model_installed(model_name)


def xhangge_model_name_matches(installed_name, requested_name):
    """匹配 Ollama 模型名；请求带 tag 时必须精确匹配。"""
    if installed_name == requested_name:
        return True
    if ":" in requested_name:
        return False
    return installed_name.split(":")[0] == requested_name.split(":")[0]


def xhangge_is_ollama_model_installed(model_name):
    """只根据 Ollama 的模型列表判断，避免误把 GGUF 文件当成可聊天模型。"""
    return any(
        xhangge_model_name_matches(name, model_name)
        for name in xhangge_list_installed_models()
    )


# 状态缓存：启动时探测一次，设置窗直接读，别每次打开都跑 ollama -v + /api/tags
_xhangge_status_cache = None  # {"ollama_ok", "version", "models", "model_id"}


def xhangge_detect_status(model_id):
    """探测 Ollama + 已装模型并缓存。返回 (ollama_ok, version, models)。

    这是唯一的"真实探测"入口：启动时调用一次、切换模型时调用一次，
    设置窗只读缓存，不再重复跑脚本。
    """
    global _xhangge_status_cache
    ollama_ok, version = xhangge_detect_ollama()
    models = xhangge_list_installed_models() if ollama_ok else []
    _xhangge_status_cache = {
        "ollama_ok": ollama_ok,
        "version": version,
        "models": models,
        "model_id": model_id,
    }
    return ollama_ok, version, models


def xhangge_get_cached_status():
    """拿缓存的状态（可能为 None，表示还没探测过）。"""
    return _xhangge_status_cache


def xhangge_detect_ollama():
    """探测 Ollama 装没装、能不能用（实际跑一下 `ollama -v`）。

    比 shutil.which 更可靠——有的机器 PATH 里没有 ollama 但程序其实装了；
    也有"文件在但跑不起来"的情况。这里直接执行版本命令验证。
    返回 (装了吗, 版本号或 None)。
    """
    exe = xhangge_find_ollama()
    if exe is None:
        return False, None
    try:
        r = subprocess.run(
            [exe, "-v"],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
        if r.returncode == 0:
            line = (r.stdout or r.stderr or "").strip()
            return True, (line.splitlines()[0] if line else "已安装")
        return False, None
    except (OSError, subprocess.SubprocessError):
        return False, None


def xhangge_scan_local_models():
    """扫描本地手动下载的 gguf 模型（项目 local_model 文件夹 + 数据目录）。

    返回 gguf 文件名列表（如 ["qwen2.5-7b-instruct-q4_k_m.gguf"]）。
    只按扩展名识别，不做内容校验。
    """
    import os

    found = []
    for folder in (
        xhangge_config.XHANGGE_LOCAL_MODEL_DIR,
        xhangge_config.XHANGGE_DATA_DIR,
    ):
        try:
            for entry in os.scandir(folder):
                if entry.is_file() and entry.name.lower().endswith(".gguf"):
                    found.append(entry.name)
        except OSError:
            pass
    return found


class XhanggeOllamaPullWorker(QThread):
    """后台下载模型的工作线程。

    使用方式（由设置窗口调用）：
        worker = XhanggeOllamaPullWorker("qwen2.5:3b")
        worker.pull_progress.connect(进度条更新函数)
        worker.pull_finished.connect(下载结束的处理函数)
        worker.start()
    """

    # ---- 对外信号 ----
    # 进度更新（参数：百分比 0-100，给用户看的状态文字）
    # 百分比传 -1 表示"还不知道总量"，界面会切换成猫娘左右跑的不确定模式
    pull_progress = Signal(int, str)
    # 下载结束（参数：成功了吗，结果消息）
    pull_finished = Signal(bool, str)

    def __init__(self, model_name, parent=None):
        super().__init__(parent)
        self.xhangge_model_name = model_name
        self._process = None        # subprocess 对象，取消时要杀掉它
        self._stop_requested = False

    def request_stop(self):
        """用户点了"取消下载"。

        这段在干什么：
        先做个标记，然后直接杀掉 ollama 进程。
        必须真的杀进程——光设标记没用，因为线程正卡在
        "读进程输出"这一行上等着，不杀它就永远等下去。
        """
        self._stop_requested = True
        if self._process is not None:
            try:
                self._process.terminate()   # 先礼貌地请它退出
            except Exception:
                pass

    def run(self):
        """线程主体：启动 ollama pull 并解析进度。"""
        exe = xhangge_find_ollama()
        if exe is None:
            self.pull_finished.emit(
                False,
                "找不到 Ollama 喵 😿\n\n"
                "请先去 https://ollama.com 下载安装 Ollama，\n"
                "安装好后重新打开雪花喵就行了喵～",
            )
            return

        try:
            # 用参数数组传命令，不经过 shell，避免命令注入
            self._process = subprocess.Popen(
                [exe, "pull", self.xhangge_model_name],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,   # 把错误输出也合并进来一起读
                text=True,                  # 按文本模式读，省得自己解码
                bufsize=1,                  # 行缓冲，有一行就能读到一行
                encoding="utf-8",
                errors="replace",           # 遇到解不开的字符就替换，不要崩
            )
        except OSError as e:
            self.pull_finished.emit(False, f"启动下载失败喵 😿\n{e}")
            return

        self.pull_progress.emit(-1, "雪花喵正在联系模型仓库喵…")

        last_percent = -1
        try:
            # ollama pull 的输出会不断刷新进度行，逐行读出来解析
            for raw_line in self._process.stdout:
                if self._stop_requested:
                    break
                line = raw_line.strip()
                if not line:
                    continue

                percent, label = self._xhangge_parse_line(line)
                if percent is not None and percent != last_percent:
                    last_percent = percent
                    self.pull_progress.emit(percent, label)
                elif percent is None and label:
                    # 解析不出百分比（比如 "verifying sha256"），
                    # 就发 -1 让界面显示不确定进度 + 这句状态文字
                    self.pull_progress.emit(-1, label)
        except Exception as e:
            self.pull_finished.emit(False, f"下载过程中出错喵 😿\n{e}")
            return
        finally:
            # 等进程真正结束，拿到它的退出码
            try:
                self._process.wait(timeout=10)
            except Exception:
                pass

        if self._stop_requested:
            self.pull_finished.emit(False, "下载被取消了喵～")
            return

        code = self._process.returncode
        if code == 0:
            # 方案 C：ollama pull 返回 0 还不够，再核对一眼模型是不是真的
            # 出现在已安装列表里（避免"返回 0 但没落盘"的边界情况）。
            if xhangge_is_model_installed(self.xhangge_model_name):
                self.pull_progress.emit(100, "下载完成喵！")
                self.pull_finished.emit(
                    True,
                    f"模型「{self.xhangge_model_name}」已经装好啦喵 🎉\n"
                    "现在就可以在设置里选它来聊天了喵～",
                )
            else:
                self.pull_finished.emit(
                    False,
                    "下载好像没成功喵 😿\n\n"
                    "ollama pull 结束了，但模型没出现在已安装列表里。\n"
                    "可能是磁盘满了、或者下载到一半被中断，再试一次喵～",
                )
        else:
            self.pull_finished.emit(
                False,
                f"下载失败喵 😿（退出码 {code}）\n\n"
                "常见原因：\n"
                "1. 网络不通，或者模型仓库访问慢\n"
                "2. 模型名字打错了\n"
                "3. 磁盘空间不够了",
            )

    @staticmethod
    def _xhangge_parse_line(line):
        """从 ollama pull 的一行输出里解析出进度。

        ollama 的输出大致长这样：
            pulling manifest
            pulling 2bada8a74506... 45% ▕███████    ▏ 2.1 GB/4.7 GB
            verifying sha256 digest
            success

        返回 (百分比或None, 状态文字)。
        解析不出百分比时百分比返回 None，界面就显示不确定进度。
        """
        # 找 "45%" 这样的百分比
        m = re.search(r"(\d{1,3})\s*%", line)
        percent = None
        if m:
            percent = max(0, min(100, int(m.group(1))))

        # 找 "2.1 GB/4.7 GB" 这样的大小信息，拼进状态文字更直观
        size_m = re.search(
            r"([\d.]+\s*[KMGT]?B)\s*/\s*([\d.]+\s*[KMGT]?B)", line
        )

        low = line.lower()
        if "pulling manifest" in low:
            label = "正在读取模型信息喵…"
        elif "verifying" in low:
            label = "正在校验文件喵…"
        elif "writing" in low or "extracting" in low:
            label = "正在解包喵…"
        elif "success" in low:
            label = "下载完成喵！"
        elif "already exists" in low:
            label = "这个模型已经装过了喵～"
        elif percent is not None:
            if size_m:
                label = f"下载中喵 {size_m.group(1)} / {size_m.group(2)}"
            else:
                label = "下载中喵…"
        else:
            # 认不出来的行就不打扰用户了
            label = ""
        return percent, label


class XhanggeOllamaInstallWorker(QThread):
    """后台安装 Ollama；macOS 保留 bundle 权限并安装到用户 Applications。"""

    install_progress = Signal(int, str)
    install_finished = Signal(bool, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop_requested = False

    def request_stop(self):
        self._stop_requested = True

    def _check_stop(self):
        if self._stop_requested:
            raise InterruptedError("安装已取消")

    def _run_cancellable(self, args, timeout):
        """运行子进程并每 0.2 秒检查取消；取消或超时时终止子进程。"""
        self._check_stop()
        process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    _, stderr = process.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    self._check_stop()
                    if time.monotonic() > deadline:
                        raise
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if process.returncode != 0:
            raise subprocess.CalledProcessError(process.returncode, args, stderr=stderr)

    def _install_macos(self, archive, staging, target):
        self._run_cancellable(
            ["/usr/bin/ditto", "-x", "-k", str(archive), str(staging)], timeout=120,
        )
        source = staging / "Ollama.app"
        relative_cli = Path("Contents/Resources/ollama")
        cli = source / relative_cli
        if (source.is_symlink() or not (source / "Contents/Info.plist").is_file()
                or not _xhangge_is_executable(cli)
                or not cli.resolve().is_relative_to(source.resolve())):
            raise RuntimeError("安装包中未找到有效的 Ollama.app")
        self._check_stop()
        target.parent.mkdir(parents=True, exist_ok=True)
        # 排他创建，既有 app、文件或链接一律不覆盖。
        target.mkdir()
        try:
            self._run_cancellable(["/usr/bin/ditto", str(source), str(target)], timeout=120)
            self._check_stop()
            if not _xhangge_is_executable(target / relative_cli):
                raise RuntimeError("Ollama 可执行文件缺失")
        except Exception:
            # 仅清理本次创建的未完成安装。
            shutil.rmtree(target, ignore_errors=True)
            raise
        subprocess.run(["/usr/bin/open", str(target)], check=True, timeout=30)
        probe = subprocess.run(
            [str(target / relative_cli), "-v"], check=True,
            capture_output=True, text=True, timeout=10,
        )
        version = (probe.stdout or probe.stderr).strip()
        return (
            f"已安装到 {target}\n{version}\n"
            "首次启动请完成系统授权，模型需另行下载。"
        )

    def run(self):
        try:
            self._check_stop()
            key = sys.platform
            url = xhangge_config.XHANGGE_OLLAMA_INSTALL_URLS.get(key)
            if url is None:
                raise RuntimeError(f"当前系统（{key}）还没有安装脚本")
            target = Path.home() / "Applications" / "Ollama.app"
            if key == "darwin" and os.path.lexists(target):
                raise FileExistsError(f"{target} 已存在，未覆盖，请检查既有安装")
            with tempfile.TemporaryDirectory(prefix="xh-ollama-") as tmp:
                archive = Path(tmp) / ("installer.exe" if key == "win32" else "installer.zip")
                self.install_progress.emit(-1, "正在下载 Ollama 安装程序喵…")
                with requests.get(url, stream=True, timeout=(10, 15)) as response:
                    response.raise_for_status()
                    total = int(response.headers.get("content-length", 0))
                    done = 0
                    with archive.open("wb") as output:
                        for chunk in response.iter_content(64 * 1024):
                            self._check_stop()
                            output.write(chunk)
                            done += len(chunk)
                            if total:
                                percent = min(100, int(done / total * 100))
                                self.install_progress.emit(percent, "正在下载安装程序喵")
                self._check_stop()
                self.install_progress.emit(-1, "正在安装并启动 Ollama 喵…")
                if key == "darwin":
                    message = self._install_macos(archive, Path(tmp) / "unpacked", target)
                else:
                    subprocess.run([str(archive)], check=True, timeout=600)
                    ok, version = xhangge_detect_ollama()
                    if not ok:
                        raise RuntimeError("安装结束但未检测到 Ollama，请检查安装结果")
                    message = f"Ollama 安装完成（{version}）"
                self._check_stop()
            self.install_finished.emit(True, message)
        except InterruptedError:
            self.install_finished.emit(False, "安装已取消；若应用已复制完成，将保留已安装的应用。")
        except Exception as e:
            self.install_finished.emit(False, f"安装 Ollama 未完成（{type(e).__name__}）{str(e)[:180]}")


class XhanggeModelDownloadWorker(QThread):
    """后台把 gguf 模型下载到项目的 local_model 文件夹。"""

    download_progress = Signal(int, str)
    download_finished = Signal(bool, str)

    def __init__(self, model_name, parent=None):
        super().__init__(parent)
        self.xhangge_model_name = model_name
        self._stop_requested = False

    def request_stop(self):
        self._stop_requested = True

    def run(self):
        url = xhangge_config.XHANGGE_MODEL_GGUF_URLS.get(self.xhangge_model_name)
        if url is None:
            self.download_finished.emit(
                False, f"模型「{self.xhangge_model_name}」还没有配置 gguf 下载地址喵"
            )
            return

        local_dir = xhangge_config.XHANGGE_LOCAL_MODEL_DIR
        try:
            local_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.download_finished.emit(False, f"无法创建模型目录：{error}")
            return
        file_name = url.rstrip("/").split("/")[-1]
        dest = local_dir / file_name
        if dest.exists():
            self.download_finished.emit(True, f"模型「{self.xhangge_model_name}」已经下载好了喵 🎉")
            return

        try:
            self.download_progress.emit(-1, f"开始下载 {file_name} 喵…")
            with requests.get(url, stream=True, timeout=(10, 600)) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length", 0))
                done = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1024 * 1024):
                        if self._stop_requested:
                            f.close()
                            dest.unlink(missing_ok=True)
                            self.download_finished.emit(False, "下载被取消了喵～")
                            return
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            self.download_progress.emit(
                                int(done / total * 100),
                                f"下载中喵 {done // 1024 // 1024}/{total // 1024 // 1024}MB",
                            )
            self.download_progress.emit(100, "下载完成喵")
            self.download_finished.emit(
                True, f"模型「{self.xhangge_model_name}」已下载到 local_model 文件夹喵 🎉"
            )
        except Exception as e:
            dest.unlink(missing_ok=True)
            self.download_finished.emit(False, f"下载失败喵 😿（{type(e).__name__}）{str(e)[:120]}")


class XhanggeLocalStatusWorker(QThread):
    """后台探测 Ollama 和已装模型状态。

    为什么开线程：/api/tags 的响应实测要 2 秒左右，同步调用会把
    设置窗口卡住；放到后台线程，窗口秒开，状态回来后再刷小药丸。

    只在启动时、切换模型时各探测一次；其余情况直接读缓存。
    """

    status_ready = Signal(bool, str, list)  # (Ollama装了没, 版本号, 已装模型名列表)

    def __init__(self, model_id, parent=None):
        super().__init__(parent)
        self.xhangge_model_id = model_id

    def run(self):
        ollama_ok, version, models = xhangge_detect_status(self.xhangge_model_id)
        self.status_ready.emit(ollama_ok, version, models)


class XhanggeOnlineTestWorker(QThread):
    """后台测试在线 API 配置能不能用（"🔌 测试连接喵"按钮）。

    为什么也要开线程：测试要发一次真实请求，网络慢的时候
    可能卡好几秒，放在界面线程里会让窗口假死。
    """

    # 测试结束（参数：成功了吗，消息）
    test_finished = Signal(bool, str)

    def __init__(self, base_url, api_key, model_name, parent=None):
        super().__init__(parent)
        self._base_url = base_url
        self._api_key = api_key
        self._model_name = model_name

    def run(self):
        from services.xhangge_llm_router import xhangge_test_online_config

        ok, msg = xhangge_test_online_config(
            self._base_url, self._api_key, self._model_name
        )
        self.test_finished.emit(ok, msg)
