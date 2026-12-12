"""Recovery of committed file observations never admits employee work."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.application.local_file_access import indexer
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_host_db
from app.infrastructure.enterprise_cognition_events import _finalize_file_observation
from app.utils.time import utc_now_naive


@pytest.fixture
def isolated_log(tmp_path, monkeypatch):
    from app import db

    postgres = db.engine.dialect.name == "postgresql"
    schema = f"file_recovery_{uuid4().hex}" if postgres else None
    if postgres:
        engine = sa.create_engine(
            db.engine.url,
            connect_args={"options": "-c lock_timeout=1000"},
            execution_options={"schema_translate_map": {None: schema}},
        )
        with engine.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
    else:
        engine = sa.create_engine(f"sqlite:///{tmp_path / 'receipts.sqlite'}")
    try:
        NeuroEventLog.__table__.create(engine)
        monkeypatch.setattr(db, "HostSessionLocal", sessionmaker(engine))
        yield engine
    finally:
        if schema:
            with engine.begin() as connection:
                NeuroEventLog.__table__.drop(connection)
                connection.execute(sa.schema.DropSchema(schema))
        engine.dispose()


def _add(payload=None):
    with get_host_db() as db:
        row = NeuroEventLog(
            created_at=utc_now_naive(),
            event_type=indexer.FILE_EVENT,
            source="local_file_index",
            side_effect="observation_pending",
            payload=json.dumps(
                {
                    "owner_user_id": 7,
                    "tenant_id": 1,
                    "mod_id": "local-files",
                    "entity_id": 11,
                    "sha256": "a" * 64,
                    "grant_id": 13,
                    "status": "indexed",
                }
            ),
        )
        db.add(row)
        db.flush()
        _finalize_file_observation(row)
        if payload is not None:
            row.payload = payload
        return row.id, row.payload


def _state(identity):
    with get_host_db() as db:
        row = db.get(NeuroEventLog, identity)
        return row.side_effect, row.payload


@pytest.mark.parametrize(
    "broken", ["{", "null", "[]", "{}", "[" * 2000 + "]" * 2000, '{"observation":{"sequence":999}}']
)
def test_invalid_original_does_not_block_the_next_batch(isolated_log, broken):
    invalid, _ = _add(broken)
    valid, saved = _add()
    event = SimpleNamespace(event_type=indexer.FILE_EVENT, payload={"event_log_id": invalid})
    assert not indexer.consume_file_observation(event)
    assert indexer.reconcile_file_observations(limit=1) == 0
    assert _state(invalid) == ("observation_invalid", broken)
    assert indexer.reconcile_file_observations(limit=1) == 1
    assert _state(valid) == ("observation_consumed", saved)
    assert indexer.reconcile_file_observations() == 0


def test_invalid_original_does_not_roll_back_healthy_neighbors(isolated_log):
    first, before = _add()
    invalid, _ = _add("{")
    last, after = _add()
    assert indexer.reconcile_file_observations() == 2
    assert _state(first) == ("observation_consumed", before)
    assert _state(last) == ("observation_consumed", after)
    assert _state(invalid) == ("observation_invalid", "{")


def test_file_receipt_ownership_and_duplicate_delivery(isolated_log):
    first, before = _add()
    second, after = _add()
    event = SimpleNamespace(
        event_type=indexer.FILE_EVENT, payload={**json.loads(before), "event_log_id": first}
    )
    if isolated_log.dialect.name == "postgresql":
        with isolated_log.begin() as conn:
            conn.execute(
                sa.select(NeuroEventLog.id).where(NeuroEventLog.id == first).with_for_update()
            )
            assert not indexer.consume_file_observation(event)
            assert indexer.reconcile_file_observations(limit=1) == 1
            assert _state(first) == ("observation_pending", before)
            assert _state(second) == ("observation_consumed", after)
    else:
        event.payload["tenant_id"] = 99
        assert not indexer.consume_file_observation(event)
        assert _state(first) == ("observation_pending", before)
        event.payload["tenant_id"] = 1
    assert indexer.consume_file_observation(event)
    assert not indexer.consume_file_observation(event)
    assert _state(first) == ("observation_consumed", before)
