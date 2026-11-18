# Author: xhangge
"""workflows：7 个静态 workflow（固定拆分，不调用规划器）。

每个 workflow 是一份"预定义计划"：步骤模板（XhanggePlanStep + agent + 提示模板），
交给 planning.XhanggePlanExecutor 执行，复用它的依赖/并发/步骤事件/失败梯度
（静态 workflow 不做 split，因为 split 要调用规划器）。max 档对 critical 步骤启用评估。

- writing          写作：要点 → 大纲 → 分节撰写 → 润色（max：评审 → 修订）
- quiz             问答题：知识点 → 浅/中/深出题（并发）→ 自校验 → Markdown
- coding_learning  编程学习（与 snowcoding 一致，分轮推进，进度持久化）
- daily_study      日常学习：识别科目后走英语/数学/语文/通用子流程
- paper_reading    论文研读：问题-方法-结果-局限 → 概念解释 → 研读问答
- exam_review      考试复习：错题 → 归因 → 针对练习 → 复习计划 + 提醒
- research_report  调研报告：联网/知识库检索 → 交叉核对 → 带引用报告
"""

import asyncio
import copy
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from agent_runtime.context import XhanggePlanStep
from agent_runtime.llm import xhangge_call_llm_json
from agent_runtime.planning import (
    XHANGGE_DOMAIN_AGENTS,
    XHANGGE_ROLE_AGENTS,
    XhanggePlanExecutor,
    xhangge_call_agent,
    xhangge_clip,
    xhangge_effective_tier,
    xhangge_import,
    xhangge_report,
    xhangge_state_call,
    xhangge_validate_dag,
)

XHANGGE_REVIEW_DAYS = (1, 2, 4, 7, 15)
XHANGGE_NOTES_FILENAME = "易错点与笔记.md"
XHANGGE_WAIT_TEXT = "等你写完告诉我喵"
_XHANGGE_WF_TABLE = "xh_wf_progress"


# ============================================================
# 模板工具
# ============================================================
def _xs(sid, agent, title, prompt, *, deps=(), expected="", critical=False, tools=(),
        only_tier=None):
    """定义一个步骤模板：XhanggePlanStep + 提示模板（+ 仅某档位启用）。"""
    return {
        "step": XhanggePlanStep(step_id=sid, description=title, agent=agent,
                                depends_on=list(deps), expected_output=expected,
                                critical=critical, tools=list(tools)),
        "prompt": prompt,
        "only_tier": only_tier,
    }


class _XhSafeDict(dict):
    def __missing__(self, key):
        return ""


def xhangge_format_prompt(template, variables):
    """安全地填充提示模板（缺失变量填空串）。"""
    try:
        return str(template).format_map(_XhSafeDict(variables or {}))
    except (ValueError, IndexError, KeyError):
        return str(template)


def _xhangge_history(ctx, limit=10):
    lines = []
    for msg in (getattr(ctx, "history", None) or [])[-limit:]:
        try:
            lines.append(f"{msg.get('role')}: {xhangge_clip(msg.get('content'), 600)}")
        except Exception:
            continue
    return "\n".join(lines) or "（没有更早的对话）"


def _xhangge_base_vars(ctx):
    return {"goal": ctx.goal, "history": _xhangge_history(ctx),
            "project_dir": getattr(ctx, "work_dir", None) or "（未选择项目目录）"}


# ============================================================
# workflow 进度持久化（xh_wf_progress 表，与主库同库；不可用时只存 ctx.extra）
# ============================================================
def _xhangge_wf_db_path(ctx):
    path = getattr(getattr(ctx, "db", None), "db_path", None)
    if isinstance(path, (str, os.PathLike)) and str(path):
        return str(path)
    return None


def _xhangge_wf_connect(ctx):
    path = _xhangge_wf_db_path(ctx)
    if path is None:
        return None
    conn = sqlite3.connect(path, timeout=10)
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_XHANGGE_WF_TABLE} ("
        " session_id INTEGER NOT NULL, workflow TEXT NOT NULL,"
        " stage TEXT NOT NULL DEFAULT '', data_json TEXT NOT NULL DEFAULT '{{}}',"
        " updated_at REAL NOT NULL, PRIMARY KEY (session_id, workflow))")
    return conn


def xhangge_load_workflow_progress(ctx, name):
    """读 workflow 进度 {"stage", ...}；ctx.extra 里有就优先用。"""
    cache = ctx.extra.setdefault("xh_wf_progress", {}) if isinstance(ctx.extra, dict) else {}
    if name in cache:
        return dict(cache[name])
    data = {}
    try:
        conn = _xhangge_wf_connect(ctx)
        if conn is not None:
            try:
                row = conn.execute(
                    f"SELECT stage, data_json FROM {_XHANGGE_WF_TABLE}"
                    " WHERE session_id = ? AND workflow = ?", (ctx.session_id, name)).fetchone()
            finally:
                conn.close()
            if row:
                data = json.loads(row[1] or "{}")
                if not isinstance(data, dict):
                    data = {}
                data["stage"] = row[0]
    except Exception:
        data = {}
    cache[name] = dict(data)
    return data


