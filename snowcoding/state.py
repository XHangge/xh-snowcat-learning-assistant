# Author: xhangge
"""snowcoding 教学状态机。

一个 snowcoding 会话 = 一门"课程"。课程有阶段（phase）和章节进度，
每轮把状态注入系统提示词，由模型驱动阶段流转，并通过工具回写进度，
这样 app 能持久化、重启不丢、UI 能画进度条。
"""

from dataclasses import dataclass, field

# ============================================================
# 教学阶段（phase）
# ============================================================
# ASK      刚激活：问"你想学什么知识喵？"
# SCOPING  澄清范围 / 给技术栈概览帮用户缩小目标
# OUTLINE  已生成大纲，正式进入逐章教学
# 不细分 TEACH/QA/QUIZ/REVIEW 到数据库：这些是一章内部的来回，
# 由模型自己在对话里把握；数据库只记"宏观阶段 + 到第几章"。
PHASE_ASK = "ask"
PHASE_SCOPING = "scoping"
PHASE_OUTLINE = "outline"

PHASES = (PHASE_ASK, PHASE_SCOPING, PHASE_OUTLINE)


@dataclass
class XhanggeCourseState:
    """一门 snowcoding 课程的完整状态（对应数据库一行）。"""

    session_id: int
    project_dir: str = ""
    topic: str = ""
    phase: str = PHASE_ASK
    # 大纲：[{"title": "第1章 ...", "done": False}, ...]
    chapters: list = field(default_factory=list)
    current_chapter: int = 0  # 1-based；0 表示还没开始任何一章

    @property
    def total_chapters(self):
        return len(self.chapters)

    def progress_label(self):
        """给 UI 用的进度文字。"""
        if not self.chapters:
            return "还没有大纲喵"
        idx = max(1, min(self.current_chapter or 1, self.total_chapters))
        title = self.chapters[idx - 1].get("title", f"第{idx}章")
        return f"第 {idx}/{self.total_chapters} 章 · {title}"
