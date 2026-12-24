"""The user-visible part of a new Office draft, frozen in the original action."""

from __future__ import annotations

import re
from typing import Any

OFFICE_ACTION = ("generate_office_document", "execute")
DRAFT = "draft_publication"
VERSION_SCHEMA = {
    "type": "object",
    "required": ["run_id", "artifact_id", "sha256"],
    "additionalProperties": False,
    "properties": {
        "run_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,160}$"},
        "artifact_id": {"type": "string", "pattern": "^docx_[0-9a-f]{32}$"},
        "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    },
}
DRAFT_SCHEMA = {
    "type": "object",
    "description": "把本轮已撰写的用户可见 Word 文稿作为待验收草稿发布。只提供给用户的正文；修订须引用原对话中用户反馈所选的版本。",
    "required": ["title", "paragraphs", "previous_version"],
    "additionalProperties": False,
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 80},
        "paragraphs": {
            "type": "array",
            "minItems": 1,
            "maxItems": 32,
            "items": {"type": "string", "minLength": 1, "maxLength": 2000},
        },
        "previous_version": {"anyOf": [{"type": "null"}, VERSION_SCHEMA]},
    },
}


def draft_proposal(params: dict) -> dict:
    draft = params.get(DRAFT)
    if (
        set(params) - {DRAFT, "user_request", "output_format"}
        or params.get("output_format", "docx") != "docx"
        or not isinstance(draft, dict)
        or set(draft) != {"title", "paragraphs", "previous_version"}
    ):
        raise ValueError("草稿须使用独立的 Word 正文和版本参数")
    title, paragraphs, previous = (
        draft[key] for key in ("title", "paragraphs", "previous_version")
    )
    if (
        not isinstance(title, str)
        or not 1 <= len(title) <= 80
        or not isinstance(paragraphs, list)
        or not 1 <= len(paragraphs) <= 32
        or any(not isinstance(p, str) or not 1 <= len(p) <= 2000 for p in paragraphs)
        or sum(map(len, paragraphs)) > 8000
        or any(
            not s.strip()
            or s != s.strip()
            or re.search(
                r"[\x00-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069\ufffe\uffff]", s
            )
            for s in (title, *paragraphs)
        )
    ):
        raise ValueError("草稿标题或段落无效")
    if previous is not None and (
        not isinstance(previous, dict)
        or set(previous) != set(VERSION_SCHEMA["properties"])
        or any(
            not isinstance(previous[k], str)
            or not re.fullmatch(schema["pattern"], previous[k])
            for k, schema in VERSION_SCHEMA["properties"].items()
        )
        or previous["artifact_id"] != "docx_" + previous["sha256"][:32]
    ):
        raise ValueError("草稿前版引用无效")
    return draft


def draft_preview(params: dict) -> str:
    draft = draft_proposal(params)
    previous = draft["previous_version"]
    origin = (
        f"修订原草稿 {previous['run_id']}/{previous['artifact_id']}（前版 SHA-256 {previous['sha256']}）"
        if previous
        else "发布新草稿"
    )
    return "\n".join([origin, draft["title"], *draft["paragraphs"]])


def draft_action(row: dict[str, Any]) -> bool:
    return (
        (row.get("tool_id"), row.get("action")) == OFFICE_ACTION
        and DRAFT in (row.get("params") or {})
        and isinstance(row.get("draft_scope"), dict)
    )


def content_digest(draft: dict) -> str:
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    return canonical_digest([draft["title"], *draft["paragraphs"]])


def verify_document_content(content, proposal):
    from io import BytesIO

    from docx import Document

    document = Document(BytesIO(content))
    return not document.tables and [p.text for p in document.paragraphs] == [
        proposal["title"],
        *proposal["paragraphs"],
    ]
