"""Derived retrieval context must come from current authorized chunk text."""

from types import SimpleNamespace

import pytest

from app.application.dataset_rag.retrieval import _attach_query_contexts

_DERIVED = {
    "context": "unverified amount 900",
    "context_mode": "window",
    "sheet_context": "unverified sheet",
    "table_context": "unverified table",
}


def _chunk(text, *, index=0, start=0, document="doc", **metadata):
    return SimpleNamespace(
        text=text,
        chunk_index=index,
        char_start=start,
        char_end=start + len(text),
        metadata={
            "tenant_id": "t1",
            "document_id": document,
            "document_version": 1,
            **metadata,
        },
    )


def _project(chunk, scope, *, anchors=False, window=0, section=False):
    row = {
        "text": chunk.text,
        "char_start": chunk.char_start,
        "metadata": dict(chunk.metadata),
    }
    _attach_query_contexts(
        [row],
        [chunk],
        scope,
        query_text=None,
        anchors_only=anchors,
        context_window=window,
        expand_section=section,
    )
    return row["metadata"]


@pytest.mark.parametrize(
    ("anchors", "window", "section"),
    [(False, 0, False), (False, 1, False), (False, 0, True), (True, 1, True)],
)
def test_single_chunk_cannot_publish_persisted_context(anchors, window, section):
    chunk = _chunk("verified amount 100", label="policy", **_DERIVED)
    original = dict(chunk.metadata)
    meta = _project(chunk, [chunk], anchors=anchors, window=window, section=section)
    assert not _DERIVED.keys() & meta.keys()
    assert meta["label"] == "policy"
    assert chunk.metadata == original


def test_window_is_rebuilt_from_authorized_neighbor_only():
    anchor = _chunk("verified amount 100", **_DERIVED)
    neighbor = _chunk("authorized terms", index=1, start=100)
    other = _chunk("different document", index=2, start=200, document="other")
    meta = _project(anchor, [anchor, neighbor, other], window=1)
    assert meta["context"] == "verified amount 100\nauthorized terms"
    assert meta["context_mode"] == "window"
    assert "sheet_context" not in meta and "table_context" not in meta
    assert anchor.metadata["context"] == _DERIVED["context"]


def test_removed_neighbor_cannot_leave_stale_context():
    anchor = _chunk("verified amount 100", **_DERIVED)
    other = _chunk("different document", index=1, start=100, document="other")
    meta = _project(anchor, [anchor, other], window=1)
    assert not _DERIVED.keys() & meta.keys()


def test_plain_metadata_is_preserved():
    anchor = _chunk("verified amount 100", label="policy")
    assert _project(anchor, [anchor], window=1) == anchor.metadata
