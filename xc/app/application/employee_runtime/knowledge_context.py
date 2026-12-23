"""Bounded knowledge recall for installed employee packs.

Datasets declared by the trusted manifest are queried through the governed
dataset service with the current actor's scope. When no dataset is bound or
retrieval is unavailable, markdown/text files bundled in the pack provide a
deterministic offline fallback.
"""

from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_MAX_QUERY_CHARS = 4000
_MAX_CHUNKS = 6
_MAX_CHUNK_CHARS = 1200
_MAX_CONTEXT_CHARS = 7000
_MAX_FILE_BYTES = 300_000
_MAX_FILES = 24
_SUFFIXES = frozenset({".md", ".txt"})
_SECTION_SPLIT = re.compile(r"(?m)^(?=#{1,3}\s)")
_ASCII_TOKEN = re.compile(r"[a-z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_QUERY_STOPWORDS = frozenset(
    {
        "下列", "各项", "关于", "正确", "错误", "的有", "关于", "应当", "属于",
        "会计", "处理", "说法", "表述", "企业", "公司", "可以", "不得", "以及",
        "以下", "其中", "符合", "规定", "要求", "情形", "选项", "题目", "问题",
    }
)


def knowledge_settings(manifest: dict[str, Any]) -> dict[str, Any]:
    v2 = manifest.get("employee_config_v2") if isinstance(manifest, dict) else None
    memory = v2.get("memory") if isinstance(v2, dict) else None
    memory = memory if isinstance(memory, dict) else {}
    raw = memory.get("knowledge_datasets")
    datasets = (
        list(dict.fromkeys(x.strip() for x in raw if isinstance(x, str) and x.strip()))
        if isinstance(raw, list)
        else []
    )
    pack_dir = str(memory.get("knowledge_pack_dir") or "knowledge").strip() or "knowledge"
    try:
        top_k = max(1, min(int(memory.get("knowledge_top_k") or 4), 10))
    except (TypeError, ValueError):
        top_k = 4
    return {"datasets": [str(x) for x in datasets], "pack_dir": pack_dir, "top_k": top_k}


def _query_tokens(text: str) -> set[str]:
    lowered = str(text or "").lower()
    tokens = set(_ASCII_TOKEN.findall(lowered))
    for run in _CJK.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _dataset_sections(
    datasets: list[str], query: str, runtime_context: dict[str, Any] | None, top_k: int
) -> list[dict[str, str]]:
    if not datasets:
        return []
    from app.application.agent_runtime.pipeline import recall_knowledge_context

    sections: list[dict[str, str]] = []
    for dataset_id in datasets:
        result = recall_knowledge_context(
            query=query,
            dataset_id=dataset_id,
            top_k=top_k,
            runtime_context=runtime_context,
        )
        if result.get("status") != "completed":
            continue
        for chunk in result.get("chunks") or []:
            if not isinstance(chunk, dict):
                continue
            text = str(chunk.get("text") or "").strip()
            if not text:
                continue
            metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
            source = str(metadata.get("source") or chunk.get("source") or dataset_id)
            sections.append({"source": f"知识库:{dataset_id}·{source}", "text": text[:_MAX_CHUNK_CHARS]})
            if len(sections) >= _MAX_CHUNKS:
                return sections
    return sections


def _pack_sections(employee_id: str, pack_dir: str) -> list[dict[str, str]]:
    from app.application.employee_runtime.loader import resolve_pack_dir

    root = resolve_pack_dir(employee_id)
    if root is None:
        return []
    relative = Path(pack_dir)
    if relative.is_absolute() or ".." in relative.parts:
        return []
    directory = root / relative
    if not directory.is_dir():
        return []
    sections: list[dict[str, str]] = []
    files = [
        path
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.suffix.lower() in _SUFFIXES
    ]
    for path in files[:_MAX_FILES]:
        try:
            raw = path.read_bytes()[:_MAX_FILE_BYTES].decode("utf-8", errors="replace")
        except OSError:
            continue
        for block in _SECTION_SPLIT.split(raw):
            text = block.strip()
            if len(text) < 20:
                continue
            sections.append(
                {"source": f"知识库包:{path.relative_to(root).as_posix()}", "text": text[:_MAX_CHUNK_CHARS]}
            )
    return sections


def _rank_sections(sections: list[dict[str, str]], query: str, top_k: int) -> list[dict[str, str]]:
    tokens = _query_tokens(query[:_MAX_QUERY_CHARS]) - _QUERY_STOPWORDS
    if not tokens or not sections:
        return []
    section_tokens = []
    heading_tokens = []
    for item in sections:
        text = item["text"]
        heading = text.splitlines()[0] if text else ""
        section_tokens.append(_query_tokens(text))
        heading_tokens.append(_query_tokens(heading))
    total = len(sections)
    idf: dict[str, float] = {}
    for token in tokens:
        df = sum(1 for bag in section_tokens if token in bag)
        if df:
            idf[token] = math.log(1.0 + total / (1.0 + df))
    scored: list[tuple[float, int]] = []
    for index, bag in enumerate(section_tokens):
        heading_bag = heading_tokens[index]
        score = 0.0
        for token, weight in idf.items():
            if token in heading_bag:
                score += weight * 4.0
            elif token in bag:
                score += weight
        if score > 0:
            length_norm = 1.0 + 0.003 * max(0, len(bag) - 40)
            scored.append((score / length_norm, index))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [sections[index] for _, index in scored[:top_k]]


def _format_context(sections: list[dict[str, str]]) -> str:
    if not sections:
        return ""
    lines = [
        "【知识库参考】",
        "以下片段来自本员工绑定的知识库（与题目相关的会计准则、财管公式、法规和答题规范）。"
        "请优先据此作答并核对计算；如片段与题干给定口径或现行准则不一致，以题干和现行准则为准。",
    ]
    chunks: list[str] = []
    used = 0
    for index, item in enumerate(sections, 1):
        block = f"[{index}] 来源：{item['source']}\n{item['text']}"
        if used + len(block) > _MAX_CONTEXT_CHARS:
            remaining = _MAX_CONTEXT_CHARS - used
            if remaining > 200:
                chunks.append(block[:remaining])
            break
        chunks.append(block)
        used += len(block)
    lines.extend(chunks)
    return "\n\n".join(lines)


def employee_knowledge_context(
    employee_id: str,
    manifest: dict[str, Any],
    query: str,
    runtime_context: dict[str, Any] | None = None,
) -> str:
    """Return bounded prompt context from bound datasets or bundled knowledge files."""
    text = str(query or "").strip()
    if not text:
        return ""
    settings = knowledge_settings(manifest)
    try:
        sections = _dataset_sections(
            settings["datasets"], text[:_MAX_QUERY_CHARS], runtime_context, settings["top_k"]
        )
    except RECOVERABLE_ERRORS:
        logger.debug("employee knowledge dataset recall unavailable", exc_info=True)
        sections = []
    if not sections:
        sections = _rank_sections(
            _pack_sections(employee_id, settings["pack_dir"]), text, settings["top_k"]
        )
    return _format_context(sections)


__all__ = ["employee_knowledge_context", "knowledge_settings"]
