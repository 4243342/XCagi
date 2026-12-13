"""Restart recovery preserves the registered parent-child handoff and ancestor fencing."""

from __future__ import annotations

import importlib
import json
import sqlite3
import subprocess
import sys
import threading
import types
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import AgentRun, SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.run_repository import (
    set_agent_run_repository_for_tests,
)
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.db.db_base import Base
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import receipt_task as receipt_task
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)
from tests.test_application.test_stale_run_reconciler import (
    _backdate_run,
    _iso,
    _make_repo,
    reconciler,
    task_dispatcher,
)
from tests.test_application.test_stale_run_reconciler import (
    _offline_recovery as _offline_recovery,
)


@pytest.fixture
def handoff_reader(trusted_actor):
    return trusted_actor(user_id=1, tenant_id=7, permissions=["customer.view"]).context


def _registered_handoff(repo, handoff_reader, *, attempt, depth=1):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.application.agent_orchestrator.task_context import apply_task_context, task_context_of
    from app.application.agent_orchestrator.tool_permission import handoff_runtime_context
    from app.application.employee_runtime.handoff_commit import _plan
    from app.application.workflow.workflow_types import plan_to_dict

    parent = AgentRun(user_id="1", message="original handoff", status="waiting_user")
    context = {
        **handoff_reader,
        "task_id": "registered-handoff",
        "task_attempt": attempt,
        "workspace_id": "original-workspace",
    }
    parent.metadata["runtime_context"] = context
    apply_task_context(parent, context)
    repo.save(parent)
    ancestors = [parent]
    for index in range(depth):
        parent = repo.get(parent.run_id)
        parent_task_id = task_context_of(parent)["task_id"]
        context = handoff_runtime_context(
            parent.metadata["runtime_context"],
            employee_id=f"employee-{index}",
            allowlist=["business_db.read"],
            parent_task_id=parent_task_id,
            parent_run_id=parent.run_id,
        )
        plan = _plan("business_db", "read", {"entity": "customers"}, parent_task_id, "query")
        # Construct a host handoff request before its original SQL admission.
        # No execution/verification is fabricated by this recovery-only fixture.
        plan.metadata["handoff_request"] = canonical_hash(
            {
                "idempotency_key": f"{parent.run_id}:handoff:{index}",
                "identity": {
                    "task_id": parent_task_id,
                    "employee_id": parent.metadata["runtime_context"].get("employee_id", ""),
                    "tenant_id": context["tenant_id"],
                    "user_id": context["user_id"],
                },
                "bindings": {"workspace_id": context["workspace_id"]},
                "parent_run_id": parent.run_id,
                "target": context["employee_id"],
                "permissions": context["employee_tool_allowlist"],
                "tool_id": "business_db",
                "action": "read",
                "params": {"entity": "customers"},
                "goal": plan.intent,
            }
        )
        child = AgentRun(
            user_id=parent.user_id,
            message="registered child read",
            status="running" if index == depth - 1 else "waiting_user",
            plan_id=plan.plan_id,
        )
        child.steps = [AgentOrchestrator._step_from_node(node) for node in plan.nodes]
        child.metadata.update(runtime_context=context, plan=plan_to_dict(plan))
        apply_task_context(child, context)
        repo.save(child)
        contract = repo.get(child.run_id).metadata["subtask_contract"]
        assert contract["relation"] == "handoff"
        assert contract["task_id"] == contract["parent_task_id"] == "registered-handoff"
        assert (
            repo.get(parent.run_id).metadata["child_results"][child.run_id]["contract_digest"]
            == contract["digest"]
        )
        if index < depth - 1:
            ancestors.append(child)
        parent = child
    return ancestors, child


