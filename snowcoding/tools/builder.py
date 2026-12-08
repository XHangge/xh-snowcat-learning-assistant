# Author: xhangge
"""snowcoding 工具工厂：给一次教学 agent 运行造一套工具。

工具分几类：
- 技术栈脚手架：xhangge_list_skills / xhangge_load_skill（按需加载知识）
- 文件系统：xhangge_read_file / xhangge_write_file / xhangge_delete_file（锁定项目目录）
- 命令执行：xhangge_run_command（编译/跑测试，需用户确认）
- 课程进度：xhangge_save_outline / xhangge_set_current_chapter（回写进度给 app）
- 联网搜索：xhangge_search_web

安全：复用 services/xhangge_agent_service.py 里已验证的路径围栏、命令环境、
危险命令黑名单与各种上限，保证和现有 Agent 行为一致、不重复造轮子。
"""

import subprocess
from pathlib import Path

from config import xhangge_settings as xhangge_config
from services.xhangge_agent_service import (
    _XHANGGE_BANNED_COMMANDS,
    _XHANGGE_CMD_OUTPUT_LIMIT,
    _XHANGGE_READ_LIMIT,
    _xhangge_command_env,
    _xhangge_do_search,
    _xhangge_guard_path,
    _xhangge_guard_read_path,
)
from snowcoding.skills import registry as skills_registry

# 本模式下需要人工确认的高危工具（写文件在沙箱内自动放行，不在此列）
XHANGGE_SNOWCODING_HITL_TOOLS = ("xhangge_delete_file", "xhangge_run_command")


