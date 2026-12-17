"""Repository skills in the OpenHands ``SKILL.md`` format.

A skill is a folder under ``.agents/skills/<name>/SKILL.md`` with YAML
front-matter (``name``, ``description``, optional ``triggers``) and Markdown
instructions. Automatic matching uses triggers; the reserved `/skill <name>`
command selects one named skill (quote names containing spaces). Optional `manual_only: true` disables automatic
matching for that skill.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

__all__ = [
    "Skill",
    "SkillSelectionError",
    "load_skills",
    "match_skills",
    "skill_rules",
    "skill_rule_selection",
]

_SKILL_GLOB = "*/SKILL.md"
_MAX_SKILL_CHARS = 1500
_MAX_RULE_CHARS = 6000
_MAX_FILE_BYTES = 64 * 1024
_MAX_LOADED_SKILLS = 64
_MAX_MATCHED_SKILLS = 4
_MAX_NAME_CHARS = 80
_MAX_LOAD_DIAGNOSTICS = 64


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    triggers: tuple[str, ...]
    content: str
    manual_only: bool = False
    source_kind: str = ""
    source_id: str = ""
    definition_sha256: str = ""


class SkillSelectionError(ValueError):
    """An explicit host skill selection cannot be fulfilled."""


def _host_skill_overrides() -> dict[str, str]:
    """Read only restrictive, operator-owned settings; never accept request overrides."""
    raw = os.environ.get("XCAGI_AGENT_SKILL_OVERRIDES", "").strip()
    if not raw:
        return {}
    try:
        raw_size = len(raw.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise SkillSelectionError("宿主技能覆盖配置无效") from exc
    if raw_size > 16 * 1024:
        raise SkillSelectionError("宿主技能覆盖配置超过容量限制")

    def normalize(pairs):
        result = {}
        for name, mode in pairs:
            name = name.strip()
            name.encode("utf-8")
            key = name.casefold()
            if (
                not 1 <= len(name) <= _MAX_NAME_CHARS
                or key in result
                or mode not in ("disabled", "manual_only")
            ):
                raise SkillSelectionError("宿主技能覆盖配置无效")
            result[key] = mode
        return result

    try:
        result = json.loads(raw, object_pairs_hook=normalize)
    except (ValueError, RecursionError) as exc:
        raise SkillSelectionError("宿主技能覆盖配置无效") from exc
    if not isinstance(result, dict) or len(result) > _MAX_LOADED_SKILLS:
        raise SkillSelectionError("宿主技能覆盖配置无效")
    return result


def _explicit_skill_name(message: str) -> str | None:
    # Only the reserved command at the start of the message is explicit.
    parts = str(message or "").split(maxsplit=2)
    if not str(message or "").startswith("/skill") or not parts or parts[0] != "/skill":
        return None
    if len(parts) < 2:
        return ""
    if parts[1].startswith(('"', "'")):
        lexer = shlex.shlex(message[len("/skill") :].lstrip(), posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            return lexer.get_token() or ""
        except ValueError:
            return ""
    return parts[1]


def _workspace_roots() -> list[Path]:
    roots: list[Path] = []
    configured = str(os.environ.get("XCAGI_SKILLS_DIRS") or "").strip()
    if configured:
        roots.extend(Path(item).expanduser() for item in configured.split(os.pathsep) if item)
    repo_root = Path(__file__).resolve().parents[4]
    product_root = repo_root / "xc"
    for root in (product_root, repo_root):
        roots.extend([root / ".agents" / "skills", root / ".openhands" / "skills"])
    return roots


def _load_skill_metadata(front: str) -> Any:
    """Reject repeated explicit fields without changing YAML merge precedence."""
    loader = yaml.SafeLoader(front)
    try:
        node = loader.get_single_node()
        # A merge source contributes effective top-level fields too. Check each
        # source before SafeLoader flattens it, retaining legal merge precedence.
        pending = [node] if isinstance(node, yaml.MappingNode) else []
        seen = set()
        # Visit explicit fields before inherited ones, then merge sources
        # left to right. The first definition of each field wins.
        effective: dict[str, tuple[yaml.ScalarNode, yaml.Node]] = {}
        while pending:
            source = pending.pop()
            if id(source) in seen:
                continue
            seen.add(id(source))
            if isinstance(source, yaml.SequenceNode):
                pending.extend(reversed(source.value))
                continue
            if not isinstance(source, yaml.MappingNode):
                continue
            keys: set[str] = set()
            for key, value in source.value:
                if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                    continue
                if key.value in keys:
                    raise yaml.YAMLError("duplicate skill metadata field")
                keys.add(key.value)
                effective.setdefault(key.value, (key, value))
            merge_sources = [
                value for key, value in source.value if key.tag == "tag:yaml.org,2002:merge"
            ]
            if len(merge_sources) > 1:
                raise yaml.YAMLError("duplicate skill metadata merge directive")
            pending.extend(merge_sources)
        if isinstance(node, yaml.MappingNode):
            # PyYAML 6.0.4 can reverse precedence for equal merge keys stored
            # as distinct strings. Make inherited winners explicit at the root
            # while leaving SafeLoader to validate and construct the full graph.
            explicit = {id(key) for key, _ in node.value}
            node.value.extend(pair for pair in effective.values() if id(pair[0]) not in explicit)
        try:
            return loader.construct_document(node) if node is not None else None
        except (ValueError, LookupError, AttributeError, OverflowError) as exc:
            # SafeLoader scalar constructors can raise native Python errors
            # (for example, an impossible date or malformed explicit tag).
            raise yaml.YAMLError("invalid skill metadata scalar") from exc
    finally:
        loader.dispose()


def _open_skill_file(path: str, flags: int) -> int:
    # A trusted directory can still contain an accidentally created FIFO.
    # Avoid blocking if the file changes between the path check and open.
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _parse_skill(path: Path, resolved: Path) -> tuple[Skill | None, str]:
    try:
        if not resolved.is_file():
            return None, "unreadable"
        with open(resolved, "rb", opener=_open_skill_file) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None, "unreadable"
            raw = stream.read(_MAX_FILE_BYTES + 1)
        if len(raw) > _MAX_FILE_BYTES:
            return None, "oversized"
        text = raw.decode("utf-8")
    except OSError:
        return None, "unreadable"
    except UnicodeError:
        return None, "invalid_encoding"
    body = text
    meta: dict[str, Any] = {}
    if text.startswith("---"):
        _, _, rest = text.partition("---")
        front, separator, body = rest.partition("\n---")
        if not separator:
            return None, "invalid_metadata"
        try:
            parsed = _load_skill_metadata(front)
        except (yaml.YAMLError, RecursionError):
            return None, "invalid_metadata"
        if not isinstance(parsed, dict):
            return None, "invalid_metadata"
        meta = parsed
    name = meta.get("name")
    if name is None or name == "":
        name = path.parent.name
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= _MAX_NAME_CHARS:
        return None, "invalid_metadata"
    name = name.strip()
    description = meta.get("description")
    if description is None:
        description = ""
    if not isinstance(description, str):
        return None, "invalid_metadata"
    description = description.strip()[:300]
    raw_triggers = meta.get("triggers", meta.get("when", []))
    if raw_triggers is None:
        raw_triggers = []
    if isinstance(raw_triggers, str):
        raw_triggers = [raw_triggers]
    if not isinstance(raw_triggers, list):
        return None, "invalid_metadata"
    triggers = tuple(
        item.strip().casefold()
        for item in raw_triggers[:32]
        if isinstance(item, str) and 1 <= len(item.strip()) <= 120
    )
    # YAML escapes can introduce non-UTF-8 text even in a valid UTF-8 file.
    try:
        for value in (name, description, *triggers):
            value.encode("utf-8")
    except UnicodeEncodeError:
        return None, "invalid_metadata"
    content = body.strip()
    if not name or not content:
        return None, "empty_content"
    manual_only = meta.get("manual_only", False)
    if not isinstance(manual_only, bool):
        return None, "invalid_metadata"
    # Keep the file locator private. The opaque identity distinguishes equal
    # definitions in two trusted roots. It never participates in authorization.
    repository = Path(__file__).resolve().parents[4]
    packaged = (
        resolved.is_relative_to(repository)
        and resolved.parent.parent.name == "skills"
        and resolved.parent.parent.parent.name in {".agents", ".openhands"}
    )
    source_kind = "repository" if packaged else "directory"
    locator = resolved.relative_to(repository) if source_kind == "repository" else resolved
    source_id = hashlib.sha256(
        b"host-skill-v1\0" + source_kind.encode() + b"\0" + os.fsencode(locator.as_posix())
    ).hexdigest()
    skill = Skill(
        name=name,
        description=description,
        triggers=triggers,
        content=content,
        manual_only=manual_only,
        source_kind=source_kind,
        source_id=source_id,
        definition_sha256=hashlib.sha256(raw).hexdigest(),
    )
    return skill, "loaded"


def load_skills(
    roots: list[Path] | None = None,
    *,
    diagnostics: list[dict[str, int | str]] | None = None,
) -> list[Skill]:
    """Load trusted definitions; optionally collect private, bounded scan diagnostics.

    Positions are zero-based within this scan, not stable file identities.
    Supply an empty collector; only fixed status codes and positions are recorded.
    This reports loading, not selection, enablement or execution authorization.
    """

    def record(root_index: int, candidate_index: int, status: str) -> None:
        if diagnostics is None:
            return
        if len(diagnostics) < _MAX_LOAD_DIAGNOSTICS:
            diagnostics.append(
                {"root_index": root_index, "candidate_index": candidate_index, "status": status}
            )
        elif len(diagnostics) == _MAX_LOAD_DIAGNOSTICS:
            diagnostics.append({"status": "diagnostics_limit"})

    skills: list[Skill] = []
    seen: set[str] = set()
    for root_index, root in enumerate(roots if roots is not None else _workspace_roots()):
        if not root.is_dir():
            continue
        for candidate_index, path in enumerate(sorted(root.glob(_SKILL_GLOB))):
            if len(skills) >= _MAX_LOADED_SKILLS:
                record(root_index, candidate_index, "load_limit")
                return skills
            try:
                resolved = path.resolve()
                resolved.relative_to(root.resolve())
            except (OSError, RuntimeError, ValueError):
                record(root_index, candidate_index, "invalid_location")
                continue
            skill, status = _parse_skill(path, resolved)
            if skill is None:
                record(root_index, candidate_index, status)
                continue
            if skill.name.casefold() in seen:
                record(root_index, candidate_index, "shadowed")
                continue
            seen.add(skill.name.casefold())
            skills.append(skill)
            record(root_index, candidate_index, status)
    return skills

def match_skills(message: str, skills: list[Skill] | None = None) -> list[Skill]:
    """Select an explicit name or match ordinary automatic triggers."""
    text = str(message or "").casefold()
    if not text:
        return []
    available = load_skills() if skills is None else skills
    overrides = _host_skill_overrides()
    explicit = _explicit_skill_name(message)
    if explicit is not None:
        # Preserve complete single-token literal quoted names, but never let an
        # incomplete quote prefix intercept a multi-word or malformed command.
        tokens = message.split(maxsplit=2)
        if (
            len(tokens) > 1
            and len(tokens[1]) >= 2
            and tokens[1][0] in ('"', "'")
            and tokens[1][-1] == tokens[1][0]
        ):
            literal = next(
                (s for s in available if s.name.casefold() == tokens[1].casefold()), None
            )
            if literal is not None:
                explicit = literal.name
        if not 1 <= len(explicit) <= _MAX_NAME_CHARS:
            return []
        if overrides.get(explicit.casefold()) == "disabled":
            raise SkillSelectionError("指定宿主技能已被宿主配置停用")
        return [skill for skill in available if skill.name.casefold() == explicit.casefold()][:1]
    return [
        skill
        for skill in available
        if not skill.manual_only
        and skill.name.casefold() not in overrides
        and any(t in text for t in skill.triggers)
    ]


def skill_rules(message: str, skills: list[Skill] | None = None) -> list[str]:
    """Planner rule lines for matched skills, bounded per skill."""
    return skill_rule_selection(message, skills)[0]


def skill_rule_selection(
    message: str, skills: list[Skill] | None = None
) -> tuple[list[str], list[dict[str, Any]]]:
    """Select guidance once and record how much of each match fits the existing budgets."""
    explicit = _explicit_skill_name(message) is not None
    if os.environ.get("XCAGI_AGENT_SKILLS_ENABLED", "1") == "0":
        if explicit:
            raise SkillSelectionError("宿主技能已停用")
        return [], []
    matched = match_skills(message, skills)
    if explicit and not matched:
        raise SkillSelectionError("指定宿主技能不可用；请核对技能名称及宿主配置")
    if explicit and len(matched[0].content) > _MAX_SKILL_CHARS:
        raise SkillSelectionError(
            f"指定宿主技能正文超过 {_MAX_SKILL_CHARS} 字符上限，不能完整加载；请缩短后重试"
        )
    rules: list[str] = []
    selection = []
    remaining = _MAX_RULE_CHARS
    for skill in matched[:_MAX_LOADED_SKILLS]:
        name = skill.name[:_MAX_NAME_CHARS]
        prefix = f"技能「{name}」："
        body = skill.content[: min(_MAX_SKILL_CHARS, max(0, remaining - len(prefix)))]
        if len(rules) >= _MAX_MATCHED_SKILLS or not body:
            body = ""
            status = "omitted"
        else:
            rule = prefix + body
            rules.append(rule)
            remaining -= len(rule)
            status = "complete" if len(body) == len(skill.content) else "truncated"
        row = {"name": name, "status": status, "included_chars": len(body)}
        if body and skill.definition_sha256 and skill.source_id and skill.source_kind:
            row.update(
                source_kind=skill.source_kind,
                source_id=skill.source_id,
                definition_sha256=skill.definition_sha256,
            )
        selection.append(row)
    return rules, selection