@pytest.mark.parametrize("attempt", [1, 2])
@pytest.mark.parametrize("depth", [1, 2])
def test_registered_handoff_keeps_original_child_after_restart(
    tmp_path, attempt, depth, handoff_reader
):
    from app.application.agent_orchestrator.run_lifecycle import safe_continuation_error

    engine, factory, repo = _make_repo(tmp_path, "registered-handoff.db")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    try:
        set_agent_run_repository_for_tests(repo)
        ancestors, child = _registered_handoff(repo, handoff_reader, attempt=attempt, depth=depth)
        assert child.metadata["task_context"]["attempt"] == 1
        assert safe_continuation_error(child) == ""
        task_before = repo.get_task(
            user_id="1", tenant_id="7", task_id="registered-handoff"
        ).to_dict()
        assert task_before["active_run_id"] == ancestors[0].run_id
        assert task_before["attempt"] == attempt
        parent_snapshots = {run.run_id: repo.get(run.run_id).to_dict() for run in ancestors}
        _backdate_run(factory, child.run_id, status="running", updated_at=_iso(-300))

        assert reconciler.reconcile_stale_running_runs() == 1
        recovered = repo.get(child.run_id)
        assert recovered.status == "queued"
        assert [step.to_dict() for step in recovered.steps] == [
            step.to_dict() for step in child.steps
        ]
        assert queue.claim("replacement-worker", run_id=child.run_id, lease_seconds=60)
        assert (
            repo.get_task(user_id="1", tenant_id="7", task_id="registered-handoff").to_dict()
            == task_before
        )
        for run_id, before in parent_snapshots.items():
            assert repo.get(run_id).to_dict() == before
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


@pytest.mark.parametrize(
    "invalid",
    [
        "unregistered",
        "forged_parent",
        "cross_tenant",
        "cross_mod",
        "changed_employee",
        "changed_actor",
        "changed_root",
        "paused_ancestor",
        "cancelled_ancestor",
        "pause_requested",
        "cancel_requested",
        "xiaox_paused",
        "xiaox_cancelled",
        "task_paused",
        "task_cancelled",
        "cycle",
        "superseded",
    ],
)
def test_handoff_recovery_refuses_unbound_or_stopped_ancestors(tmp_path, invalid, handoff_reader):
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    engine, factory, repo = _make_repo(tmp_path, "refused-handoff.db")
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    try:
        set_agent_run_repository_for_tests(repo)
        ancestors, child = _registered_handoff(repo, handoff_reader, attempt=2, depth=2)
        root, parent = ancestors
        if invalid in {"pause_requested", "cancel_requested"}:
            repo.request_task_control(root.run_id, invalid.split("_")[0], requested_by="1")
        elif invalid == "superseded":
            from app.application.agent_orchestrator.task_context import apply_task_context

            replacement = AgentRun(user_id="1", message="new attempt", status="waiting_user")
            replacement.metadata["runtime_context"] = {
                **root.metadata["runtime_context"],
                "task_attempt": 3,
            }
            apply_task_context(replacement, replacement.metadata["runtime_context"])
            repo.save(replacement)
        else:
            # Simulate a stored legacy/inconsistent relation or a control write
            # surviving before its final Run projection. No mocked repository.
            with factory.begin() as db:
                if invalid.startswith("task_"):
                    task = (
                        db.query(AgentTaskRecord)
                        .filter_by(tenant_id="7", user_id="1", task_id="registered-handoff")
                        .one()
                    )
                    task.status = invalid.removeprefix("task_")
                else:
                    target = (
                        child
                        if invalid in {"forged_parent", "changed_employee", "changed_root"}
                        else root
                        if invalid.startswith("xiaox_")
                        else parent
                    )
                    record = db.get(AgentRunRecord, target.run_id)
                    payload = json.loads(record.payload_json)
                    metadata = payload["metadata"]
                    context = metadata["runtime_context"]
                    if invalid == "unregistered":
                        metadata["child_results"].pop(child.run_id)
                    elif invalid == "forged_parent":
                        context["parent_run_id"] = root.run_id
                        metadata["task_context"]["parent_run_id"] = root.run_id
                    elif invalid == "cross_tenant":
                        context["tenant_id"] = "8"
                    elif invalid == "cross_mod":
                        context["_mod_authorization"] = {"mod_id": "another-mod"}
                    elif invalid == "changed_employee":
                        context["employee_id"] = "another-employee"
                    elif invalid == "changed_actor":
                        context["_actor_authorization"] = {"user_id": "another-owner"}
                    elif invalid == "changed_root":
                        context["root_run_id"] = "another-root"
                    elif invalid.endswith("_ancestor"):
                        payload["status"] = invalid.removesuffix("_ancestor")
                    elif invalid.startswith("xiaox_"):
                        payload["status"] = "running"
                        metadata["runtime_type"] = "xiaox"
                        metadata["xiaox_runtime"] = {
                            "revoked": True,
                            "close_reason": invalid.removeprefix("xiaox_"),
                        }
                    elif invalid == "cycle":
                        context["parent_run_id"] = child.run_id
                        metadata["task_context"]["parent_run_id"] = child.run_id
                        reciprocal = db.get(AgentRunRecord, child.run_id)
                        reciprocal_payload = json.loads(reciprocal.payload_json)
                        reciprocal_payload["metadata"]["child_results"] = {
                            parent.run_id: {
                                "parent_run_id": child.run_id,
                                "parent_task_id": "registered-handoff",
                                "tenant_id": "7",
                                "user_id": "1",
                                "mod_id": "",
                                "employee_id": context["employee_id"],
                            }
                        }
                        reciprocal.payload_json = json.dumps(reciprocal_payload)
                    record.payload_json = json.dumps(payload)
                    record.status = payload["status"]
        parent_snapshots = {run.run_id: repo.get(run.run_id).to_dict() for run in ancestors}
        task_before = repo.get_task(
            user_id="1", tenant_id="7", task_id="registered-handoff"
        ).to_dict()
        _backdate_run(factory, child.run_id, status="running", updated_at=_iso(-300))

        assert reconciler.reconcile_stale_running_runs() == 1
        assert repo.get(child.run_id).status == "failed"
        assert queue.claim("replacement-worker", run_id=child.run_id, lease_seconds=60) is None
        assert (
            repo.get_task(user_id="1", tenant_id="7", task_id="registered-handoff").to_dict()
            == task_before
        )
        for run_id, before in parent_snapshots.items():
            assert repo.get(run_id).to_dict() == before
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


