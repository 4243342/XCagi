from __future__ import annotations

from datetime import datetime, timezone

import pytest

import modstore_server.models as models


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    models._engine = None
    models._SessionFactory = None
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "employee_loop.sqlite"))
    monkeypatch.setenv("MODSTORE_HEALTH_SCAN_ENABLED", "1")
    models.init_db()
    yield
    models._engine = None
    models._SessionFactory = None


def _add_user(session) -> int:
    user = models.User(
        username="loop_admin",
        password_hash="x",
        email="loop@example.com",
        is_admin=True,
    )
    session.add(user)
    session.commit()
    return int(user.id)


def test_handler_failure_detail_preserves_para_error_for_classification():
    from modstore_server.employee_executor import _handler_failure_detail
    from modstore_server.llm_failure_classifier import (
        FAILURE_KIND_TRANSIENT,
        classify_failure_kind,
    )

    error = _handler_failure_detail(
        {
            "outputs": [
                {
                    "handler": "para_delegate",
                    "ok": False,
                    "status": "para_api_failed_outboxed",
                    "source": "para_api",
                    "error": "Para API 调用失败，已写入 outbox",
                }
            ]
        }
    )

    assert "para_delegate" in error
    assert "para_api_failed_outboxed" in error
    assert classify_failure_kind(error) == FAILURE_KIND_TRANSIENT


def test_vibe_employee_does_not_force_para_when_delegate_unconfigured(monkeypatch):
    from modstore_server.employee_executor import _actions_real

    monkeypatch.delenv("MODSTORE_PARA_API_BASE", raising=False)
    monkeypatch.delenv("MODSTORE_PARA_DELEGATE_WEBHOOK", raising=False)
    monkeypatch.delenv("MODSTORE_PARA_DELEGATE_ENABLED", raising=False)

    out = _actions_real(
        {"handlers": ["llm_md"]},
        {"reasoning": "已完成分析", "input": {}},
        "Incident team role=fix. Event=on_error.",
        "vibe-coding-maintainer",
        user_id=0,
    )

    assert out["handlers"] == ["llm_md"]
    assert out["outputs"] == [{"handler": "llm_md", "output": "已完成分析"}]


@pytest.mark.parametrize("role", ["scout", "fix", "verify"])
def test_incident_team_tasks_preserve_redacted_log_evidence(role):
    from modstore_server.incident_team_orchestrator import _task_for_role

    error = "[error] connect() failed (111: Connection refused) while connecting to upstream"
    task = _task_for_role(
        event_type="on_error",
        payload={
            "summary": "nginx error.log 出现新增严重错误",
            "path": "/var/log/nginx/error.log",
            "snippet": error + " token=synthetic-secret-value\n" + "x" * 10000,
            "raw_payload": {"password": "must-never-appear"},
        },
        role=role,
        scout_result={"ok": True, "result": {"raw": "SCOUT_RESULT"}},
        fix_result={"ok": False, "error": "handler_failed"},
    )

    assert "回复必须说人话" in task
    assert "不要直接倾倒 JSON" in task
    assert ("用 PASS/FAIL 开头" in task) == (role == "verify")
    assert "Incident team role=" not in task
    assert error in task
    assert "/var/log/nginx/error.log" in task
    assert "synthetic-secret-value" not in task
    assert "must-never-appear" not in task
    assert "x" * 2001 not in task


def test_health_scan_excludes_infra_and_lifecycle_failures(fresh_db, monkeypatch):
    from modstore_server.employee_health_scan import run_health_scan
    from modstore_server.llm_failure_classifier import FAILURE_KIND_TRANSIENT

    monkeypatch.setattr(
        "modstore_server.employee_health_scan._record_runtime_policy",
        lambda **_kw: None,
    )
    monkeypatch.setattr("modstore_server.employee_health_scan._notify_admins", lambda *a, **k: None)

    sf = models.get_session_factory()
    now = datetime.now(timezone.utc)
    with sf() as session:
        uid = _add_user(session)
        session.add_all(
            [
                models.EmployeeExecutionMetric(
                    user_id=uid,
                    employee_id="para-worker",
                    task="Incident team role=fix. Event=on_error.",
                    status="handler_failed",
                    error="handler para_delegate failed status=para_api_failed_outboxed",
                    failure_kind=FAILURE_KIND_TRANSIENT,
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=uid,
                    employee_id="lifecycle-worker",
                    task="Incident team role=verify. Event=employee.evolution.suggested.",
                    status="handler_failed",
                    error="one or more handlers returned ok=False",
                    failure_kind="prompt",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=uid,
                    employee_id="vibe-coding-maintainer",
                    task="Incident team role=fix. Event=on_error.",
                    status="handler_failed",
                    error="one or more handlers returned ok=False",
                    failure_kind="prompt",
                    created_at=now,
                ),
                models.EmployeeExecutionMetric(
                    user_id=uid,
                    employee_id="real-worker",
                    task="Incident team role=verify. Event=on_error.",
                    status="handler_failed",
                    error="tool call returned invalid json",
                    failure_kind="prompt",
                    created_at=now,
                ),
            ]
        )
        session.commit()

    monkeypatch.setattr(
        "modstore_server.employee_health_scan._deactivate_catalog_employee",
        lambda _employee_id: True,
    )
    out = run_health_scan(lookback_hours=24, warn_threshold=1, deactivate_threshold=2, notify=False)

    assert len(out["warned"]) == 1
    assert out["warned"][0]["employee_id"] == "real-worker"
    assert out["warned"][0]["fail_count"] == 1
    assert out["warned"][0]["last_failure_at"]
    assert out["deactivated"] == []


