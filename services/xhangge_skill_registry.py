# Author: xhangge
# This project is created by xhangge
"""
xhangge_skill_registry —— 「/」调用用的 skill 总清单

清单里有三类 skill（XhanggeSkillEntry.source）：
    learning   学习文档 4 档：/doc /qa-shallow /qa-medium /qa-deep（中文别名也能用）
    snowcoding snowcoding 的技术栈脚手架：snowcoding/skills/*/SKILL.md
    external   用户在「⚙️ 设置 → 🧩 Skill 喵」里加的目录，每个子文件夹一个 SKILL.md

同名规则：
    内置的名字（学习文档 + 脚手架）先占；外部目录按设置里的顺序排队，
    靠前的生效，后面同名的标成「被覆盖」，设置页里能看到是被谁盖住的。

这个文件只管「有哪些 skill、叫什么、怎么排、正文给模型拼成什么样」，
不碰界面，也不碰数据库（使用次数由调用方从数据库读好传进来）。
"""

import re
from pathlib import Path

import yaml

from config import xhangge_settings as xhangge_config
from models.xhangge_schemas import XhanggeSkillEntry
from services.xhangge_skill_service import XHANGGE_SKILL_COMMANDS, XHANGGE_SKILL_MENU
from snowcoding.skills import registry as _snowcoding_registry

# snowcoding 脚手架目录：和 snowcoding 自己的注册表用同一个位置
XHANGGE_SNOWCODING_SKILLS_DIR = Path(_snowcoding_registry.__file__).resolve().parent

# 来源排序：内置在前
_XHANGGE_SOURCE_RANK = {"learning": 0, "snowcoding": 1, "external": 2}

# 「/名字 后面的话」：名字到第一个空白为止
_XHANGGE_COMMAND_RE = re.compile(r"/(\S+)(?:\s+(.*))?\Z", re.S)
_XHANGGE_SPACE_RE = re.compile(r"\s+")


# ============================================================
# 解析 SKILL.md
# ============================================================
def xhangge_parse_skill_text(text):
    """解析 SKILL.md 的文字，返回 (meta: dict, body: str)。

    开头两行 --- 之间是 YAML 配置（name / description / metadata ...）。
    用 YAML 解析才认得多行写法（description: |）和嵌套字段（metadata: 下面那层）；
    YAML 写坏了就退回逐行 key: value，至少 name 和单行 description 还能读出来。
    """
    text = (text or "").lstrip("\ufeff")
    meta, body = {}, text
    if not text.startswith("---"):
        return meta, body
    end = text.find("\n---", 3)
    if end == -1:
        return meta, body
    head = text[3:end]
    body = text[end + 4:].lstrip("\r\n")
    try:
        loaded = yaml.safe_load(head)
    except yaml.YAMLError:
        loaded = None
    if isinstance(loaded, dict):
        meta = loaded
    else:
        # 只取顶格写的行，缩进的行属于上一个字段（嵌套 / 多行），不能当成新字段
        for line in head.splitlines():
            if ":" in line and not line[:1].isspace():
                key, _, value = line.partition(":")
                meta[key.strip()] = value.strip()
    return meta, body


