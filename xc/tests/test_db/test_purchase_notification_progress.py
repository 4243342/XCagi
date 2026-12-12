"""Recovery must leave attempted sends alone while other receipts progress."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.purchase_recovery import reconcile_purchase_notifications
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.db.models.purchase import PurchaseInboundEvent
from app.domain.context.current_request import owned_tenant_scope
from app.domain.shared_services.purchase_event_delivery import stage_purchase_events


@pytest.mark.parametrize("phase", ["claim", "after_send"])
def test_locked_purchase_does_not_stall_recovery(isolated_business_engine, monkeypatch, phase):
    engine = isolated_business_engine
    sqlite = engine.dialect.name == "sqlite"
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE purchase_inbounds (id INTEGER PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO purchase_inbounds VALUES (1), (2)")
        PurchaseInboundEvent.__table__.create(db)
    factory = sessionmaker(bind=engine)
    with owned_tenant_scope(1), factory.begin() as db:
        for key in (1, 2):
            stage_purchase_events(db, SimpleNamespace(id=key), {}, None, None)
        ids = list(
            db.scalars(
                select(PurchaseInboundEvent.event_id).order_by(PurchaseInboundEvent.event_id)
            )
        )
    first, peer = ids
    sent = []
    cursor = {}
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)

    def states():
        with owned_tenant_scope(1), factory() as db:
            return [db.get(PurchaseInboundEvent, key).state for key in ids]

    def scan():
        with owned_tenant_scope(1):
            return reconcile_purchase_notifications(
                repository=repo, stopped=lambda: False, cursor=cursor
            )

    with ThreadPoolExecutor(max_workers=1) as worker, owned_tenant_scope(
        1
    ), factory.begin() as blocker:

        def lock():
            if sqlite:
                blocker.connection().exec_driver_sql("BEGIN IMMEDIATE")
            else:
                assert blocker.get(PurchaseInboundEvent, first, with_for_update=True)

        def publish(event, **kwargs):
            sent.append(event.metadata.event_id)
            if phase == "after_send" and sent == [first]:
                lock()
            return True

        bus = SimpleNamespace(is_running=True, publish=publish)
        monkeypatch.setattr("app.db.session.get_db", factory)
        monkeypatch.setattr("app.neuro_bus.bus.get_neuro_bus", lambda: bus)
        if phase == "claim":
            lock()
        assert worker.submit(scan).result(timeout=2) == (0 if sqlite else 1)
        expected = "pending" if phase == "claim" else "dispatching"
        assert states() == [expected, "pending" if sqlite else "queued"]
        assert sent == ([first] if phase == "after_send" else []) + ([] if sqlite else [peer])

    assert scan() == 0  # wrap the cursor
    assert scan() == int(sqlite) + int(phase == "claim")
    assert scan() == 0
    assert sorted(sent) == ids
    assert states() == ["queued" if phase == "claim" else "dispatching", "queued"]


@pytest.mark.parametrize("budget", [12, 800])
def test_notification_timeout_is_local(isolated_business_engine, monkeypatch, budget):
    from app.application.agent_orchestrator.purchase_recovery import _notification_write

    engine = isolated_business_engine
    sqlite = engine.dialect.name == "sqlite"
    with engine.connect() as connection:
        if sqlite:
            connection.exec_driver_sql("CREATE TABLE purchase_inbounds (id INTEGER PRIMARY KEY)")
            PurchaseInboundEvent.__table__.create(connection)
            connection.exec_driver_sql(f"PRAGMA busy_timeout={budget}")
            check = "PRAGMA busy_timeout"
        else:
            connection.exec_driver_sql(f"SET lock_timeout = '{budget}ms'")
            check = "SELECT setting FROM pg_settings WHERE name = 'lock_timeout'"
        connection.commit()
        monkeypatch.setattr("app.db.session.get_db", sessionmaker(bind=connection))
        for commit in (True, False):
            with _notification_write() as db:
                # SQLite restores its setting as soon as it has the writer.
                expected = budget if sqlite else min(50, budget)
                assert int(connection.exec_driver_sql(check).scalar_one()) == expected
                if commit:
                    db.commit()
                else:
                    db.rollback()
            assert int(connection.exec_driver_sql(check).scalar_one()) == budget
            connection.rollback()