@pytest.mark.parametrize("depth", [15, 16])
def test_registered_handoff_recovery_has_a_bounded_ancestor_walk(tmp_path, depth, handoff_reader):
    engine, factory, repo = _make_repo(tmp_path, "handoff-depth.db")
    try:
        set_agent_run_repository_for_tests(repo)
        _, child = _registered_handoff(repo, handoff_reader, attempt=2, depth=depth)
        _backdate_run(factory, child.run_id, status="running", updated_at=_iso(-300))
        assert reconciler.reconcile_stale_running_runs() == 1
        assert repo.get(child.run_id).status == ("queued" if depth < 16 else "failed")
    finally:
        set_agent_run_repository_for_tests(None)
        engine.dispose()


def test_handoff_recovery_fences_a_parent_cancelled_after_its_read(
    admission_sessions, monkeypatch, handoff_reader
):
    from sqlalchemy.orm import Query

    from app.db.models.agent import AgentRunRecord

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    ancestors, child = _registered_handoff(repo, handoff_reader, attempt=2, depth=2)
    parent = ancestors[-1]
    _backdate_run(admission_sessions, child.run_id, status="running", updated_at=_iso(-300))
    with admission_sessions() as db:
        postgres = db.get_bind().dialect.name == "postgresql"
    original_one, original_all = Query.one_or_none, Query.all
    cancelled = None

    def cancel_parent():
        nonlocal cancelled
        cancelled = {}
        # Commit through another real Session. On PostgreSQL the child fence
        # does not lock its parent; SQLite serializes at the first child write.
        repo.request_task_control(parent.run_id, "cancel", requested_by="1")
        current = repo.get(parent.run_id)
        current.status = "cancelled"
        current.metadata["control"] = {"state": "cancelled", "requested_by": "1"}
        repo.save(current)
        cancelled = repo.get(parent.run_id).to_dict()

    def after_parent_read(query):
        record = original_one(query)
        if postgres and cancelled is None and isinstance(record, AgentRunRecord):
            if record.run_id == parent.run_id:
                cancel_parent()
        return record

    def after_candidates_read(query):
        records = original_all(query)
        if (
            not postgres
            and cancelled is None
            and any(
                isinstance(record, AgentRunRecord) and record.run_id == child.run_id
                for record in records
            )
        ):
            cancel_parent()
        return records

    try:
        set_agent_run_repository_for_tests(repo)
        monkeypatch.setattr(Query, "one_or_none", after_parent_read)
        monkeypatch.setattr(Query, "all", after_candidates_read)
        assert reconciler.reconcile_stale_running_runs() == 1
        assert cancelled
        assert repo.get(child.run_id).status == "failed"
        assert queue.claim("replacement-worker", run_id=child.run_id, lease_seconds=60) is None
        assert repo.get(parent.run_id).to_dict() == cancelled
    finally:
        set_agent_run_repository_for_tests(None)