def xhangge_save_workflow_progress(ctx, name, data):
    """写 workflow 进度（ctx.extra + xh_wf_progress 表；失败静默）。"""
    data = dict(data or {})
    if isinstance(ctx.extra, dict):
        ctx.extra.setdefault("xh_wf_progress", {})[name] = dict(data)
    try:
        conn = _xhangge_wf_connect(ctx)
        if conn is None:
            return
        try:
            conn.execute(
                f"INSERT INTO {_XHANGGE_WF_TABLE} (session_id, workflow, stage, data_json, updated_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_id, workflow) DO UPDATE SET"
                " stage = excluded.stage, data_json = excluded.data_json,"
                " updated_at = excluded.updated_at",
                (ctx.session_id, name, str(data.get("stage", "")),
                 json.dumps(data, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def xhangge_schedule_review_reminders(ctx, title):
    """调 reminders.xhangge_schedule_reviews 安排第 1/2/4/7/15 天复习；返回是否成功。"""
    mod = xhangge_import("agent_runtime.reminders")
    fn = getattr(mod, "xhangge_schedule_reviews", None) if mod else None
    if fn is None:
        return False
    try:
        fn(ctx.session_id, title, time.time(), days=XHANGGE_REVIEW_DAYS)
        return True
    except Exception as exc:
        ctx.event("error", where="reminders", message=f"{type(exc).__name__}: {exc}")
        return False


# ============================================================
# 步骤模板
# ============================================================
_XHANGGE_WRITING_STEPS = [
    _xs("w1", "writing", "需求澄清与要点提取",
        "分析写作需求：「{goal}」。明确文体、目标读者、篇幅、语气风格和必须覆盖的要点；"
        "信息不足的地方做合理假设并写明假设。输出一份要点清单。",
        expected="文体/读者/篇幅/语气 + 要点清单"),
    _xs("w2", "writing", "列大纲",
        "根据要点清单列出文章大纲：分几节、每节标题和要写的核心内容，逻辑递进、详略得当。",
        deps=("w1",), expected="分节大纲", critical=True),
    _xs("w3", "writing", "分节撰写",
        "严格按大纲逐节撰写全文，每节内容充实、过渡自然，满足要点清单里的所有要求。",
        deps=("w2",), expected="完整初稿", critical=True),
    _xs("w4", "writing", "润色",
        "润色全文：修正语病和错别字、统一语气、优化段落衔接和用词，保持原有结构与信息不丢失。"
        "直接输出润色后的完整文章。",
        deps=("w3",), expected="润色后的完整文章"),
    _xs("w5", "reviewer", "评审",
        "以评审员身份审阅润色稿：从切题、结构、论证/叙述、语言四方面逐条指出问题，"
        "并给出具体修改建议（不要重写全文）。",
        deps=("w4",), expected="逐条评审意见", only_tier="max"),
    _xs("w6", "writing", "按评审意见修订",
        "根据评审意见修订润色稿，逐条落实，输出最终定稿的完整文章。",
        deps=("w4", "w5"), expected="最终定稿", only_tier="max", critical=True),
]

_XHANGGE_QUIZ_STEPS = [
    _xs("k1", "tutor", "抽取知识点",
        "从下面的学习内容/对话里抽取需要考查的知识点（按主题分组，每个知识点一句话说明）。\n"
        "用户请求：{goal}\n最近对话：\n{history}",
        expected="分组的知识点清单", critical=True),
    _xs("q1", "tutor", "出浅层题",
        "针对知识点出 5-8 道基础题（概念记忆/判断），每题附标准答案。", deps=("k1",),
        expected="基础题 + 答案"),
    _xs("q2", "tutor", "出中等题",
        "针对知识点出 5-8 道中等题（理解应用/简答），每题附标准答案与简短解析。", deps=("k1",),
        expected="中等题 + 答案解析"),
    _xs("q3", "tutor", "出深入题",
        "针对知识点出 3-5 道深入题（综合分析/易混辨析），每题附标准答案与详细解析。", deps=("k1",),
        expected="深入题 + 答案解析"),
    _xs("v1", "tutor", "自校验答案",
        "逐题检查前面三组题目的答案是否正确、题意是否清晰、有无重复；把有问题的题目改正，"
        "输出校验后的全部题目与答案（标出改动过的题）。", deps=("q1", "q2", "q3"),
        expected="校验后的全部题目与答案", critical=True),
    _xs("m1", "tutor", "整理为 Markdown",
        "把校验后的题目整理成可直接导出的 Markdown 问答集：一级标题为主题，"
        "二级标题分「浅浅学喵 / 中中学喵 / 重重学喵」三档，每题用「**Q：**」「**A：**」格式。",
        deps=("v1",), expected="Markdown 问答集"),
]

_XHANGGE_PAPER_STEPS = [
    _xs("p1", "academic", "问题-方法-结果-局限 笔记",
        "研读用户给的论文/材料：「{goal}」\n最近对话：\n{history}\n"
        "按「研究问题 / 方法 / 结果 / 局限」四部分整理研读笔记，每部分要点化、忠于原文，不确定处标注。",
        expected="四部分研读笔记", critical=True),
    _xs("p2", "academic", "关键概念解释",
        "挑出论文里的关键概念/术语/公式，逐个用通俗说法 + 专业定义解释，并说明它在本文中的作用。",
        deps=("p1",), expected="关键概念解释"),
    _xs("p3", "tutor", "研读问答",
        "基于笔记和概念解释，出 6-10 道研读问答（理解题 + 批判性思考题），每题附参考答案。",
        deps=("p1", "p2"), expected="研读问答"),
]

_XHANGGE_EXAM_STEPS = [
    _xs("x1", "tutor", "收集错题",
        "从用户的描述与对话中整理错题清单：「{goal}」\n最近对话：\n{history}\n"
        "每道错题记录：题目、用户的答案、正确答案、涉及知识点。信息缺失的地方标注「待补充」。",
        expected="结构化错题清单"),
    _xs("x2", "tutor", "分析原因与归类",
        "逐题分析出错原因（概念不清/审题失误/计算粗心/方法不会等），并按知识点和原因归类，"
        "指出最薄弱的环节。", deps=("x1",), expected="错因分析与归类", critical=True),
    _xs("x3", "tutor", "针对性练习",
        "针对最薄弱的知识点和错因，出 5-10 道针对性练习题，每题附答案与解析。",
        deps=("x2",), expected="针对性练习"),
    _xs("x4", "tutor", "复习计划",
        "制定复习计划：按艾宾浩斯节奏（第 1/2/4/7/15 天）安排每次复习的内容与时长，优先薄弱点。",
        deps=("x2",), expected="复习计划表"),
    _xs("x5", "general", "安排复习提醒", "安排第 1/2/4/7/15 天的复习提醒。", deps=("x4",),
        expected="提醒已安排"),
]

_XHANGGE_RESEARCH_STEPS = [
    _xs("r1", "research", "联网搜索",
        "围绕调研主题「{goal}」联网搜索资料，整理关键事实与数据，每条都标注来源标题和链接。",
        expected="带来源的资料摘录", tools=("xhangge_search_web",)),
    _xs("r2", "research", "知识库检索",
        "在用户的知识库里检索与「{goal}」相关的内容，摘录要点并标注出处（文件名/片段）。",
        expected="带出处的知识库摘录", tools=("xhangge_search_kb",)),
    _xs("r3", "research", "交叉核对",
        "交叉核对联网资料与知识库内容：一致的结论、相互矛盾之处（说明哪个来源更可信及理由）、"
        "仍缺失的信息。", deps=("r1", "r2"), expected="核对结论清单", critical=True),
    _xs("r4", "writing", "撰写带引用的报告",
        "基于核对后的结论撰写调研报告：摘要、正文分节、结论与建议；正文中的事实用 [1][2] 标注引用，"
        "文末列出参考来源（标题 + 链接/出处）。", deps=("r3",),
        expected="带引用的调研报告", critical=True),
]

# ---------------- 日常学习：子流程 ----------------
_XHANGGE_DAILY_SUBFLOWS = {
    "english": [
        _xs("e1", "tutor", "英语讲解（{focus}）",
            "用户的英语学习请求：「{goal}」\n本次重点：{focus}。\n{focus_prompt}",
            expected="针对性的讲解/批改", critical=True),
        _xs("e2", "tutor", "英语练习",
            "根据上面的讲解，出 5 道针对「{focus}」的练习题（附答案）。", deps=("e1",),
            expected="练习题 + 答案"),
        _xs("e3", "tutor", "练习自校验",
            "逐题检查练习题的答案与解析是否正确、有无歧义，改正问题后输出最终版练习（含答案解析）。",
            deps=("e2",), expected="校验后的练习"),
    ],
    "math": [
        _xs("m1", "tutor", "数学分步讲解",
            "数学问题：「{goal}」。请分步讲解：先说思路，再一步一步推导/计算，每一步写清依据（公式/定理）。",
            expected="分步解答", critical=True),
        _xs("m2", "tutor", "逐步校验",
            "逐步检查上面的解答：每一步的计算、变形和依据是否正确，最终答案是否满足题意（可代入验算）。"
            "列出每一步的检查结论，发现错误给出改正。", deps=("m1",), expected="逐步校验结论",
            critical=True),
        _xs("m3", "tutor", "整理最终解答",
            "结合校验结论，输出改正后的完整解答（分步、带依据），最后给 1-2 道同类练习题（附答案）。",
            deps=("m1", "m2"), expected="最终解答 + 同类练习"),
    ],
    "chinese": [
        _xs("y1", "tutor", "语文讲解（{focus}）",
            "用户的语文学习请求：「{goal}」\n本次重点：{focus}。\n{focus_prompt}",
            expected="针对性的讲解", critical=True),
        _xs("y2", "tutor", "语文练习",
            "根据上面的讲解，出 3-5 道针对「{focus}」的练习（附参考答案）。", deps=("y1",),
            expected="练习 + 参考答案"),
        _xs("y3", "tutor", "练习自校验",
            "检查练习与参考答案是否准确、表述是否规范，改正后输出最终版练习（含答案）。",
            deps=("y2",), expected="校验后的练习"),
    ],
    "general": [
        _xs("g1", "tutor", "{subject}讲解",
            "用户的{subject}学习请求：「{goal}」。用「通俗理解 → 准确定义/原理 → 典型例题」的结构讲清楚。",
            expected="结构化讲解", critical=True),
        _xs("g2", "tutor", "{subject}练习",
            "根据讲解出 3-5 道练习题（附答案与解析）。", deps=("g1",), expected="练习 + 答案"),
        _xs("g3", "tutor", "练习自校验",
            "检查练习的答案与解析是否正确，改正后输出最终版练习（含答案解析）。", deps=("g2",),
            expected="校验后的练习"),
    ],
}
_XHANGGE_DAILY_FINAL = {"english": ["e1", "e3"], "math": ["m3"], "chinese": ["y1", "y3"],
                        "general": ["g1", "g3"]}

# 科目识别规则（先规则，规则不中再问模型）
_XHANGGE_SUBJECT_RULES = (
    ("english", "英语", r"英语|英文|单词|词汇|语法|时态|从句|雅思|托福|四级|六级|english|grammar|vocabulary"),
    ("math", "数学", r"数学|方程|函数|几何|微积分|导数|积分|概率|数列|不等式|三角|矩阵|计算题|证明题"),
    ("chinese", "语文", r"语文|古诗|文言文|诗词|阅读理解|作文|修辞|成语|现代文"),
    ("general", "物理", r"物理|力学|电路|电磁|牛顿|加速度"),
    ("general", "化学", r"化学|方程式配平|元素|化合|摩尔|有机"),
    ("general", "历史", r"历史|朝代|战争|革命|年代"),
    ("general", "生物", r"生物|细胞|遗传|基因|光合"),
    ("general", "地理", r"地理|气候|地形|经纬"),
    ("general", "政治", r"政治|哲学|经济学常识"),
)

_XHANGGE_ENGLISH_FOCUS = (
    (r"作文|写作|批改|essay|writing", "作文批改",
     "逐句批改用户的英语作文：标出语法/拼写/用词错误并说明原因，给出改写建议，"
     "最后给出整体评价（内容、结构、语言）和一篇润色后的范文。"),
    (r"阅读|短文|文章|passage|reading", "阅读理解",
     "带用户精读文章：段落大意、长难句拆解、关键词汇，再讲解题目的解题思路与答案依据。"),
    (r"语法|时态|从句|grammar|句型", "语法",
     "讲清这个语法点：规则、常见结构、例句（中英对照）、易错点对比。"),
    (r"单词|词汇|vocabulary|词组|短语", "词汇",
     "讲解相关词汇：音标、词性、中文释义、常见搭配与例句，并给出记忆方法（词根词缀/联想）。"),
)

_XHANGGE_CHINESE_FOCUS = (
    (r"古诗|文言|诗词|古文", "古诗文",
     "讲解古诗文：逐句翻译、重点字词（通假字/古今异义/词类活用）、作者背景与思想感情、鉴赏要点。"),
    (r"作文|写作", "作文",
     "作文指导：审题立意、结构安排、素材与论据、语言亮点；若用户给了作文，逐段点评并给出修改建议。"),
    (r"阅读|理解|现代文", "阅读理解",
     "阅读理解指导：概括文章主旨、分析结构与写作手法，讲清常见题型的答题思路与答题模板。"),
)

# ---------------- 编程学习（与 snowcoding 一致） ----------------
_XHANGGE_PRACTICE_SPEC_FALLBACK = (
    "顶部注释写【题目】和【预期行为/知识点】；中间给代码骨架，把本章关键知识点挖空并用 TODO 注释标出；"
    "底部给可一键运行的自测用例；标准答案写在单独的注释块里；关键知识点写详细、通俗的中文注释。"
)

_XHANGGE_CODING_STEPS = [
    _xs("c1", "coding", "生成学习大纲",
        "用户想学：「{goal}」（课程主题：{topic}）。先用 xhangge_list_skills / xhangge_load_skill "
        "加载最相关的技术栈脚手架，再生成从易到难、循序渐进的分章大纲（5-10 章），"
        "调用 xhangge_save_outline 登记课程标题和章节列表。最后按「第1章 标题」每行一章列出大纲。",
        expected="分章大纲（已登记）",
        tools=("xhangge_list_skills", "xhangge_load_skill", "xhangge_save_outline",
               "xhangge_set_current_chapter")),
    _xs("c2", "coding", "当前章节三段式知识点",
        "现在教第 {chapter_no} 章「{chapter_title}」（课程：{topic}）。按三段式讲解：\n"
        "【通俗讲解】用生活中的比喻讲明白；\n【专业定义】给出准确的术语与定义；\n"
        "【代码示例】给一段可运行、带详细中文注释的示例代码。\n"
        "同时用 xhangge_write_file 把这份讲义写到 `{chapter_dir}/知识点.md`。",
        deps=("c1",), expected="三段式知识点讲义", critical=True,
        tools=("xhangge_load_skill", "xhangge_write_file")),
    _xs("c3", "coding", "生成挖空 MVP 练习",
        "在项目目录的 `{chapter_dir}/` 目录里，用 xhangge_write_file 生成第 {chapter_no} 章"
        "「{chapter_title}」的挖空式练习（知识点较大时做成可运行的最小 MVP）。规范：\n{practice_spec}\n"
        "最后告诉用户练习文件的路径、要补哪些 TODO、怎么运行自测。",
        deps=("c2",), expected="挖空练习文件已写入章节目录", critical=True,
        tools=("xhangge_load_skill", "xhangge_write_file", "xhangge_read_file")),
    _xs("c4", "coding", "检验你的代码",
        "用户说已经完成第 {chapter_no} 章「{chapter_title}」的练习，练习在 `{chapter_dir}/`，"
        "目录里现有文件：{chapter_files}。\n先用 xhangge_read_file 读他写的每个练习文件；"
        "能运行就用 xhangge_run_command 跑自测（会请用户确认；环境缺工具链就改为静态阅读点评）。"
        "指出写对的地方，挖出瑕疵并讲透原因。\n最后单独一行写结论：【结论】通过 或 【结论】未通过。",
        expected="批改意见 + 结论", tools=("xhangge_read_file", "xhangge_run_command")),
    _xs("c4q", "coding", "练习期间答疑",
        "用户正在做第 {chapter_no} 章「{chapter_title}」的练习（`{chapter_dir}/`），现在问：「{goal}」。"
        "耐心解答，引导他自己完成，不要直接给出练习的完整答案。",
        expected="答疑", tools=("xhangge_read_file",)),
    _xs("c5", "tutor", "本章问答题",
        "围绕第 {chapter_no} 章「{chapter_title}」出 5-8 道问答题（概念题 + 代码阅读题 + 易错辨析），"
        "每题附答案。", deps=("c4",), expected="本章问答题"),
    _xs("c6", "coding", "整理易错点与知识笔记",
        "根据批改结果和本章内容，整理一份 Markdown 笔记：\n## 知识笔记（本章要点）\n"
        "## 易错点（每条：错误写法 / 正确写法 / 原因）\n## 自查清单\n"
        "直接输出 Markdown 正文（雪花喵会把它写入 `{chapter_dir}/" + XHANGGE_NOTES_FILENAME + "`）。",
        deps=("c4", "c5"), expected="Markdown 笔记"),
    _xs("c7", "general", "安排复习提醒", "安排第 1/2/4/7/15 天的复习提醒。", deps=("c6",),
        expected="提醒已安排"),
]


# ============================================================
# workflow 注册表
# ============================================================
XHANGGE_WORKFLOWS = {
    "writing": {
        "title": "写作",
        "description": "写文章、作文、报告、文案、演讲稿、邮件等：要点提取、列大纲、分节撰写、润色定稿",
        "steps": _XHANGGE_WRITING_STEPS, "final": ["w6", "w4"], "final_mode": "first",
    },
    "quiz": {
        "title": "生成问答题",
        "description": "根据学习内容出题、生成问答集/练习题/自测题（浅中深三档）并导出 Markdown",
        "steps": _XHANGGE_QUIZ_STEPS, "final": ["m1"], "final_mode": "first",
    },
    "coding_learning": {
        "title": "编程学习辅助",
        "description": "snowcoding 编程学习：生成学习大纲、按章讲解知识点、挖空 MVP 练习、批改代码、"
                       "章节问答、易错点笔记与复习提醒",
        "steps": _XHANGGE_CODING_STEPS, "final": [], "final_mode": "custom",
    },
    "daily_study": {
        "title": "日常学习辅助",
        "description": "日常学科学习：英语（词汇/语法/阅读/作文批改）、数学分步讲解与校验、"
                       "语文（阅读理解/作文/古诗文）、物理化学历史等科目讲解与练习",
        "steps": _XHANGGE_DAILY_SUBFLOWS["general"], "subflows": _XHANGGE_DAILY_SUBFLOWS,
        "final": ["g1", "g3"], "final_mode": "join",
    },
    "paper_reading": {
        "title": "论文研读",
        "description": "读论文、整理论文笔记（问题-方法-结果-局限）、解释关键概念、研读问答",
        "steps": _XHANGGE_PAPER_STEPS, "final": ["p1", "p2", "p3"], "final_mode": "join",
    },
    "exam_review": {
        "title": "考试复习与错题本",
        "description": "考试复习、整理错题本、分析错因、针对性练习、制定复习计划并安排复习提醒",
        "steps": _XHANGGE_EXAM_STEPS, "final": ["x2", "x3", "x4", "x5"], "final_mode": "join",
    },
    "research_report": {
        "title": "资料调研报告",
        "description": "资料调研：联网搜索与知识库检索、交叉核对信息、撰写带引用的调研报告",
        "steps": _XHANGGE_RESEARCH_STEPS, "final": ["r4"], "final_mode": "first",
    },
}


# ============================================================
# 通用执行引擎
# ============================================================
def xhangge_build_workflow_steps(ctx, entries, variables, only_ids=None):
    """按档位/子集实例化步骤模板，返回 (steps, prompts{step_id: 模板})。"""
    tier = xhangge_effective_tier(ctx)
    steps, prompts = [], {}
    for entry in entries:
        step = copy.deepcopy(entry["step"])
        if only_ids is not None and step.step_id not in only_ids:
            continue
        if entry.get("only_tier") and entry["only_tier"] != tier:
            continue
        step.description = xhangge_format_prompt(step.description, variables)
        steps.append(step)
        prompts[step.step_id] = entry["prompt"]
    ids = {s.step_id for s in steps}
    for s in steps:
        s.depends_on = [d for d in s.depends_on if d in ids]
    xhangge_validate_dag(steps)
    return steps, prompts


def xhangge_make_workflow_executor(ctx, name, steps, prompts, variables, *,
                                   local_runners=None, step_extra=None):
    """静态 workflow 的执行器：不 replan、不 split，max 档对 critical 步骤评估。"""

    def builder(ex, step):
        vars_now = variables() if callable(variables) else variables
        template = prompts.get(step.step_id)
        instruction = xhangge_format_prompt(template, vars_now) if template else None
        return ex.build_task(step, instruction=instruction)

    return XhanggePlanExecutor(
        ctx, ctx.goal, steps,
        available=list(XHANGGE_DOMAIN_AGENTS) + list(XHANGGE_ROLE_AGENTS),
        reflection=(xhangge_effective_tier(ctx) == "max"),
        allow_replan=False, allow_split=False, task_builder=builder,
        local_runners=local_runners, step_extra=step_extra, label=f"workflow:{name}")


def xhangge_workflow_final_text(ex, final, mode):
    """按 final 配置取最终文本；取不到返回 None（调用方改用汇总）。"""
    by_id = ex.by_id()
    if mode == "first":
        for fid in final:
            s = by_id.get(fid)
            if s is not None and s.status == "done" and s.result.strip():
                return s.result + ex.skipped_note()
        return None
    parts = [f"## {by_id[f].description}\n\n{by_id[f].result}" for f in final
             if f in by_id and by_id[f].status == "done" and by_id[f].result.strip()]
    if not parts:
        return None
    return "\n\n".join(parts) + ex.skipped_note()


def _xhangge_plan_event(ctx, name, ex, **extra):
    ctx.event("plan", workflow=name, goal=ex.goal, version=ex.version,
              steps=[s.to_dict() for s in ex.steps], **extra)


async def _xhangge_run_entries(ctx, name, entries, variables, final, mode, *,
                               local_runners=None, step_extra=None):
    steps, prompts = xhangge_build_workflow_steps(ctx, entries, variables)
    ex = xhangge_make_workflow_executor(ctx, name, steps, prompts, variables,
                                        local_runners=local_runners, step_extra=step_extra)
    _xhangge_plan_event(ctx, name, ex)
    await ex.run()
    text = xhangge_workflow_final_text(ex, final, mode)
    return text if text is not None else await ex.summarize()


def _xhangge_reminder_runner(ctx, title_fn):
    """本地步骤：安排第 1/2/4/7/15 天的复习提醒（不走子 agent）。"""

    async def run(step, task, agent, tools, extra):
        title = title_fn()
        days = "/".join(str(d) for d in XHANGGE_REVIEW_DAYS)
        if xhangge_schedule_review_reminders(ctx, title):
            xhangge_report(ctx, "note", f"已安排复习提醒：{title}")
            return f"已安排「{title}」第 {days} 天的复习提醒喵。"
        return "复习提醒没能安排上喵（提醒模块暂不可用），记得按计划自己复习哦。"

    return run


# ============================================================
# 日常学习
# ============================================================
async def xhangge_detect_subject(ctx, text):
    """识别科目：返回 (子流程键, 科目名)。先规则，规则不中再问模型，都不行就当通用科目。"""
    for key, subject, pattern in _XHANGGE_SUBJECT_RULES:
        if re.search(pattern, text or "", re.I):
            return key, subject
    data = await xhangge_call_llm_json(
        ctx, "classifier",
        "【任务：识别科目】\n"
        f"学习请求：{text}\n"
        "判断它属于哪个科目（英语/数学/语文/物理/化学/生物/历史/地理/政治/其他）。"
        '输出：{"subject": "数学"}', default=None)
    subject = str(data.get("subject") or "").strip() if isinstance(data, dict) else ""
    mapping = {"英语": "english", "数学": "math", "语文": "chinese"}
    if subject in mapping:
        return mapping[subject], subject
    return "general", (subject if subject and subject != "其他" else "通用学科")


def _xhangge_pick_focus(rules, text, default_focus, default_prompt):
    for pattern, focus, prompt in rules:
        if re.search(pattern, text or "", re.I):
            return focus, prompt
    return default_focus, default_prompt


async def _xhangge_run_daily_study(ctx):
    key, subject = await xhangge_detect_subject(ctx, ctx.goal)
    variables = _xhangge_base_vars(ctx)
    variables["subject"] = subject
    if key == "english":
        variables["focus"], variables["focus_prompt"] = _xhangge_pick_focus(
            _XHANGGE_ENGLISH_FOCUS, ctx.goal, "综合（词汇 + 语法）",
            "结合用户的问题讲解相关词汇与语法点，给出中英对照例句。")
    elif key == "chinese":
        variables["focus"], variables["focus_prompt"] = _xhangge_pick_focus(
            _XHANGGE_CHINESE_FOCUS, ctx.goal, "阅读理解", _XHANGGE_CHINESE_FOCUS[2][2])
    xhangge_report(ctx, "plan", f"识别到科目：{subject}，走对应的学习子流程喵")
    ctx.event("plan", workflow="daily_study", subject=subject, subflow=key,
              focus=variables.get("focus", ""))
    return await _xhangge_run_entries(ctx, "daily_study", _XHANGGE_DAILY_SUBFLOWS[key], variables,
                                      _XHANGGE_DAILY_FINAL[key], "join")


# ============================================================
# 编程学习（snowcoding 一致的教学流程，分轮推进）
# ============================================================
_XHANGGE_USER_DONE_RE = re.compile(r"写完了?|做完了?|完成了|搞定了?|写好了|改好了|做好了|(?:我|已经|都)好了|提交|检查一下|批改|帮我看看")


def _xhangge_practice_spec():
    """复用 snowcoding 的【练习文件规范】段落。"""
    try:
        from snowcoding.prompts import SNOWCODING_TASK
        m = re.search(r"【练习文件规范[^\n]*\n(.+?)\n\s*【", SNOWCODING_TASK, re.S)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return _XHANGGE_PRACTICE_SPEC_FALLBACK


def _xhangge_load_course(ctx):
    db = getattr(ctx, "db", None)
    getter = getattr(db, "xhangge_get_course", None)
    if getter is not None:
        try:
            course = getter(ctx.session_id)
            if course is not None and hasattr(course, "chapters"):
                ctx.course = course
                return course
        except Exception:
            pass
    return ctx.course


def _xhangge_chapter_dir_name(index, title):
    clean = re.sub(r"^第\s*\d+\s*章[\s:：、.\-]*", "", str(title or "")).strip()
    clean = re.sub(r"[\\/:*?\"<>|\s]+", "-", clean).strip("-")[:40] or "章节"
    return f"第{int(index):02d}章-{clean}"


def _xhangge_coding_vars(ctx):
    course = _xhangge_load_course(ctx)
    chapters = list(getattr(course, "chapters", None) or [])
    index = int(getattr(course, "current_chapter", 0) or 0) or (1 if chapters else 0)
    index = min(max(index, 1), len(chapters)) if chapters else 1
    title = chapters[index - 1].get("title", f"第{index}章") if chapters else "入门"
    chapter_dir = _xhangge_chapter_dir_name(index, title)
    files = "（没有找到文件）"
    work_dir = getattr(ctx, "work_dir", None)
    if work_dir:
        folder = Path(work_dir) / chapter_dir
        try:
            names = sorted(p.name for p in folder.iterdir() if p.is_file())[:30]
            if names:
                files = "、".join(names)
        except OSError:
            pass
    variables = _xhangge_base_vars(ctx)
    variables.update({
        "topic": getattr(course, "topic", "") or ctx.goal[:40],
        "chapter_no": index, "chapter_title": re.sub(r"^第\s*\d+\s*章[\s:：、.\-]*", "", title) or title,
        "chapter_dir": chapter_dir, "chapter_files": files, "total": len(chapters),
        "practice_spec": _xhangge_practice_spec(),
    })
    return variables


def _xhangge_parse_outline(text):
    titles = []
    for m in re.finditer(r"第\s*(\d+)\s*章[\s:：、.\-]*([^\n|]+)", text or ""):
        title = m.group(2).strip(" *#`")
        if title and title not in titles:
            titles.append(title)
    if not titles:
        for m in re.finditer(r"^\s*(\d+)[.、)]\s*(.+)$", text or "", re.M):
            title = m.group(2).strip(" *#`")
            if title and title not in titles:
                titles.append(title)
    return titles[:20]


def _xhangge_sync_outline(ctx, text):
    """agent 没调用 xhangge_save_outline 时，从产出里解析大纲直接写 db。"""
    course = _xhangge_load_course(ctx)
    if course is not None and getattr(course, "chapters", None):
        return True
    db = getattr(ctx, "db", None)
    titles = _xhangge_parse_outline(text) or [ctx.goal[:30] or "入门"]
    try:
        if course is None and hasattr(db, "xhangge_ensure_course"):
            db.xhangge_ensure_course(ctx.session_id, getattr(ctx, "work_dir", None) or "")
        db.xhangge_save_course_outline(ctx.session_id, ctx.goal[:40], titles)
        _xhangge_load_course(ctx)
        ctx.event("plan", workflow="coding_learning", outline=titles, source="parsed")
        return True
    except Exception as exc:
        ctx.event("error", where="coding_learning", message=f"登记大纲失败：{exc}")
        return False


def _xhangge_write_notes(ctx, chapter_dir, content):
    """把本章易错点与笔记写到 `第NN章-章节名/易错点与笔记.md`，返回路径或 None。"""
    work_dir = getattr(ctx, "work_dir", None)
    if not work_dir:
        return None
    target = Path(work_dir) / chapter_dir / XHANGGE_NOTES_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _xhangge_restore_deps(entries, all_steps, targets):
    """分轮执行时，按模板恢复 targets 指向已存在步骤的依赖（子集实例化时会被裁掉）。"""
    ids = {s.step_id for s in all_steps}
    template = {e["step"].step_id: e["step"].depends_on for e in entries}
    for s in targets:
        s.depends_on = [d for d in template.get(s.step_id, s.depends_on) if d in ids]


async def _xhangge_run_coding_learning(ctx):
    """编程学习：按进度分轮推进。

    第一轮：大纲（没有时）→ 三段式知识点 → 挖空 MVP，然后停下"等你写完告诉我喵"；
    之后：用户说写完了 → 检验代码；通过 → 问答题 → 易错点笔记 → 复习提醒 → 推进下一章。
    进度存在 xh_wf_progress（stage: start/check/finished）+ 课程表 current_chapter。
    """
    name = "coding_learning"
    entries = _XHANGGE_CODING_STEPS
    progress = xhangge_load_workflow_progress(ctx, name)
    stage = progress.get("stage") or "start"
    course = _xhangge_load_course(ctx)
    chapters = list(getattr(course, "chapters", None) or [])
    current = int(getattr(course, "current_chapter", 0) or 0)
    if stage == "check" and progress.get("chapter") not in (None, current):
        stage = "start"  # 用户在界面上换了章节：从新章节重新开始
    if stage == "finished" and chapters and progress.get("chapter") == current:
        return "这门课的所有章节都学完啦喵！想学新的内容就告诉我吧～"
    state = {"verdict": None}

    async def outline_runner(step, task, agent, tools, extra):
        out = await xhangge_call_agent(ctx, agent, task, tool_names=tools or None,
                                       extra_system=extra, step_id=step.step_id)
        _xhangge_sync_outline(ctx, out or "")
        return out

    async def check_runner(step, task, agent, tools, extra):
        out = await xhangge_call_agent(ctx, agent, task, tool_names=tools or None,
                                       extra_system=extra, step_id=step.step_id)
        found = re.findall(r"【结论】\s*(未通过|通过)", out or "")
        state["verdict"] = (found[-1] == "通过") if found else None
        return out

    async def notes_runner(step, task, agent, tools, extra):
        out = await xhangge_call_agent(ctx, agent, task, tool_names=tools or None,
                                       extra_system=extra, step_id=step.step_id)
        chapter_dir = _xhangge_coding_vars(ctx)["chapter_dir"]
        content = f"# {chapter_dir} 易错点与笔记\n\n{out}\n"
        try:
            from agent_runtime import safety_bridge
            rel = f"{chapter_dir}/{XHANGGE_NOTES_FILENAME}"
            path = await safety_bridge.xhangge_idempotent_tool_call(
                ctx, step, "xhangge_write_file", {"path": rel, "content": content},
                lambda: _xhangge_write_notes(ctx, chapter_dir, content))
        except Exception as exc:
            ctx.event("error", where="coding_notes", message=f"{type(exc).__name__}: {exc}")
            path = None
        state["notes_path"] = str(path) if path else ""
        return out

    def reminder_title():
        v = _xhangge_coding_vars(ctx)
        return f"复习 第{v['chapter_no']}章 {v['chapter_title']}"

    local = {"c1": outline_runner, "c4": check_runner, "c6": notes_runner,
             "c7": _xhangge_reminder_runner(ctx, reminder_title)}
    vars_fn = lambda: _xhangge_coding_vars(ctx)  # noqa: E731 —— 每步执行时读最新课程状态

    def make(ids):
        steps, prompts = xhangge_build_workflow_steps(ctx, entries, vars_fn(), only_ids=ids)
        ex = xhangge_make_workflow_executor(ctx, name, steps, prompts, vars_fn,
                                            local_runners=local)
        return ex, prompts

    def pending_placeholders(ex, ids, prompts):
        """把下一轮才会执行的步骤也挂到计划里展示（状态 pending）。"""
        more, more_prompts = xhangge_build_workflow_steps(ctx, entries, vars_fn(), only_ids=ids)
        _xhangge_restore_deps(entries, ex.steps + more, more)
        for s in more:
            s.error = "等待你完成练习"
        ex.steps.extend(more)
        prompts.update(more_prompts)
        ex.emit()

    if stage != "check":
        ids = ["c2", "c3"] if chapters else ["c1", "c2", "c3"]
        ex, prompts = make(ids)
        _xhangge_plan_event(ctx, name, ex, stage="teach")
        await ex.run()
        v = vars_fn()
        pending_placeholders(ex, ["c4", "c5", "c6", "c7"], prompts)
        xhangge_save_workflow_progress(ctx, name, {"stage": "check", "chapter": v["chapter_no"]})
        by_id = ex.by_id()
        parts = [by_id[i].result for i in ("c1", "c2", "c3")
                 if i in by_id and by_id[i].status == "done" and by_id[i].result.strip()]
        parts.append(f"练习已经放在 `{v['chapter_dir']}/` 里啦，{XHANGGE_WAIT_TEXT}～")
        return "\n\n".join(parts) + ex.skipped_note()

    v = vars_fn()
    if not _XHANGGE_USER_DONE_RE.search(ctx.goal or ""):
        # 用户还在写：只答疑，进度保持在"检验"这一步
        ex, _ = make(["c4q"])
        _xhangge_plan_event(ctx, name, ex, stage="waiting")
        await ex.run()
        answer = ex.by_id()["c4q"].result if ex.by_id()["c4q"].status == "done" else ""
        return ((answer + "\n\n") if answer else "") + f"第 {v['chapter_no']} 章的练习{XHANGGE_WAIT_TEXT}～"

    ex, prompts = make(["c4"])
    _xhangge_plan_event(ctx, name, ex, stage="check")
    await ex.run()
    check = ex.by_id()["c4"]
    if check.status != "done" or state["verdict"] is not True:
        xhangge_save_workflow_progress(ctx, name, {"stage": "check", "chapter": v["chapter_no"]})
        body = check.result if check.status == "done" else "这次没能检查成功喵。"
        return f"{body}\n\n改好了再告诉我喵，我再帮你看一遍～"
    more, more_prompts = xhangge_build_workflow_steps(ctx, entries, v, only_ids=["c5", "c6", "c7"])
    _xhangge_restore_deps(entries, ex.steps + more, more)
    ex.steps.extend(more)
    prompts.update(more_prompts)
    await ex.run()
    by_id = ex.by_id()
    parts = [check.result]
    if by_id["c5"].status == "done":
        parts.append(by_id["c5"].result)
    if state.get("notes_path"):
        parts.append(f"本章的易错点与笔记已经写到 `{v['chapter_dir']}/{XHANGGE_NOTES_FILENAME}` 啦喵。")
    if by_id["c7"].status == "done":
        parts.append(by_id["c7"].result)
    # 推进到下一章（用 db 已有的课程方法，不改表结构）
    total = int(v.get("total") or 0)
    if total and v["chapter_no"] < total:
        try:
            ctx.db.xhangge_set_course_chapter(ctx.session_id, v["chapter_no"] + 1)
        except Exception:
            pass
        _xhangge_load_course(ctx)
        xhangge_save_workflow_progress(ctx, name, {"stage": "start", "chapter": v["chapter_no"] + 1})
        parts.append(f"第 {v['chapter_no']} 章过关啦！准备好了就告诉我，我们开始第 {v['chapter_no'] + 1} 章喵～")
    else:
        xhangge_save_workflow_progress(ctx, name, {"stage": "finished", "chapter": v["chapter_no"]})
        parts.append("恭喜你学完了整门课喵！")
    return "\n\n".join(p for p in parts if p) + ex.skipped_note()


# ============================================================
# 入口
# ============================================================
def xhangge_list_workflows():
    """[(名称, 标题, 描述)]，供路由匹配。"""
    return [(k, v["title"], v["description"]) for k, v in XHANGGE_WORKFLOWS.items()]


async def xhangge_run_workflow(ctx, name):
    """执行一个静态 workflow，只返回最终回答文本。未知名称降级为 plan-and-execute。"""
    try:
        spec = XHANGGE_WORKFLOWS.get(name)
        if spec is None:
            ctx.event("error", where="workflow", message=f"未知 workflow：{name}，改用规划执行")
            from agent_runtime.planning import xhangge_plan_and_execute
            return await xhangge_plan_and_execute(
                ctx, reflection=xhangge_effective_tier(ctx) == "max")
        xhangge_state_call(ctx, "set_mode", f"workflow:{name}")
        xhangge_report(ctx, "plan", f"启动「{spec['title']}」流程喵")
        if name == "coding_learning":
            return await _xhangge_run_coding_learning(ctx)
        if name == "daily_study":
            return await _xhangge_run_daily_study(ctx)
        variables = _xhangge_base_vars(ctx)
        local = {}
        if name == "exam_review":
            local["x5"] = _xhangge_reminder_runner(ctx, lambda: f"错题复习：{xhangge_clip(ctx.goal, 20)}")
        return await _xhangge_run_entries(ctx, name, spec["steps"], variables, spec["final"],
                                          spec["final_mode"], local_runners=local)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        ctx.event("error", where=f"workflow:{name}", message=f"{type(exc).__name__}: {exc}")
        return f"「{name}」流程执行时出了点问题喵：{type(exc).__name__}: {exc}"
