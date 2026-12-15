from __future__ import annotations

from datetime import datetime, timedelta, timezone

import modstore_server.models as models
from modstore_server.admin_employee_autonomy_api import get_execution_coverage
from modstore_server.duty_workforce_contracts import workforce_contract_map


def test_execution_coverage_counts_only_fresh_successful_roster_receipts(
    tmp_path, monkeypatch
) -> None:
    models._engine = None
    models._SessionFactory = None
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "coverage.sqlite"))
    monkeypatch.setenv("MODSTORE_EMPLOYEE_BENCH_PROVIDER", "minimax")
    monkeypatch.setenv("MODSTORE_EMPLOYEE_BENCH_MODEL", "MiniMax-M2.7")
    monkeypatch.setenv("MINIMAX_API_KEY", "sk-test")
    models.init_db()
    sf = models.get_session_factory()
    with sf() as session:
        admin = models.User(
            username="coverage-admin",
            password_hash="x",
            email="coverage@example.com",
            is_admin=True,
        )
        session.add(admin)
        session.commit()
        session.refresh(admin)
        now = datetime.now(timezone.utc)
        session.add_all(
            [
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="test-qa-runner",
                    task="[duty-burn-in:run-1:test-qa-runner]",
                    status="success",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="quality-validator",
                    task="[duty-burn-in:run-1:quality-validator]",
                    status="success",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="payment-billing-reconciler",
                    task="reconcile production billing",
                    status="success",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="dbops-engineer",
                    task="retired employee production work",
                    status="completed",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="daily-orchestrator",
                    task="fresh failure",
                    status="handler_failed",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="intake-dispatcher",
                    task="expired production work",
                    status="completed",
                    created_at=now - timedelta(days=31),
                ),
                models.EmployeeExecutionMetric(
                    user_id=admin.id,
                    employee_id="not-in-duty-roster",
                    task="irrelevant success",
                    status="success",
                    created_at=now,
                ),
            ]
        )
        # Default-success metrics without a task cannot prove work. A padded
        # burn-in marker must stay out of the production count on both SQL dialects.
        session.add_all(
            models.EmployeeExecutionMetric(
                user_id=admin.id,
                employee_id="daily-orchestrator",
                task=label,
                status="success",
                created_at=now,
            )
            for label in ("", "  ", "\t\n")
        )
        session.add(
            models.EmployeeExecutionMetric(
                user_id=admin.id,
                employee_id="test-qa-runner",
                task=" \t[DUTY-BURN-IN:run-2:test-qa-runner]",
                status="success",
                created_at=now,
            )
        )
        # A clock-ahead success must neither prove a role nor mask its latest valid receipt.
        future = now + timedelta(days=1)
        session.add_all(
            models.EmployeeExecutionMetric(
                user_id=admin.id,
                employee_id=employee_id,
                task="future production duty",
                status="completed",
                created_at=future,
            )
            for employee_id in workforce_contract_map()
        )
        session.add(
            models.EmployeeExecutionMetric(
                user_id=admin.id,
                employee_id="test-qa-runner",
                task="[duty-burn-in:future:test-qa-runner]",
                status="success",
                created_at=future,
            )
        )
        session.commit()
        admin_id = int(admin.id)

    with sf() as session:
        admin = session.get(models.User, admin_id)
        result = get_execution_coverage(
            window_hours=24,
            production_window_hours=720,
            _admin_user=admin,
        )

    planned = set(workforce_contract_map())
    assert len(planned) == 12
    assert {"quality-validator", "dbops-engineer"}.isdisjoint(planned)
    assert result["planned_employee_ids"] == result["assigned_employee_ids"] == sorted(planned)
    assert result["proven_count"] == 2
    assert result["employee_ids"] == ["payment-billing-reconciler", "test-qa-runner"]
    assert result["burn_in_proven_count"] == 1
    assert result["burn_in_employee_ids"] == ["test-qa-runner"]
    assert result["production_proven_count"] == 1
    assert result["production_employee_ids"] == ["payment-billing-reconciler"]
    for key in ("receipts", "burn_in_receipts", "production_receipts"):
        assert {row["latest_success_at"] for row in result[key]} == {
            now.replace(tzinfo=None).isoformat()
        }
    assert result["unproven_employee_ids"] == sorted(
        planned - {"payment-billing-reconciler", "test-qa-runner"}
    )
    assert result["burn_in_unproven_employee_ids"] == sorted(planned - {"test-qa-runner"})
    assert result["production_unproven_employee_ids"] == sorted(
        planned - {"payment-billing-reconciler"}
    )
    assert result["assigned_count"] == result["planned_count"] == 12
    assert result["assignment_required_count"] == 12
    assert "proof_required_count" not in result and "production_proof_required_count" not in result
    assert result["assignment_ratio"] == 1.0
    assert result["proof_ratio"] == round(2 / 12, 4)
    assert result["burn_in_proof_ratio"] == round(1 / 12, 4)
    assert result["production_proof_ratio"] == round(1 / 12, 4)
    assert result["shell_count"] == 0
    assert result["shell_employee_ids"] == []
    assert result["invalid_handler_count"] == 0
    assert result["invalid_handler_employee_ids"] == []
    assert result["workforce_ready"] is True
    assert result["production_workforce_ready"] is True
    assert result["platform_llm"] == {
        "configured": True,
        "provider": "minimax",
        "model": "MiniMax-M2.7",
    }
    models._engine = None
    models._SessionFactory = None


def test_postgres_separates_blank_burn_in_and_production_metrics(monkeypatch):
    import os

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from modstore_server import employee_execution_coverage as coverage

    url = os.environ.get("MODSTORE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set MODSTORE_TEST_POSTGRES_URL for isolated PostgreSQL acceptance")
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            assert connection.dialect.name == "postgresql"
            connection.exec_driver_sql(
                "CREATE TEMP TABLE employee_execution_metrics "
                "(employee_id text, task text, status text, created_at timestamp) ON COMMIT DROP"
            )
            connection.exec_driver_sql(
                "INSERT INTO employee_execution_metrics VALUES "
                "(%s, %s, 'success', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')",
                [
                    ("blank", None),
                    ("blank", " \t\n"),
                    ("burn", " \t[DUTY-BURN-IN:run:burn]"),
                    ("live", "scheduled duty"),
                ],
            )
            factory = sessionmaker(bind=connection)
            monkeypatch.setattr(coverage, "get_session_factory", lambda: factory)
            result = coverage.build_execution_coverage(
                planned={"blank", "burn", "live"},
                assignment={},
                window_hours=24,
                production_window_hours=720,
            )
            assert result["employee_ids"] == ["burn", "live"]
            assert result["burn_in_employee_ids"] == ["burn"]
            assert result["production_employee_ids"] == ["live"]
    finally:
        engine.dispose()