def xhangge_build_coding_tools(
    settings, project_dir, report_step, save_outline_cb, set_chapter_cb, extra_read_dirs=None
):
    """造一套 snowcoding 教学工具。

    参数：
        settings       —— 用户设置（搜索引擎/Key/沙箱超时）
        project_dir    —— 本课程的项目目录（字符串；空=未选）
        report_step    —— 汇报进度回调 (icon, text)
        save_outline_cb(title, chapters) —— 落库大纲并通知界面
        set_chapter_cb(index)            —— 推进章节并通知界面
        extra_read_dirs —— 额外允许「只读」的目录（本会话挂着的 skill 文件夹），可不传
    返回：工具列表
    """
    from langchain_core.tools import tool

    raw = (project_dir or "").strip()
    work_dir = Path(raw) if raw else None

    def step(icon, text):
        try:
            report_step(icon, text)
        except Exception:
            pass

    # ---------------- 技术栈脚手架 ----------------
    @tool
    def xhangge_list_skills() -> str:
        """列出所有可按需加载的技术栈脚手架（名字+简介）。想教某个技术栈前先看这里有没有。"""
        step("skill", "查看技术栈脚手架清单")
        return skills_registry.xhangge_skills_catalog_text()

    @tool
    def xhangge_load_skill(name: str) -> str:
        """加载某个技术栈脚手架的完整内容（项目骨架、可运行约定、注释与练习规范）。参数 name 用清单里的名字。"""
        step("skill", f"加载脚手架：{name}")
        body = skills_registry.xhangge_load_skill(name)
        if body is None:
            names = "、".join(n for n, _ in skills_registry.xhangge_list_skills())
            return f"没有名为「{name}」的脚手架喵。可用的有：{names}"
        return body

    # ---------------- 文件系统（锁定项目目录） ----------------
    @tool
    def xhangge_read_file(path: str) -> str:
        """读项目目录里某个文件的内容（挂着 skill 时也能读 skill 目录里的文件，只读）。批改学生代码前必须先读。"""
        resolved, err = _xhangge_guard_read_path(work_dir, extra_read_dirs, path)
        if resolved is None:
            return err
        step("read_file", f"读取文件：{resolved.name}")
        try:
            data = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return f"读文件失败喵：{e}"
        if len(data) > _XHANGGE_READ_LIMIT:
            data = data[:_XHANGGE_READ_LIMIT] + "\n…（文件太长被截断）"
        return data

    @tool
    def xhangge_write_file(path: str, content: str) -> str:
        """在项目目录里写/改一个文件（本模式沙箱内自动放行，不弹窗）。用来生成讲义、练习骨架、MVP。"""
        resolved, err = _xhangge_guard_path(work_dir, path)
        if resolved is None:
            return err
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content, encoding="utf-8")
        except OSError as e:
            return f"写文件失败喵：{e}"
        step("write_file", f"写入文件：{resolved.name}")
        return f"已写入「{resolved.name}」喵（{len(content)} 字）。"

    @tool
    def xhangge_delete_file(path: str) -> str:
        """删项目目录里的一个文件（会弹窗请用户确认）。"""
        resolved, err = _xhangge_guard_path(work_dir, path, must_be_file=True)
        if resolved is None:
            return err
        try:
            resolved.unlink()
        except OSError as e:
            return f"删除失败喵：{e}"
        step("delete", f"删除了文件：{resolved.name}")
        return f"已删除「{resolved.name}」喵。"

    # ---------------- 命令执行（编译/跑测试，需确认） ----------------
    @tool
    def xhangge_run_command(command: str) -> str:
        """在项目目录里执行一条命令（比如编译、跑测试：javac/java、python x.py、go test）。会弹窗请用户确认，超时会被掐断。"""
        low = command.lower()
        for banned in _XHANGGE_BANNED_COMMANDS:
            if banned in low:
                return f"命令「{command}」被安全黑名单拦下了喵，这种会伤系统的命令不能跑。"
        if work_dir is None:
            return "还没选项目目录喵，没法跑命令。"
        step("command", f"执行命令：{command}")
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(work_dir),
                env=_xhangge_command_env(),
                capture_output=True,
                text=True,
                timeout=int(settings.get(
                    "sandbox_timeout", xhangge_config.XHANGGE_SANDBOX_TIMEOUT
                )),
            )
        except subprocess.TimeoutExpired:
            return "命令超时被掐断了喵（保护机制）。如果本就该跑很久，提醒用户去设置里调大超时。"
        except OSError as e:
            return f"命令启动失败喵：{e}"
        out = (proc.stdout or "") + (proc.stderr or "")
        if len(out) > _XHANGGE_CMD_OUTPUT_LIMIT:
            out = out[:_XHANGGE_CMD_OUTPUT_LIMIT] + "\n…（输出太长被截断）"
        return f"退出码 {proc.returncode}\n{out or '（没有输出）'}"

    # ---------------- 课程进度（回写给 app） ----------------
    @tool
    def xhangge_save_outline(title: str, chapters: list) -> str:
        """生成好大纲后调用它登记课程标题和章节列表（这样进度能被记住、界面能显示）。chapters 是章节标题字符串列表，从易到难排好。"""
        clean = [str(c).strip() for c in (chapters or []) if str(c).strip()]
        if not clean:
            return "章节列表是空的喵，没登记。请给出至少一章。"
        try:
            save_outline_cb(title or "", clean)
        except Exception as e:
            return f"登记大纲失败喵：{e}"
        step("note", f"登记大纲：{len(clean)} 章")
        return f"大纲已登记喵（共 {len(clean)} 章），现在可以开始第 1 章了。"

    @tool
    def xhangge_set_current_chapter(index: int) -> str:
        """进入某一章时调用它推进进度（index 从 1 开始）。"""
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return "章节号要是数字喵。"
        try:
            ok = set_chapter_cb(idx)
        except Exception as e:
            return f"推进章节失败喵：{e}"
        if not ok:
            return "章节号超出大纲范围喵，先确认大纲有几章。"
        step("note", f"进入第 {idx} 章")
        return f"已进入第 {idx} 章喵。"

    # ---------------- 联网搜索 ----------------
    @tool
    def xhangge_search_web(query: str) -> str:
        """联网搜索资料（查最新/不确定的技术细节用）。返回若干条标题、链接和摘要。"""
        step("search", f"联网搜索：{query}")
        try:
            results = _xhangge_do_search(query, settings)
        except Exception as e:
            return f"联网搜索失败喵（可能连不上外网）：{type(e).__name__}。可改用已有知识教学。"
        if not results:
            return "没搜到结果喵，可换关键词或按已有知识教学。"
        lines = []
        for r in results[:5]:
            lines.append(
                f"- {r.get('title', '')}\n  {r.get('href', '')}\n  {r.get('body', '')[:200]}"
            )
        return "\n".join(lines)

    return [
        xhangge_list_skills,
        xhangge_load_skill,
        xhangge_read_file,
        xhangge_write_file,
        xhangge_delete_file,
        xhangge_run_command,
        xhangge_save_outline,
        xhangge_set_current_chapter,
        xhangge_search_web,
    ]
