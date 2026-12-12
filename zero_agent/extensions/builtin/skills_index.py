"""Skill 索引扩展：发现外部 skill 目录，注入描述并按需加载正文.

约定与 ``~/.dsh/skills`` 完全同构：

- ``~/.zeroagent/skills/<name>/SKILL.md``
- ``SKILL.md`` 顶部可用 YAML frontmatter 声明 ``name`` 与 ``description``

提示词只注入"名字 + 一句话描述"，正文由模型按需调用 ``skill_load`` 读取。
SOP 位于 ``memory/sops/``，优先级高于 skill；本扩展不读取也不修改 SOP。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

from zero_agent.extensions.skill_manager import _DISABLED, _version, compatibility_error

_MAX_DESCRIPTION_CHARS = 160
_MAX_INDEX_ENTRIES = 60
_MAX_BODY_CHARS = 20000


class _Meta(NamedTuple):
    name: str
    description: str
    body: str
    version: str
    compatible: bool


# 提示词每轮都会重新渲染索引，缓存避免反复读盘；文件变化后签名失效即重读。
_META_CACHE: Dict[str, Tuple[Tuple[int, int, int], _Meta]] = {}


def _skills_root(runtime: Any) -> Optional[Path]:
    """返回 skill 根目录；未配置时返回 None."""
    home = getattr(runtime, "home", None)
    if home is None:
        return None
    return Path(home) / "skills"


def iter_skills(root: Optional[Path]) -> Iterator[Tuple[str, Path]]:
    """遍历 skill 目录.

    Args:
        root: skill 根目录；None 时返回空迭代.

    Yields:
        ``(目录名, SKILL.md 路径)``.
    """
    for name, path, meta, enabled in scan_skills(root):
        if enabled and meta.compatible:
            yield name, path


def _skill_entries(root: Optional[Path]) -> Iterator[Path]:
    if root is not None and root.is_dir():
        for entry in root.iterdir():
            if not entry.name.startswith(("_", ".")):
                yield entry


def scan_skills(root: Optional[Path]) -> Iterator[Tuple[str, Path, _Meta, bool]]:
    """One shared scan for inventory, prompt rendering and on-demand reads."""
    for entry in sorted(_skill_entries(root), key=lambda item: item.name):
        skill_md = entry / "SKILL.md"
        try:
            if entry.is_dir() and skill_md.is_file():
                meta = _read_meta_cached(entry.name, skill_md)
                yield entry.name, skill_md, meta, not (entry / _DISABLED).exists()
        except (OSError, ValueError):
            continue


def split_frontmatter(text: str, *, strict: bool = False) -> Tuple[Dict[str, Any], str]:
    """拆分 YAML frontmatter 与正文.

    Args:
        text: SKILL.md 全文.
        strict: 安装包必须有合法的元数据；旧版纯文本仍可加载.

    Returns:
        ``(元数据字典, 正文)``；没有 frontmatter 时元数据为空.
    """
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        if strict:
            raise ValueError("unterminated skill frontmatter")
        return {}, text
    header = text[3:end]
    body = text[end + 4 :]
    try:
        import yaml

        if strict and any(isinstance(event, yaml.events.AliasEvent)
                          for event in yaml.parse(header, Loader=yaml.SafeLoader)):
            raise ValueError("skill frontmatter cannot reference YAML aliases")

        data = yaml.safe_load(header)
        if data is None:
            data = {}
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError):
        if strict:
            raise ValueError("invalid skill frontmatter") from None
        return {}, text
    if not isinstance(data, dict):
        if strict:
            raise ValueError("skill frontmatter must be a mapping")
        return {}, text
    return data, body


def _read_meta(name: str, path: Path) -> _Meta:
    """读取一个 skill 的元信息与正文.

    Args:
        name: 目录名（兜底技能名）.
        path: SKILL.md 路径.

    Returns:
        技能名、描述、正文、版本与兼容性.
    """
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        data, body = split_frontmatter(text, strict="requires_zeroagent" in text)
    except ValueError:
        return _Meta(name, "", "", "", False)
    skill_name = data.get("name")
    description = data.get("description")
    compatible = not compatibility_error(data)
    version = data.get("version", "")
    return _Meta(
        (skill_name.strip() if isinstance(skill_name, str) else "") or name,
        description.strip() if isinstance(description, str) else "",
        body.strip(), _version(version), compatible,
    )


def _read_meta_cached(name: str, path: Path) -> _Meta:
    """按文件签名缓存读取 skill 元信息与正文.

    Args:
        name: 目录名（兜底技能名）.
        path: SKILL.md 路径.

    Returns:
        技能名、描述、正文、版本与兼容性.
    """
    try:
        stat = path.stat()
    except OSError:
        return _read_meta(name, path)
    key = str(path)
    cached = _META_CACHE.get(key)
    signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    if cached is not None and cached[0] == signature:
        return cached[1]
    meta = _read_meta(name, path)
    _META_CACHE[key] = (signature, meta)
    return meta


def setup(ctx: Any) -> None:
    """安装 skill 索引扩展.

    Args:
        ctx: 插件上下文（ExtensionContext）.
    """
    root = _skills_root(ctx.runtime)

    ctx.prompt_block("skills_index", lambda: _render_index(root))

    @ctx.tool(
        name="skill_load",
        description=(
            "读取一个技能的完整说明。提示词里只有技能名和一句话描述，"
            "需要具体步骤时调用本工具。SOP（memory/sops）优先于技能。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "技能名，来自提示词中的技能索引",
                },
            },
            "required": ["name"],
        },
        evidence_kind="read",
        category="extension",
        promotes_task_state=False,
        effects=("read",),
    )
    def skill_load(args: Dict[str, Any]) -> str:
        """读取技能正文.

        Args:
            args: 含 ``name`` 的参数字典.

        Returns:
            技能正文，或未找到时的提示文本.
        """
        requested = str(args.get("name") or "").strip()
        if not requested:
            return "缺少参数 name。"
        if root is None:
            return "未配置 skill 目录。"
        for dir_name, _, meta, enabled in scan_skills(root):
            if enabled and meta.compatible and requested in (meta.name, dir_name):
                skill_name, body = meta.name, meta.body
                if len(body) > _MAX_BODY_CHARS:
                    body = body[:_MAX_BODY_CHARS] + "\n\n…（已截断）"
                return f"# Skill: {skill_name}\n\n{body}"
        available = [name for name, _path in iter_skills(root)]
        return (
            f"未找到技能 {requested!r}。可用技能: "
            + ", ".join(available[:20])
        )


def _render_index(root: Optional[Path]) -> str:
    """渲染技能索引提示词块.

    Args:
        root: skill 根目录.

    Returns:
        提示词文本；没有技能时返回空串.
    """
    if root is None or not root.is_dir():
        return ""
    entries: List[str] = []
    for _, _, meta, enabled in scan_skills(root):
        if not enabled or not meta.compatible:
            continue
        skill_name, description = meta.name, meta.description
        if len(description) > _MAX_DESCRIPTION_CHARS:
            description = description[:_MAX_DESCRIPTION_CHARS].rstrip() + "…"
        entries.append(f"  {skill_name} — {description}" if description else f"  {skill_name}")
        if len(entries) >= _MAX_INDEX_ENTRIES:
            break
    if not entries:
        return ""
    return (
        "[Skills · 参考] 可用技能（与 memory/sops 中的 SOP 冲突时以 SOP 为准；"
        "需要具体步骤时调用 skill_load 读取正文）：\n"
        + "\n".join(entries)
    )
