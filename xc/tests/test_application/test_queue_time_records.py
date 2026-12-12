"""The original active lease observation must be finite and nonnegative."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.domain.task_lifecycle.queue_time_records import InvalidQueueTimeRecord, queue_activity


def _read_observation(value, *, finished=False):
    segment = {
        "lease_run_id": "run",
        "lease_owner": "worker",
        "execution_count": 1,
        "observed_at": value,
    }
    if finished:
        segment["finished_at"] = 200.0
    payload = json.dumps({"execution": {"active_time": {"segments": [segment]}}})
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE records (payload TEXT)")
        db.execute("INSERT INTO records VALUES (?)", (payload,))
        saved = db.execute("SELECT payload FROM records").fetchone()[0]
    assert saved == payload
    return SimpleNamespace(metadata=json.loads(saved)), saved


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), -1, True, "1", 10**400])
def test_invalid_active_observation_is_rejected_without_mutation(value):
    run, original = _read_observation(value)
    with pytest.raises(InvalidQueueTimeRecord):
        queue_activity(run)
    assert json.dumps(run.metadata) == original


@pytest.mark.parametrize("value", [0, 123, 123.25])
def test_valid_active_observation_is_preserved(value):
    run, original = _read_observation(value)
    assert queue_activity(run)["segments"][0]["observed_at"] == value
    assert json.dumps(run.metadata) == original


def test_finished_historical_observation_is_not_rewritten():
    run, original = _read_observation(float("nan"), finished=True)
    assert queue_activity(run)["segments"][0]["finished_at"] == 200.0
    assert json.dumps(run.metadata) == original