def test_health_scan_evolution_records_are_cooled_down(fresh_db, monkeypatch):
    from modstore_server.employee_health_scan import run_health_scan

    monkeypatch.setattr(
        "modstore_server.employee_health_scan._record_runtime_policy",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "modstore_server.employee_health_scan._deactivate_catalog_employee",
        lambda _employee_id: True,
    )

    sf = models.get_session_factory()
    now = datetime.now(timezone.utc)
    with sf() as session:
        uid = _add_user(session)
        session.add_all(
            [
                models.EmployeeExecutionMetric(
                    user_id=uid,
                    employee_id="real-worker",
                    task="Incident team role=fix. Event=on_error.",
                    status="handler_failed",
                    error="tool call returned invalid json",
                    failure_kind="prompt",
                    created_at=now,
                )
                for _ in range(3)
            ]
        )
        session.commit()

    out1 = run_health_scan(
        lookback_hours=24, warn_threshold=1, deactivate_threshold=2, notify=False
    )
    out2 = run_health_scan(
        lookback_hours=24, warn_threshold=1, deactivate_threshold=2, notify=False
    )
    assert out1["deactivated"][0]["employee_id"] == "real-worker"
    assert out2["deactivated"][0]["employee_id"] == "real-worker"

    with sf() as session:
        records = session.query(models.EmployeeEvolutionRecord).all()
    assert len(records) == 1
    assert records[0].employee_id == "real-worker"
    assert records[0].triggered_by == "employee_health_scan"


def test_health_scan_notifications_are_deduplicated_per_admin_and_title(fresh_db):
    from modstore_server.employee_health_scan import _notify_admins

    sf = models.get_session_factory()
    with sf() as session:
        _add_user(session)

    payload = {
        "event": "employee_health.warning",
        "employee_id": "real-worker",
        "fail_count": 3,
    }
    _notify_admins(
        "AI 员工失败预警：real-worker",
        "员工 real-worker 最近执行失败 3 次。",
        kind="warning",
        payload=payload,
    )
    _notify_admins(
        "AI 员工失败预警：real-worker",
        "员工 real-worker 最近执行失败 4 次。",
        kind="warning",
        payload={**payload, "fail_count": 4},
    )

    with sf() as session:
        rows = session.query(models.Notification).all()
    assert len(rows) == 1
    assert rows[0].title == "AI 员工失败预警：real-worker"


def test_llm_catalog_merge_accepts_dict_entries(monkeypatch):
    from modstore_server import llm_catalog

    monkeypatch.setattr(
        llm_catalog,
        "_load_fallback",
        lambda: {"openai": [{"id": "gpt-4.1"}, {"name": "gpt-4o"}, "gpt-4.1"]},
    )

    assert llm_catalog._merge_fallback("openai", [{"id": "gpt-5"}, "gpt-4o"]) == [
        "gpt-4.1",
        "gpt-4o",
        "gpt-5",
    ]


def test_health_deactivate_only_affects_public_listings(fresh_db):
    from modstore_server.employee_health_scan import _deactivate_catalog_employee

    sf = models.get_session_factory()
    with sf() as session:
        uid = _add_user(session)
        session.add_all(
            [
                models.CatalogItem(
                    pkg_id="draft-worker",
                    name="草稿员工",
                    version="1.0.0",
                    price=0,
                    artifact="employee_pack",
                    is_public=False,
                    compliance_status="draft",
                    author_id=uid,
                ),
                models.CatalogItem(
                    pkg_id="public-worker",
                    name="在售员工",
                    version="1.0.0",
                    price=0,
                    artifact="employee_pack",
                    is_public=True,
                    compliance_status="approved",
                    author_id=uid,
                ),
            ]
        )
        session.commit()

    assert _deactivate_catalog_employee("draft-worker") is False
    assert _deactivate_catalog_employee("public-worker") is True

    with sf() as session:
        draft = session.query(models.CatalogItem).filter_by(pkg_id="draft-worker").first()
        pub = session.query(models.CatalogItem).filter_by(pkg_id="public-worker").first()
        assert draft.compliance_status == "draft" and draft.is_public is False
        assert pub.compliance_status == "delisted" and pub.is_public is False


def test_draft_commerce_allows_delisted_but_listing_blocks(fresh_db):
    from fastapi import HTTPException

    from modstore_server.workbench.catalog import employee_commerce

    sf = models.get_session_factory()
    with sf() as session:
        uid = _add_user(session)
        session.add(
            models.CatalogItem(
                pkg_id="delisted-draft",
                name="下架员工",
                version="1.0.0",
                price=0,
                artifact="employee_pack",
                is_public=False,
                compliance_status="delisted",
                author_id=uid,
            )
        )
        session.commit()
        user = session.get(models.User, uid)

        info = employee_commerce(session, "delisted-draft", user, allow_restricted=True)
        assert info == {"mode": "free", "price": 0.0}

        with pytest.raises(HTTPException) as exc:
            employee_commerce(session, "delisted-draft", user)
        assert exc.value.status_code == 409
