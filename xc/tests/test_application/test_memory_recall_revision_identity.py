"""Governed memory recall requires exact integer projection revisions."""

from types import SimpleNamespace

import pytest

from app.application.user_memory import retrieve

OWNER = "personal-memory:v1:recall-revision"


def _record(name, revision=1):
    return {
        "memory_id": name,
        "memory_type": "preference",
        "revision": revision,
        "status": "active",
        "eligible_for_planner": True,
        "source_policy": "trusted_pending",
        "source": "user_explicit",
        "key": name,
        "value": {"statement": f"authority:{name}"},
        "evidence": [{"source": "user_explicit"}],
    }


def _hit(name, revision, owner=OWNER):
    return {
        "content": "stale projection",
        "score": 1.0,
        "metadata": {
            "source_memory_id": name,
            "source_owner_id": owner,
            "source_revision": revision,
        },
    }


@pytest.mark.parametrize(
    "revision",
    [
        True,
        False,
        1.0,
        1.9,
        "1",
        "01",
        float("inf"),
        -float("inf"),
        float("nan"),
        None,
        [],
        {},
        0,
        -1,
        2,
    ],
    ids=[
        "true",
        "false",
        "float",
        "fraction",
        "text",
        "padded",
        "inf",
        "neg-inf",
        "nan",
        "null",
        "list",
        "object",
        "zero",
        "negative",
        "stale",
    ],
)
def test_invalid_revision_does_not_hide_valid_hit(revision):
    records = [_record("bad"), _record("valid", 2)]
    authority = SimpleNamespace(list_memories=lambda owner, **kwargs: records)
    bad = _hit("bad", revision)
    good = _hit("valid", 2)
    hits = retrieve.filter_recalled_memories(OWNER, [bad, good], memory_service=authority)
    assert [hit["content"] for hit in hits] == ["authority:valid"]
    assert hits[0]["metadata"]["source_revision"] == 2
    assert bad["metadata"]["source_revision"] is revision
    assert good["content"] == "stale projection"


def test_matching_revision_preserves_owner_and_authority_fences():
    records = [_record("valid"), _record("newer", 2)]
    authority = SimpleNamespace(list_memories=lambda owner, **kwargs: records)
    hits = retrieve.filter_recalled_memories(
        OWNER,
        [_hit("valid", 1), _hit("valid", 1, "other"), _hit("newer", 1), _hit("missing", 1)],
        memory_service=authority,
    )
    assert [hit["content"] for hit in hits] == ["authority:valid"]
    assert hits[0]["metadata"]["source_revision"] == 1


@pytest.mark.parametrize("position", [0, 1], ids=["origin", "target"])
@pytest.mark.parametrize(
    "revision",
    [True, False, 1.0, 2.0, "1", "2", None, [], {}, 0, -1, float("inf"), float("nan")],
)
def test_relation_path_revision_must_be_exact_integer(position, revision):
    records = [_record("origin"), _record("target", 2), _record("valid", 3)]
    authority = SimpleNamespace(list_memories=lambda owner, **kwargs: records)
    related = _hit("target", 2)
    path = [
        {"memory_id": "origin", "scope": "owner", "revision": 1},
        {"memory_id": "target", "scope": "owner", "revision": 2},
    ]
    path[position]["revision"] = revision
    related["metadata"]["relation_path"] = path
    direct = _hit("valid", 3)

    hits = retrieve.filter_recalled_memories(OWNER, [related, direct], memory_service=authority)

    assert [hit["content"] for hit in hits] == ["authority:valid"]
    assert path[position]["revision"] is revision
    assert all("statement" not in step for step in path)
    assert direct["content"] == "stale projection"
    assert [row["revision"] for row in records] == [1, 2, 3]


def test_exact_relation_path_revisions_keep_authoritative_statements():
    records = [_record("origin"), _record("target", 2)]
    authority = SimpleNamespace(list_memories=lambda owner, **kwargs: records)
    related = _hit("target", 2)
    path = [
        {"memory_id": "origin", "scope": "owner", "revision": 1},
        {"memory_id": "target", "scope": "owner", "revision": 2},
    ]
    related["metadata"]["relation_path"] = path

    hits = retrieve.filter_recalled_memories(OWNER, [related], memory_service=authority)

    assert [hit["content"] for hit in hits] == ["authority:target"]
    assert [step["statement"] for step in hits[0]["metadata"]["relation_path"]] == [
        "authority:origin",
        "authority:target",
    ]
    assert all("statement" not in step for step in path)
