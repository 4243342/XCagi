"""Malformed recall scores must not discard other authorized working memory."""

from types import SimpleNamespace

import pytest

from app.domain.neuro.cognition import working_memory as wm


@pytest.mark.parametrize(
    "bad_score",
    [None, [], {}, "invalid", True, False, float("nan"), float("inf"), -float("inf"), 10**400],
    ids=["null", "list", "object", "text", "true", "false", "nan", "inf", "neg-inf", "overflow"],
)
def test_bad_score_preserves_short_term_and_other_hits(monkeypatch, bad_score):
    memory = wm.WorkingMemory(session_id="s1", user_id="17")
    short = wm.MemoryItem(role="user", content="recent")
    monkeypatch.setattr(memory, "_recall_short_term", lambda: [short])
    hits = [
        {"content": "bad", "score": bad_score},
        {"content": "valid", "score": 0.75, "metadata": {"source": "approved"}},
    ]
    calls = []

    def query(user_id, text, *, top_k):
        calls.append((user_id, text, top_k))
        return {"hits": hits}

    monkeypatch.setattr(wm, "_long_term_recall_provider", lambda: SimpleNamespace(query=query))
    snapshot = memory.recall("question")
    assert calls == [("17", "question", 3)]
    assert snapshot.items[0] is short
    assert [item.content for item in snapshot.items] == ["recent", "valid"]
    assert snapshot.items[1].score == 0.75
    assert snapshot.items[1].metadata == {"source": "approved"}
    assert hits[0]["score"] is bad_score


@pytest.mark.parametrize(
    "score", [0, -0.5, 0.75, "0.25", 1], ids=["zero", "negative", "float", "numeric-text", "int"]
)
def test_finite_score_keeps_existing_contract(monkeypatch, score):
    memory = wm.WorkingMemory(user_id="17")
    monkeypatch.setattr(memory, "_recall_short_term", lambda: [])
    hits = [{"text": "valid", "score": score}, {"content": "default"}]
    monkeypatch.setattr(
        wm, "_long_term_recall_provider", lambda: SimpleNamespace(query=lambda *a, **k: {"hits": hits})
    )
    items = memory.recall("question").items
    assert [item.content for item in items] == ["valid", "default"]
    assert [item.score for item in items] == [float(score), 0.0]