def _xhangge_read_skill(folder, source, root_dir=""):
    """读一个 skill 文件夹（里面要有 SKILL.md）；没有或读不了就返回 None。"""
    skill_file = folder / "SKILL.md"
    if not skill_file.is_file():
        return None
    try:
        meta, _ = xhangge_parse_skill_text(
            skill_file.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    name = str(meta.get("name") or "").strip()
    # 名字要能跟在 / 后面一口气打出来：没写或带空格就退回文件夹名
    if not name or _XHANGGE_SPACE_RE.search(name):
        name = _XHANGGE_SPACE_RE.sub("-", folder.name.strip())
    return XhanggeSkillEntry(
        name=name,
        description=str(meta.get("description") or "").strip(),
        source=source,
        skill_dir=str(folder.resolve()),
        root_dir=root_dir,
    )


def xhangge_scan_skill_root(root, source="external"):
    """扫一个 skill 根目录：只看下一层子文件夹，跳过 . 开头的隐藏目录。

    目录不存在或读不了时返回空列表，不抛错（设置页会显示「目录不存在」）。
    """
    base = Path(str(root)).expanduser()
    if not base.is_dir():
        return []
    try:
        subs = sorted(base.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    root_dir = str(base.resolve()) if source == "external" else ""
    entries = []
    for sub in subs:
        if sub.name.startswith(".") or not sub.is_dir():
            continue
        entry = _xhangge_read_skill(sub, source, root_dir)
        if entry is not None:
            entries.append(entry)
    return entries


# ============================================================
# 总清单
# ============================================================
def _xhangge_learning_entries():
    """学习文档 4 档：没有 SKILL.md，名字和别名来自 xhangge_skill_service。"""
    labels = {key: label for key, label, _, _ in XHANGGE_SKILL_MENU}
    return [
        XhanggeSkillEntry(
            name=command,
            description=labels.get(key, command) + "：把本会话聊过的内容整理成复习资料",
            source="learning",
            aliases=(alias,),
            learning_key=key,
        )
        for key, command, alias in XHANGGE_SKILL_COMMANDS
    ]


def xhangge_clean_skill_dirs(skill_dirs):
    """整理设置里的目录列表：去掉空值和重复（按真实路径比），保持原顺序。"""
    result, seen = [], set()
    for raw in skill_dirs or []:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            key = str(Path(text).expanduser().resolve())
        except OSError:
            key = text
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def xhangge_skill_source_label(entry):
    """一个 skill 的来源，给界面显示用。"""
    if entry.source == "learning":
        return "📖 学习文档（内置）"
    if entry.source == "snowcoding":
        return "💻 snowcoding（内置）"
    return "📁 " + (entry.root_dir or "外部目录")


def xhangge_list_all_skills(skill_dirs=None):
    """全部 skill（含被覆盖的），顺序：学习文档 → 脚手架 → 外部目录（按设置里的顺序）。

    被同名覆盖的条目，shadowed_by 写着盖住它的那个来自哪；设置页据此标灰。
    名字和别名都参与「同名」判断，不分大小写。
    """
    entries = _xhangge_learning_entries()
    entries += xhangge_scan_skill_root(XHANGGE_SNOWCODING_SKILLS_DIR, "snowcoding")
    for root in xhangge_clean_skill_dirs(skill_dirs):
        entries += xhangge_scan_skill_root(root, "external")
    owners = {}
    for entry in entries:
        keys = [entry.name.lower()] + [a.lower() for a in entry.aliases]
        owner = next((owners[k] for k in keys if k in owners), None)
        if owner is not None:
            entry.shadowed_by = xhangge_skill_source_label(owner)
            continue
        for k in keys:
            owners[k] = entry
    return entries


def xhangge_available_skills(skill_dirs=None):
    """生效的 skill（去掉被同名覆盖的）。"""
    return [e for e in xhangge_list_all_skills(skill_dirs) if not e.shadowed_by]


def xhangge_find_skill(name, entries):
    """按名字或别名找生效的 skill（不分大小写）；找不到返回 None。"""
    target = (name or "").strip().lower()
    if not target:
        return None
    for entry in entries:
        if entry.shadowed_by:
            continue
        if target == entry.name.lower() or target in (a.lower() for a in entry.aliases):
            return entry
    return None


def xhangge_parse_skill_command(text, entries):
    """看消息是不是以「/skill名」开头；是就返回 (skill, 后面的话)，否则 None。

    只认消息开头的 /，名字到第一个空白为止。匹配不上任何 skill
    （比如「/usr/bin 是啥」）就返回 None，调用方按普通消息发。
    """
    match = _XHANGGE_COMMAND_RE.match((text or "").strip())
    if match is None:
        return None
    entry = xhangge_find_skill(match.group(1), entries)
    if entry is None:
        return None
    return entry, (match.group(2) or "").strip()


# ============================================================
# 提示框：前缀匹配 + 按常用度排序
# ============================================================
def xhangge_match_skills(prefix, entries):
    """前缀匹配（不分大小写，名字和别名都算）；空前缀 = 全部生效的。"""
    p = (prefix or "").strip().lower()
    result = []
    for entry in entries:
        if entry.shadowed_by:
            continue
        names = [entry.name.lower()] + [a.lower() for a in entry.aliases]
        if not p or any(n.startswith(p) for n in names):
            result.append(entry)
    return result


def xhangge_rank_skills(entries, usage=None):
    """按「最常用」排序。

    调用次数多的在前，次数一样看最近一次使用时间；都没用过时内置在前
    （学习文档保持菜单里的顺序），其余按名字字母序。
    usage：{skill 名: (次数, 最近使用时间字符串)}，由调用方从数据库读好传进来。
    """
    usage = usage or {}
    menu_order = {key: i for i, (key, _, _) in enumerate(XHANGGE_SKILL_COMMANDS)}
    # 先按"没用过时"的顺序排好，再按使用情况稳定排序（次数相同的保持前面的顺序）
    base = sorted(entries, key=lambda e: (
        _XHANGGE_SOURCE_RANK.get(e.source, 9),
        menu_order.get(e.learning_key, 0),
        e.name.lower(),
    ))
    return sorted(base, key=lambda e: tuple(usage.get(e.name, (0, ""))), reverse=True)


def xhangge_suggest_skills(prefix, entries, usage=None):
    """提示框显示哪些：只打「/」给最常用的 3 个；打了前缀给最多 8 个匹配项。"""
    ranked = xhangge_rank_skills(xhangge_match_skills(prefix, entries), usage)
    if (prefix or "").strip():
        return ranked[:xhangge_config.XHANGGE_SKILL_POPUP_MAX]
    return ranked[:xhangge_config.XHANGGE_SKILL_POPUP_TOP]


def xhangge_skill_short_desc(entry, limit=60):
    """描述压成一行（多行 description 会把换行和缩进合并成空格），太长截断。"""
    text = _XHANGGE_SPACE_RE.sub(" ", entry.description or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ============================================================
# 挂载后拼给模型的说明
# ============================================================
def xhangge_load_skill_body(entry):
    """读某个 skill 的 SKILL.md 正文（去掉开头的配置）；读不到返回空字符串。"""
    if entry is None or not entry.skill_dir:
        return ""
    try:
        text = (Path(entry.skill_dir) / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return xhangge_parse_skill_text(text)[1].strip()


def xhangge_build_skill_context(entry, mode="chat"):
    """把挂着的 skill 拼成一段给模型的说明（接在系统提示词后面）。

    mode="chat"  聊天模式：模型读不了文件、跑不了脚本，提醒它别假装执行；
    mode="agent" Agent / snowcoding：告诉它 skill 目录在哪、只能读不能写、脚本怎么跑。
    正文超过 XHANGGE_SKILL_BODY_LIMIT 字就截断并注明。
    """
    body = xhangge_load_skill_body(entry)
    limit = xhangge_config.XHANGGE_SKILL_BODY_LIMIT
    truncated = len(body) > limit
    if truncated:
        body = body[:limit] + f"\n…（正文超过 {limit} 字，后面截掉了）"
    lines = [
        f"【🧩 当前挂载的 skill：{entry.name}】",
        f"用户在本会话里用「/{entry.name}」调用了这个 skill，本会话接下来的回答都按下面的说明来做；"
        "说明里要求先跟用户确认的事项，先问清楚再动手。",
    ]
    if mode == "agent":
        lines.append(f"skill 目录（只读）：{entry.skill_dir}")
        lines.append(
            "说明里的相对路径（例如 references/xxx.md、scripts/xxx.py）都相对这个目录。"
            "读里面的文件用 xhangge_read_file 并传绝对路径；要跑里面的脚本，"
            "用 xhangge_run_command 写脚本的绝对路径（命令仍在工作目录里执行，用户会先确认）。"
            "skill 目录只能读，不能往里写文件。"
        )
        if truncated:
            lines.append(
                f"正文被截断了，需要后面的内容时用 xhangge_read_file 读 "
                f"{Path(entry.skill_dir) / 'SKILL.md'}。"
            )
    else:
        lines.append(
            "当前是聊天模式：你读不了文件、跑不了脚本。说明里需要读文件或执行脚本的步骤，"
            "请告诉用户切到「🤖 Agent 喵」模式再继续，不要假装已经执行过。"
        )
    lines.append("—— skill 说明开始 ——")
    lines.append(body or "（这个 skill 的正文是空的）")
    lines.append("—— skill 说明结束 ——")
    return "\n".join(lines)
