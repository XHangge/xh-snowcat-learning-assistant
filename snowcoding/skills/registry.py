# Author: xhangge
"""snowcoding skill 注册表：扫描 skills/ 下的技术栈脚手架，按需加载。

模仿 Claude 的 skill 机制（渐进式披露）：
- 平时只把每个 skill 的 name + description 列给模型看（很省 token）；
- 模型判断需要哪个技术栈，再调用 xhangge_load_skill(name) 拉全文。

新增一个技术栈 = 在 skills/ 下放一个文件夹，里面一个 SKILL.md，
带 YAML frontmatter（name/description），无需改任何代码。
"""

from pathlib import Path

_SKILLS_DIR = Path(__file__).resolve().parent


def _parse_front_matter(text):
    """解析 SKILL.md 顶部的 --- frontmatter ---，返回 (meta: dict, body: str)。"""
    meta = {}
    body = text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            head = text[3:end].strip()
            body = text[end + 4:].lstrip("\n")
            for line in head.splitlines():
                if ":" in line:
                    key, _, value = line.partition(":")
                    meta[key.strip()] = value.strip()
    return meta, body


def xhangge_list_skills():
    """列出所有可用 skill 的 (name, description)。文件缺失/损坏时跳过，不抛错。"""
    skills = []
    for sub in sorted(_SKILLS_DIR.iterdir()):
        skill_file = sub / "SKILL.md"
        if not sub.is_dir() or not skill_file.is_file():
            continue
        try:
            meta, _ = _parse_front_matter(skill_file.read_text(encoding="utf-8"))
        except OSError:
            continue
        name = meta.get("name") or sub.name
        skills.append((name, meta.get("description", "")))
    return skills


def xhangge_load_skill(name):
    """按 name 加载某个 skill 的正文；找不到返回 None。"""
    target = (name or "").strip().lower()
    for sub in _SKILLS_DIR.iterdir():
        skill_file = sub / "SKILL.md"
        if not sub.is_dir() or not skill_file.is_file():
            continue
        try:
            meta, body = _parse_front_matter(skill_file.read_text(encoding="utf-8"))
        except OSError:
            continue
        meta_name = (meta.get("name") or sub.name).strip().lower()
        if target in (meta_name, sub.name.strip().lower()):
            return body
    return None


def xhangge_skills_catalog_text():
    """把 skill 目录拼成一段给系统提示词用的清单文字。"""
    lines = []
    for name, desc in xhangge_list_skills():
        lines.append(f"- {name}：{desc}")
    return "\n".join(lines) if lines else "（暂无可用技术栈脚手架喵）"
