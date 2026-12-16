"""Real SQL proposal recovery; evaluator fakes below are not acceptance evidence."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application import replanning_evolution as evolution
from app.application.agent_runtime.instructions import REPLANNING_STRATEGY_PROMPT
from app.db.models.task_lifecycle import TaskLifecycleRecord
from app.infrastructure.neuro_learning import LearningStore, digest


def test_replanning_seed_reads_the_host_prompt_at_the_frozen_source_path():
    from retort_engine.evolution_optimizer import replanning_seed

    project = Path(__file__).resolve().parents[3]
    source_path = "xc/app/application/agent_runtime/instructions.py"
    expected = hashlib.sha256((project / source_path).read_bytes()).hexdigest()
    protocol = {
        "project": str(project),
        "frozen": {"source_sha": "a" * 40, "source_file_sha256": expected},
        "check": {"files": {source_path: expected}},
    }
    assert replanning_seed(protocol, source_sha="a" * 40) == {
        "replanning_strategy": REPLANNING_STRATEGY_PROMPT
    }
    with pytest.raises(ValueError, match="frozen independent check"):
        replanning_seed(protocol, source_sha="b" * 40)


@pytest.fixture
def configured(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from retort_engine import evolution_optimizer as optimizer
    from retort_engine.secure_artifacts import read_private_json

    monkeypatch.setenv("RETORT_ARTIFACT_MASTER_KEY", Fernet.generate_key().decode())
    engine = create_engine(f"sqlite:///{tmp_path / 'learning.sqlite3'}")
    TaskLifecycleRecord.__table__.create(engine)
    store = LearningStore(sessionmaker(engine))
    protocol = {
        "surface": "replanning_strategy",
        "frozen": {"scope_sha256": "a" * 64, "source_sha": "b" * 40},
        "frozen_sha256": "c" * 64,
        "evidence_dir": str(tmp_path / "evidence"),
        **{
            name: [{"event_id": digest(name), "source_evidence_sha256": digest(name + "source")}]
            for name in ("trainset", "valset", "holdout")
        },
    }
    monkeypatch.setattr(evolution, "_configured_protocol", lambda: ("operator-fixture", protocol))
    monkeypatch.setattr(evolution, "verify_replanning_protocol_sources", lambda _: None)
    monkeypatch.setattr(optimizer, "validate_replanning_protocol", lambda value, _: value["frozen"])
    monkeypatch.setattr(
        optimizer,
        "replanning_seed",
        lambda *a, **kw: {"replanning_strategy": REPLANNING_STRATEGY_PROMPT},
    )
    monkeypatch.setattr("app.build_identity.verified_source_sha", lambda: "b" * 40)
    calls = []

    def measure(path, *, seed, max_seconds):
        assert read_private_json(path, allow_legacy=False) == protocol
        assert seed == {"replanning_strategy": REPLANNING_STRATEGY_PROMPT}
        assert 0 < max_seconds <= 5
        calls.append(path)
        return {
            "status": "proposed",
            "automatically_applied": False,
            "production_acceptance": "BLOCKED",
            "candidate": {"replanning_strategy": "candidate fixture"},
            "source_patch": {
                "path": "xc/app/application/agent_runtime/instructions.py",
                "symbol": "REPLANNING_STRATEGY_PROMPT",
                "replacement": "candidate fixture",
            },
        }

    monkeypatch.setattr(optimizer, "optimize_protocol", measure)
    yield store, protocol, calls, optimizer
    engine.dispose()


def test_unconfigured_tick_is_cheap_and_never_claims_sql(monkeypatch):
    monkeypatch.delenv("MODSTORE_RETORT_RSI_PROTOCOL", raising=False)
    result = evolution.run_replanning_candidate_tick(store=object())
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "operator_replanning_protocol_unconfigured"


def test_candidate_is_durable_reviewable_and_idempotent_without_activation(configured):
    from retort_engine.secure_artifacts import read_private_json

    store, protocol, calls, _ = configured
    result = evolution.run_replanning_candidate_tick(store=store)
    assert result["stage"] == "candidate_for_review"
    assert result["status"] == "BLOCKED" and not result["automatically_applied"]
    current = store.state(protocol["frozen"]["scope_sha256"])
    assert current["replanning_evolution"]["candidate_id"] == result["candidate_id"]
    assert "active_policy" not in current
    repeated = evolution.run_replanning_candidate_tick(store=store)
    assert repeated["resumed"] is True and len(calls) == 1
    artifact = calls[0].with_name("candidate.json")
    assert read_private_json(artifact, allow_legacy=False) == result["result"]
    assert "candidate fixture" not in artifact.read_text()


def test_crash_or_timeout_is_not_replayed_by_scheduler_retry(configured, monkeypatch):
    store, protocol, calls, optimizer = configured

    def unknown(*args, **kwargs):
        calls.append("started")
        raise TimeoutError("fixture interrupted after worker start")

    monkeypatch.setattr(optimizer, "optimize_protocol", unknown)
    first = evolution.run_replanning_candidate_tick(store=store)
    assert first["stage"] == "interrupted_unknown"
    second = evolution.run_replanning_candidate_tick(store=store)
    assert second["candidate_id"] == first["candidate_id"] and calls == ["started"]
    protocol["frozen_sha256"] = digest("another protocol")
    third = evolution.run_replanning_candidate_tick(store=store)
    assert third["reason"] == "previous_attempt_requires_reconciliation"
    assert calls == ["started"]


def test_in_progress_crash_preserves_attempt_identity(configured):
    store, protocol, calls, _ = configured
    identity = digest(
        {
            "protocol": protocol,
            "seed": {"replanning_strategy": REPLANNING_STRATEGY_PROMPT},
        }
    )
    scope = protocol["frozen"]["scope_sha256"]
    token, state = store.claim(scope)
    state["replanning_evolution"] = {"candidate_id": identity, "stage": "running"}
    store.checkpoint(scope, token, state, release=True)
    result = evolution.run_replanning_candidate_tick(store=store)
    assert result["stage"] == "interrupted_unknown" and result["candidate_id"] == identity
    assert calls == []


@pytest.mark.parametrize("stage", ["running", "interrupted_unknown"])
def test_revoked_unresolved_attempt_still_blocks_different_template(configured, stage):
    from app.db.models.neuro_event_log import NeuroEventLog
    from app.neuro_bus.routing.learning_consumer import _refresh_state_sources

    store, protocol, calls, _ = configured
    with store.transaction() as db:
        NeuroEventLog.__table__.create(db.connection())
    scope = protocol["frozen"]["scope_sha256"]
    previous_id = digest("original unresolved attempt")
    token, state = store.claim(scope)
    state["replanning_evolution"] = {
        "candidate_id": previous_id,
        "stage": stage,
        "source_manifest": [{"event_id": digest("missing original evidence")}],
    }
    _refresh_state_sources(store, scope, state, revalidate_source=lambda _: False)
    store.checkpoint(scope, token, state, release=True)
    original = store.state(scope)["replanning_evolution"]
    assert original["stage"] == stage
    assert original["acceptance"] == "BLOCKED"
    assert original["lineage_status"] == "INVALID"

    result = evolution.run_replanning_candidate_tick(store=store)
    assert result["reason"] == "previous_attempt_requires_reconciliation"
    assert result["candidate_id"] == previous_id
    assert calls == []
    assert store.state(scope)["replanning_evolution"] == original


def test_source_revoked_during_measurement_cannot_enter_review(configured, monkeypatch):
    store, _, calls, _ = configured
    checks = []

    def source(_):
        checks.append(True)
        if len(checks) == 2:
            raise ValueError("source permission revoked")

    monkeypatch.setattr(evolution, "verify_replanning_protocol_sources", source)
    result = evolution.run_replanning_candidate_tick(store=store)
    assert len(calls) == 1 and result["stage"] == "interrupted_unknown"
    assert "result" not in result and not calls[0].with_name("candidate.json").exists()


@pytest.mark.parametrize(
    "raw",
    [
        b'{"surface":"other","surface":"replanning_strategy"}',
        b'{"surface":"replanning_strategy","surface":"replanning_strategy"}',
        b'{"surface":"replanning_strategy","frozen":{"scope":"a","scope":"b"}}',
        rb'{"surface":"replanning_strategy","frozen":{"scope":"a","\u0073cope":"b"}}',
        b'{"surface":"replanning_strategy","trainset":[{"id":"a","id":"b"}]}',
        b'{"surface":"other","x":NaN}',
        b'{"surface":"other","x":1e999}',
        b'{"surface":"replanning_strategy","x":Infinity}',
        b"[]",
        b"{",
        b'{"surface":"replanning_strategy","x":' + b"[" * 3000 + b"0" + b"]" * 3000 + b"}",
    ],
    ids=[
        "surface-conflict",
        "surface-repeat",
        "nested",
        "escaped",
        "array",
        "nan-other",
        "overflow-other",
        "infinity",
        "non-object",
        "truncated",
        "deep",
    ],
)
def test_invalid_operator_protocol_blocks_before_claim(tmp_path, monkeypatch, raw):
    path = tmp_path / "protocol.json"
    path.write_bytes(raw)
    monkeypatch.setenv("MODSTORE_RETORT_RSI_PROTOCOL", str(path))
    with pytest.raises(ValueError):
        evolution._configured_protocol()
    result = evolution.run_replanning_candidate_tick(store=object())
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "replanning_protocol_or_original_source_unavailable"
    assert not result["automatically_applied"]


@pytest.mark.parametrize("surface", ["replanning_strategy", "other"])
def test_valid_operator_protocol_preserves_identity(tmp_path, monkeypatch, surface):
    path = tmp_path / "protocol.json"
    payload = {"surface": surface, "frozen": {"scope": "正常", "count": 0}, "trainset": []}
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("MODSTORE_RETORT_RSI_PROTOCOL", str(path))
    expected = (digest(payload), payload) if surface == "replanning_strategy" else None
    assert evolution._configured_protocol() == expected


@pytest.mark.parametrize("change", ["append", "replace"])
def test_operator_protocol_growth_after_stat_is_rejected(tmp_path, monkeypatch, change):
    path = tmp_path / "protocol.json"
    raw = b'{"surface":"replanning_strategy"}'
    path.write_bytes(raw)
    monkeypatch.setenv("MODSTORE_RETORT_RSI_PROTOCOL", str(path))
    original_stat = Path.stat
    changed = False

    def stat_then_change(self, *args, **kwargs):
        nonlocal changed
        result = original_stat(self, *args, **kwargs)
        if self == path and not changed:
            changed = True
            padding = b" " * (2_000_001 - len(raw))
            if change == "append":
                with path.open("ab") as stream:
                    stream.write(padding)
            else:
                replacement = path.with_name("replacement.json")
                replacement.write_bytes(raw + padding)
                replacement.replace(path)
        return result

    monkeypatch.setattr(Path, "stat", stat_then_change)
    with pytest.raises(ValueError, match="bounded input size"):
        evolution._configured_protocol()
    assert changed and original_stat(path).st_size == 2_000_001

    path.write_bytes(raw)
    changed = False
    result = evolution.run_replanning_candidate_tick(store=object())
    assert changed and result["status"] == "BLOCKED"
    assert result["reason"] == "replanning_protocol_or_original_source_unavailable"
    assert not result["automatically_applied"]


@pytest.mark.parametrize("size", [1_999_999, 2_000_000, 2_000_001])
def test_operator_protocol_size_boundary(tmp_path, monkeypatch, size):
    path = tmp_path / "protocol.json"
    raw = b'{"surface":"replanning_strategy"}'
    path.write_bytes(raw + b" " * (size - len(raw)))
    monkeypatch.setenv("MODSTORE_RETORT_RSI_PROTOCOL", str(path))
    if size > 2_000_000:
        with pytest.raises(ValueError, match="bounded input size"):
            evolution._configured_protocol()
    else:
        payload = {"surface": "replanning_strategy"}
        assert evolution._configured_protocol() == (digest(payload), payload)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO required")
@pytest.mark.parametrize("mode", ["fifo", "replace_fifo"])
def test_operator_protocol_special_file_blocks_before_claim(tmp_path, mode):
    path = tmp_path / "protocol.json"
    if mode == "fifo":
        os.mkfifo(path)
    else:
        path.write_text("{}", encoding="utf-8")
    # Isolate the original potentially blocking open in a bounded subprocess.
    script = """
import os
import sys
from pathlib import Path
from app.application import replanning_evolution as evolution

path = Path(sys.argv[1])
os.environ["MODSTORE_RETORT_RSI_PROTOCOL"] = str(path)
if sys.argv[2] == "replace_fifo":
    original_stat = Path.stat
    def stat_then_replace(self, *args, **kwargs):
        result = original_stat(self, *args, **kwargs)
        if self == path:
            self.unlink()
            os.mkfifo(self)
        return result
    Path.stat = stat_then_replace

result = evolution.run_replanning_candidate_tick(store=object())
assert result["status"] == "BLOCKED", result
assert result["reason"] == "replanning_protocol_or_original_source_unavailable", result
assert result["error"] == "ValueError", result
assert not result["automatically_applied"], result
"""
    subprocess.run(
        [sys.executable, "-c", script, str(path), mode],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert path.is_fifo()