@pytest.mark.parametrize(
    "key,bad",
    [
        ("runtime_goal_verification_task", value)
        for value in (
            "bad",
            [1],
            1,
            True,
            {"state": []},
            {"state": {}},
            False,
            0,
            [],
            {"generation": 1},
        )
    ]
    + [
        ("runtime_goal_inventory_task", "bad"),
        ("runtime_goal_inventory_task", {"state": []}),
    ]
    + [(None, value) for value in (False, 0, [], "", True, 1, ["bad"], "bad")]
    + [
        ("xiaox_runtime", {"generation": 1, "coordinator_active": True, "expires_at": expiry})
        for expiry in ("bad", [], -1, False, 10**400, float("inf"), float("nan"))
    ]
    + [
        (
            "xiaox_runtime",
            {
                "generation": 1,
                "coordinator_active": True,
                "expires_at": 1,
                "active_seconds": 0,
                "active_reserved_seconds": 0,
                "active_budget": {
                    "version": 1,
                    "initial_seconds": 0,
                    "limit": 60,
                    "verification_seconds": 5,
                    "measured": [],
                    "unconfirmed": {},
                    **clock,
                },
            },
        )
        for clock in (
            {"measured": [[0, 10**400]]},
            {"measured": [[2, 1]]},
            {"measured": [[1, 2]]},  # valid interval but disagrees with stored totals
            {"unconfirmed": {"worker": {"start": 1}}},
            {"unconfirmed": {"worker": None}},
            {"legacy_reserved_seconds": "bad"},
        )
    ]
    + [
        ("xiaox_runtime", {"active_started_at": 10**400}),
        ("xiaox_runtime", {"deadline_at": ["bad"]}),
        ("xiaox_runtime", {"active_seconds": "bad"}),
        ("xiaox_runtime", {"active_reserved_seconds": False}),
        ("runtime_goal_verification_task", {"state": "running", "observed_at": 10**400}),
        ("runtime_goal_verification_task", {"state": "pending", "started_at": ["bad"]}),
        ("xiaox_runtime", {"active_budget": {"version": 1}}),
        ("xiaox_runtime", ["bad"]),
        ("runtime_requests", {"turn": None}),
        ("_xiaox_queued_request", ["bad"]),
        ("runtime_context", ["bad"]),
    ],
)
def test_startup_isolates_malformed_goal_checkpoint(tmp_path, monkeypatch, key, bad):
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord

    monkeypatch.delenv("XCAGI_DESKTOP_MODE", raising=False)
    engine, factory, repo = _make_repo(tmp_path, "malformed-checkpoint.db")
    try:
        corrupt = AgentRun(user_id="owner-a", message="original evidence", status="running")
        healthy = AgentRun(user_id="owner-b", message="healthy review", status="running")
        ordinary = AgentRun(user_id="owner-c", message="ordinary task", status="running")
        for run in (corrupt, healthy, ordinary):
            run.metadata["runtime_context"] = {"tenant_id": run.user_id}
            repo.save(run)
            _backdate_run(factory, run.run_id, status="running", updated_at=_iso(-300))
        with factory.begin() as db:
            for run, metadata in (
                (corrupt, bad if key is None else {key: bad}),
                (
                    healthy,
                    {
                        "runtime_goal_verification_task": {"state": "pending", "generation": 1},
                        "runtime_type": "xiaox",
                        "xiaox_runtime": {
                            "generation": 1,
                            "coordinator_active": True,
                            "expires_at": datetime.now(UTC).timestamp() + 300,
                        },
                    },
                ),
            ):
                record = db.get(AgentRunRecord, run.run_id)
                payload = json.loads(record.payload_json)
                payload["intent"] = record.intent = "xiaox.runtime"
                if run is corrupt and key is None:
                    payload["metadata"] = metadata
                else:
                    payload["metadata"].update(metadata)
                record.payload_json = json.dumps(payload)
            if key in (
                "xiaox_runtime",
                "runtime_requests",
                "_xiaox_queued_request",
                "runtime_context",
            ):
                record = db.get(AgentRunRecord, corrupt.run_id)
                payload = json.loads(record.payload_json)
                meta = payload["metadata"]
                meta["runtime_goal_verification_task"] = {"state": "running", "generation": 1}
                meta["runtime_type"] = "xiaox"
                meta.setdefault(
                    "xiaox_runtime", {"generation": 1, "coordinator_active": True, "expires_at": 1}
                )
                record.payload_json = json.dumps(payload)
            original = db.get(AgentRunRecord, corrupt.run_id).payload_json

        parked = reconciler._parked_xiaox_parent

        def guarded_parked(payload, execution):
            assert payload["run_id"] != corrupt.run_id
            return parked(payload, execution)

        monkeypatch.setattr(reconciler, "_parked_xiaox_parent", guarded_parked)
        observed = []
        monkeypatch.setattr(
            "app.infrastructure.xiaox.queued_runtime.recover_abandoned_goal_verification",
            lambda store, run_id, **kwargs: observed.append(run_id) or False,
        )
        assert reconciler.reconcile_stale_running_runs(repository=repo, now=_iso()) == 1
        assert observed == [healthy.run_id]
        with factory() as db:
            record = db.get(AgentRunRecord, corrupt.run_id)
            assert record.payload_json == original
            assert record.status == "running"
            assert db.get(AgentTaskExecutionRecord, corrupt.run_id) is None
        assert repo.get(ordinary.run_id).status == "failed"
        assert repo.get(healthy.run_id).status == "running"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("state", "generation", "lease_seconds", "preserve"),
    [
        ("running", 1, 300, True),
        ("frozen", 1, 300, True),
        ("frozen", 1, -300, False),
        ("running", 2, 300, False),
    ],
)
def test_startup_respects_live_inventory_owner_on_repeated_scan(
    tmp_path, monkeypatch, state, generation, lease_seconds, preserve
):
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord

    monkeypatch.delenv("XCAGI_DESKTOP_MODE", raising=False)
    engine, factory, repo = _make_repo(tmp_path, "inventory-checkpoint.db")
    try:
        run = AgentRun(user_id="owner", message="inventory", status="running")
        run.metadata["runtime_context"] = {"tenant_id": "tenant"}
        repo.save(run)
        _backdate_run(factory, run.run_id, status="running", updated_at=_iso(-300))
        with factory.begin() as db:
            record = db.get(AgentRunRecord, run.run_id)
            payload = json.loads(record.payload_json)
            payload["intent"] = record.intent = "xiaox.runtime"
            payload["metadata"].update(
                runtime_type="xiaox",
                xiaox_runtime={
                    "generation": 1,
                    "coordinator_active": True,
                    "expires_at": datetime.now(UTC).timestamp() + lease_seconds,
                },
                runtime_goal_inventory_task={"state": state, "generation": generation},
            )
            original = record.payload_json = json.dumps(payload)
        observed = []
        monkeypatch.setattr(
            "app.infrastructure.xiaox.queued_runtime.recover_abandoned_goal_verification",
            lambda store, run_id, **kwargs: observed.append(run_id) or False,
        )
        expected = 0 if preserve else 1
        assert reconciler.reconcile_stale_running_runs(repository=repo, now=_iso()) == expected
        assert reconciler.reconcile_stale_running_runs(repository=repo, now=_iso()) == 0
        assert observed == [run.run_id] * (2 if preserve else 1)
        with factory() as db:
            record = db.get(AgentRunRecord, run.run_id)
            assert record.status == ("running" if preserve else "failed")
            if preserve:
                assert record.payload_json == original
                assert db.get(AgentTaskExecutionRecord, run.run_id) is None
    finally:
        engine.dispose()
