"""Invalid cron evidence must deny authorization without querying the claim ledger."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from app.application.admin_control import cron_authority as authority


def _invalid(kind):
    if kind == "nan":
        return float("nan")
    if kind == "infinity":
        return float("inf")
    if kind == "surrogate":
        return "\ud800"
    if kind == "object":
        return object()
    value = []
    value.append(value)
    return value


@pytest.fixture
def scope(monkeypatch):
    from app import db

    context = {"tenant_id": "7", "user_id": "9", "source": "xiaox_runtime"}
    order = {
        "task_id": "cron-test",
        "params": {
            "employee_id": "site-content-editor",
            "input": {"management_source_ref": {"kind": "cron"}},
        },
    }
    session = MagicMock()
    session.return_value.__enter__.return_value.get.return_value = SimpleNamespace(
        task_id=order["task_id"],
        fingerprint=authority.occurrence_fingerprint(order, "9", "7"),
    )
    monkeypatch.setattr(db, "HostSessionLocal", session)
    monkeypatch.setattr(authority, "designated_operator", lambda context: True)
    monkeypatch.setattr(authority, "_original", lambda context: order)
    return context, order, session


@pytest.mark.parametrize("kind", ["nan", "infinity", "surrogate", "object", "circular"])
@pytest.mark.parametrize("field", ["params", "payload", "original"])
def test_invalid_scoped_evidence_is_denied_without_ledger_read(scope, field, kind):
    context, order, session = scope
    bad = _invalid(kind)
    kwargs = {}
    if field == "original":
        order["params"]["invalid"] = bad
    else:
        kwargs[field] = {"invalid": bad}
    assert authority.scoped_occurrence("site-content-editor", context, **kwargs) is False
    session.assert_not_called()


def test_valid_scope_still_requires_original_fingerprint(scope):
    context, order, session = scope
    assert authority.scoped_occurrence(
        "site-content-editor", context, params=order["params"]
    ) is True
    assert authority.scoped_occurrence(
        "site-content-editor", context, payload={**order["params"]["input"], "source": "projected"}
    ) is True
    session.return_value.__enter__.return_value.get.return_value.fingerprint = "wrong"
    assert authority.scoped_occurrence("site-content-editor", context) is False


@pytest.mark.parametrize("kind", ["nan", "infinity", "surrogate", "object", "circular"])
def test_invalid_persisted_parent_digest_is_denied(monkeypatch, kind):
    from app.application.agent_orchestrator import run_repository, run_sql_repository

    context = {
        "source": "xiaox_runtime",
        "tenant_id": "7",
        "user_id": "9",
        "parent_run_id": "parent",
        "parent_task_id": "cron-test",
        "task_id": "child",
        "_actor_authorization": {"actor": "9"},
    }
    params = {"employee_id": "site-content-editor", "invalid": _invalid(kind)}
    parent = SimpleNamespace(
        intent="xiaox.runtime",
        user_id="9",
        metadata={
            "runtime_context": context,
            "_xiaox_input_data": {"employee_call": params},
            "runtime_task_id": "cron-test",
            "runtime_type": "xiaox",
            "runtime_allowed_actions": ["employee.execute"],
            "management_dispatch_sha256": "invalid",
        },
    )
    repository = Mock(spec=run_sql_repository.SQLAlchemyAgentRunRepository)
    repository.get.return_value = parent
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repository)
    assert authority._original(context) is None
