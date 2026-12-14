"""Public issue submission has durable receipts; GitHub completion is not acceptance."""

import uuid

import pytest
from fastapi import HTTPException

from modstore_server import customer_ticket_github as bridge
from modstore_server.api.deps import require_admin
from modstore_server.app import app
from modstore_server.eventing import db_outbox
from modstore_server.models import User, get_session_factory
from modstore_server.models_cs import (
    CustomerServiceAction,
    CustomerServiceSession,
    CustomerServiceTicket,
)


@pytest.fixture
def ticket(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_GITHUB_TOKEN", "test-only-never-published")
    monkeypatch.setenv("MODSTORE_GITHUB_REPOSITORY", "42433422/XCMAX")
    monkeypatch.setenv("MODSTORE_PARA_GITHUB_DEVICE_ID", "github-worker-test")
    monkeypatch.setenv("MODSTORE_PARA_GITHUB_API_BASE", "https://para.example.test")
    monkeypatch.setenv("MODSTORE_PARA_GITHUB_AUTH_TOKEN", "test-only-para")
    with get_session_factory()() as db:
        from modstore_server.db.mac_control import MacControlSyncLease

        db.query(MacControlSyncLease).filter_by(id="github-worker").delete()
        user = User(username=uuid.uuid4().hex, password_hash="x", is_admin=True)
        owner = User(username=uuid.uuid4().hex, password_hash="x", is_admin=False)
        db.add_all([user, owner])
        db.flush()
        session = CustomerServiceSession(user_id=owner.id, channel="customer_issue_intake")
        db.add(session)
        db.flush()
        row = CustomerServiceTicket(
            user_id=owner.id,
            session_id=session.id,
            ticket_no=uuid.uuid4().hex,
            intent="product_issue",
            status="open",
            title="PRIVATE CUSTOMER TITLE",
            summary="PRIVATE IDENTITY AND ATTACHMENT",
            evidence_json='{"private":"support-bundle"}',
        )
        db.add(row)
        db.commit()
        db.refresh(user)
        db.refresh(row)
        ident = row.id
        db.expunge(user)
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[require_admin] = lambda: user
    yield ident
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


def _pending_for_ticket(ticket_id):
    with get_session_factory()() as db:
        ticket_no = db.get(CustomerServiceTicket, ticket_id).ticket_no
    return db_outbox.fetch_pending(aggregate_prefix=f"{ticket_no}:")


@pytest.fixture
def isolated_publisher_stub(monkeypatch):
    """Exercise downstream contracts only; production intentionally has no publisher."""
    from modstore_server import para_github_runner

    monkeypatch.setattr(para_github_runner, "publisher_capability", lambda: {"available": True})


DRAFT = {
    "title": "员工图谱显示故障",
    "body": "复现步骤：打开员工图谱。预期：员工节点正常展示。实际：节点空白。验收：重新打开有节点。",
    "confirm_public": True,
}


def test_publish_idempotent_and_private_source_never_sent(client, ticket, monkeypatch):
    sent = []

    def github(method, path, body=None):
        sent.append((method, path, body))
        return {"number": 123}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    for _ in range(2):
        result = client.post(path, json=DRAFT)
        assert result.status_code == 200, result.text
        assert result.json()["number"] == 123
    assert len(sent) == 1
    assert "PRIVATE" not in str(sent) and "support-bundle" not in str(sent)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        assert row.status == "open" and row.summary == "PRIVATE IDENTITY AND ATTACHMENT"
        assert db.query(CustomerServiceAction).filter_by(ticket_id=ticket).count() == 1


def test_unknown_create_is_never_replayed_and_can_reconcile(client, ticket, monkeypatch):
    bodies = []

    def timeout(method, path, body=None):
        bodies.append(body)
        raise HTTPException(502, "uncertain")

    monkeypatch.setattr(bridge, "github", timeout)
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 502
    assert client.post(path, json=DRAFT).json()["status"] == "unknown"
    assert len(bodies) == 1

    def readback(method, path, body=None):
        assert method == "GET"
        if "issues?" in path:
            return [{"number": 123, "body": bodies[0]["body"]}]
        if path.endswith("issues/123"):
            return {"number": 123, "state": "closed"}
        return []

    monkeypatch.setattr(bridge, "github", readback)
    result = client.post(path + "/reconcile", json={})
    assert result.status_code == 200, result.text
    assert result.json()["issue"]["number"] == 123
    with get_session_factory()() as db:
        assert db.get(CustomerServiceTicket, ticket).status == "open"


def test_publish_requires_admin_public_review_and_open_product_ticket(client, ticket, monkeypatch):
    monkeypatch.setattr(bridge, "github", lambda *args: pytest.fail("must not publish"))
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json={**DRAFT, "confirm_public": False}).status_code == 422
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.status = "resolved"
        db.commit()
    assert client.post(path, json=DRAFT).status_code == 409

    def denied():
        raise HTTPException(403, "admin required")

    app.dependency_overrides[require_admin] = denied
    assert client.get(path).status_code == 403
    assert client.get("/api/customer-service/github/workspace").status_code == 403


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_legacy_unknown_execution_blocks_cloud_start(client, ticket, monkeypatch):
    from modstore_server import customer_ticket_execution

    monkeypatch.setattr(
        customer_ticket_execution, "_current_claim", lambda *args: (1, {"ok": False})
    )
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123})
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    result = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert result.status_code == 409 and "原执行任务" in result.text


def test_issue_links_original_owner_work_order_without_changing_status(client, ticket, monkeypatch):
    from modstore_server.work_order_api import (
        CandidateBody,
        _create_candidate,
        _find_by_issue,
    )

    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        candidate = _create_candidate(
            db,
            CandidateBody(
                source="client_ai_product_issue",
                dedup_key=uuid.uuid4().hex,
                reason="product_defect",
                context={"customer_reported": True, "customer_user_id": row.user_id},
            ),
        )
        row.evidence_json = bridge.json_dumps({"work_order_id": candidate["wo_id"]})
        db.commit()
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 987})
    response = client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT)
    assert response.status_code == 200, response.text
    with get_session_factory()() as db:
        view = _find_by_issue(db, 987)
        assert view and view["wo_id"] == candidate["wo_id"]
        assert db.get(CustomerServiceTicket, ticket).status == "open"


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_start_uses_existing_employee_outbox_once_without_model_or_workflow_dispatch(
    client, ticket, monkeypatch
):
    calls = []

    def github(method, path, body=None):
        calls.append((method, path))
        assert "/actions/" not in path
        return {"number": 123} if method == "POST" else {"state": "open"}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    request = {"request_id": str(uuid.uuid4())}
    first = client.post(path + "/start", json=request)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "queued"
    assert (
        client.post(path + "/start", json={"request_id": str(uuid.uuid4())}).json() == first.json()
    )
    rows = _pending_for_ticket(ticket)
    assert len(rows) == 1
    assert rows[0].payload["ticket_id"] == ticket
    assert rows[0].payload["github_workspace"]["issue_number"] == 123
    with get_session_factory()() as db:
        action = (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .one()
        )
        assert rows[0].payload["github_workspace"]["action_id"] == action.id
    assert len([c for c in calls if c[0] == "POST"]) == 1


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_no_cloud_para_binding_means_no_dispatch(client, ticket, monkeypatch):
    monkeypatch.delenv("MODSTORE_PARA_GITHUB_DEVICE_ID")
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123})
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    response = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 503 and "GitHub 临时" in response.text
    with get_session_factory()() as db:
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .count()
            == 0
        )


def test_private_mod_does_not_enter_public_shared_repair(client, ticket, monkeypatch):
    with get_session_factory()() as db:
        db.get(CustomerServiceTicket, ticket).evidence_json = '{"issue_domain":"custom"}'
        db.commit()
    monkeypatch.setattr(bridge, "github", lambda *args: pytest.fail("private Mod must not publish"))
    result = client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT)
    assert result.status_code == 409


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_github_runner_acknowledgement_then_original_outbox_incident(client, ticket, monkeypatch):
    from datetime import UTC, datetime

    import httpx

    from modstore_server import customer_issue_intake as intake
    from modstore_server import incident_bus
    from modstore_server import para_github_runner as runner
    from modstore_server.models import IncidentEvent

    request_id = str(uuid.uuid4())
    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
            return {} if path.endswith("dispatches") else {"number": 123}
        if path.endswith("issues/123"):
            return {"state": "open"}
        if "?event=" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 456,
                        "head_branch": "main",
                        "display_title": f"para-workspace-{request_id}",
                    }
                ]
            }
        return {"status": "in_progress", "run_attempt": 1}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}/github"
    client.post(path, json=DRAFT)
    client.post(path + "/start", json={"request_id": request_id})
    (record,) = _pending_for_ticket(ticket)
    real_client = httpx.Client
    device = {
        "id": "github-worker-test",
        "status": "online",
        "lastSeen": datetime.now(UTC).isoformat(),
        "tools": [{"toolName": "codex", "status": "idle"}],
        "capabilities": {
            "github_actions": True,
            "github_request_id": request_id,
            "github_run_id": "456",
            "github_run_attempt": "1",
        },
    }
    monkeypatch.setattr(
        runner.httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"devices": [device]})
            )
        ),
    )
    observed = []

    def publish(kind, payload, *, source, fingerprint, dedupe_minutes, inbox_key):
        eid, _ = intake._persist_incident(
            kind, payload, source, fingerprint, dedupe_minutes, inbox_key
        )
        observed.append((eid, payload))
        return eid

    monkeypatch.setattr(incident_bus, "publish", publish)
    first = intake.dispatch_issue_event(record.to_envelope())
    assert first["skipped"] and not first["ok"] and not observed
    assert intake.dispatch_issue_event(record.to_envelope())["ok"]
    assert len([p for p in posts if p.endswith("dispatches")]) == 1
    eid, payload = observed[0]
    assert payload["github_workspace"]["public_summary"].startswith(DRAFT["body"])
    from modstore_server.incident_team_dispatch import member_runtime_input

    public_runtime = member_runtime_input(
        employee_id="original-code-employee",
        role="fix",
        event_id=eid,
        team_plan={},
        payload=payload,
        event_type="ops.intake.customer_ticket",
        source="customer_ticket",
        route={},
        attempt_id=uuid.uuid4().hex,
    )
    assert "PRIVATE" not in str(public_runtime)
    assert public_runtime["incident"]["summary"].startswith(DRAFT["body"])
    from modstore_server import para_delegate_handler

    request = para_delegate_handler._build_request(
        task=DRAFT["body"],
        input_data=public_runtime,
        employee_id="original-code-employee",
    )
    assert request["title"].startswith("[xcmax:") and request["max_attempts"] == 1
    assert "PRIVATE" not in para_delegate_handler._build_para_prompt(request)
    with get_session_factory()() as db:
        assert bridge.authorized_incident(db, payload, eid)
        assert not bridge.authorized_incident(db, payload, eid + 1)
        event = db.get(IncidentEvent, eid)
        attempt = uuid.uuid4().hex
        event.payload_json = bridge.json_dumps(
            {
                **payload,
                "_team_claim": {
                    "team": [
                        {
                            "role": "fix",
                            "employee_id": "original-code-employee",
                            "attempt_id": attempt,
                            "status": "dispatching",
                        }
                    ]
                },
            }
        )
        db.commit()
        runtime = {
            "_trusted_incident_team_execution": True,
            "event_id": eid,
            "role": "fix",
            "attempt_id": attempt,
            "github_workspace": payload["github_workspace"],
        }
        assert runner.authorized_dispatch(runtime, "original-code-employee")
        assert not runner.authorized_dispatch(runtime, "other-employee")
        assert not runner.authorized_dispatch(
            {**runtime, "attempt_id": uuid.uuid4().hex}, "original-code-employee"
        )
        event.payload_json = bridge.json_dumps(
            {
                **payload,
                "_team_claim": {
                    "ok": True,
                    "team": [
                        {
                            "role": "fix",
                            "employee_id": "original-code-employee",
                            "ok": True,
                            "status": "completed",
                        }
                    ],
                },
            }
        )
        db.commit()
        status = runner.run_status(db, request_id)
        assert status["finished"] and status["conclusion"] == "success"
        assert status["jobs"][0]["employee_id"] == "original-code-employee"
        assert "PRIVATE" not in str(status)


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_uncertain_workflow_dispatch_is_not_replayed(client, ticket, monkeypatch):
    from modstore_server import para_github_runner as runner

    path = f"/api/customer-service/tickets/{ticket}/github"
    monkeypatch.setattr(bridge, "github", lambda *a: {"number": 123, "state": "open"})
    client.post(path, json=DRAFT)
    client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    (record,) = _pending_for_ticket(ticket)
    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
            raise HTTPException(502, "unknown")
        return {"workflow_runs": []}

    monkeypatch.setattr(bridge, "github", github)
    with get_session_factory()() as db:
        for _ in range(3):
            assert not runner.ensure_runner(db, record.payload)
        assert len(posts) == 1
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .one()
            .status
            == "unknown"
        )


@pytest.mark.parametrize("before_slot_claim", [False, True])
def test_revocation_fences_github_runner_at_slot_claim(
    client, ticket, monkeypatch, isolated_publisher_stub, before_slot_claim
):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner
    from modstore_server.db.mac_control import MacControlSyncLease

    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
        return {"number": 123, "state": "open"}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}"
    admin = app.dependency_overrides[require_admin]()
    assert (
        client.post(
            f"{path}/assign", json={"assignee_id": admin.id, "reason": "接手原工单"}
        ).status_code
        == 200
    )
    assert client.post(f"{path}/github", json=DRAFT).status_code == 200
    assert (
        client.post(f"{path}/github/start", json={"request_id": str(uuid.uuid4())}).status_code
        == 200
    )
    (record,) = _pending_for_ticket(ticket)
    original_claim = runner._claim_worker_slot

    def claim_and_revoke(db, row):
        if not before_slot_claim:
            assert original_claim(db, row)
        result = client.post(
            f"{path}/dispatch-revoke",
            json={"request_id": str(uuid.uuid4()), "note": "原单保留，此次不再启动临时执行器。"},
        )
        assert result.status_code == 200, result.text
        assert result.json()["ticket"]["status"] == "open"
        assert (
            result.json()["ticket"]["dispatch_revocation"]["execution_stop"]["state"]
            == "dispatch_blocked"
        )
        return original_claim(db, row) if before_slot_claim else True

    monkeypatch.setattr(runner, "_claim_worker_slot", claim_and_revoke)
    result = intake.dispatch_issue_event(record.to_envelope())
    assert result["status"] == "blocked" and result["reason"] == "ticket_dispatch_revoked"
    assert not any(path.endswith("/dispatches") for path in posts)
    with get_session_factory()() as db:
        slot = db.get(MacControlSyncLease, "github-worker")
        assert not slot.owner


@pytest.mark.parametrize("already_acknowledged", [False, True])
def test_revoked_issued_runner_settles_without_another_github_post(
    client, ticket, monkeypatch, isolated_publisher_stub, already_acknowledged
):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner
    from modstore_server.db.mac_control import MacControlSyncLease
    from modstore_server.models import IncidentEvent, OutboxEvent

    request_id = str(uuid.uuid4())
    marker = f"para-workspace-{request_id}"
    workflow_runs = [
        {"id": 456, "head_branch": "main", "display_title": marker},
        {"id": 789, "head_branch": "main", "display_title": marker},
    ]
    run = {"id": 456, "run_attempt": 1, "status": "in_progress"}
    posts = []

    def github(method, path, body=None):
        if method == "POST":
            posts.append(path)
            return {"number": 123}
        if "/runs?" in path:
            return {"workflow_runs": workflow_runs}
        if path.endswith("/runs/456"):
            return run
        assert path.endswith("/issues/123")
        return {"state": "open"}

    monkeypatch.setattr(bridge, "github", github)
    path = f"/api/customer-service/tickets/{ticket}"
    admin = app.dependency_overrides[require_admin]()
    assert (
        client.post(
            f"{path}/assign", json={"assignee_id": admin.id, "reason": "接手原工单"}
        ).status_code
        == 200
    )
    assert client.post(f"{path}/github", json=DRAFT).status_code == 200
    assert client.post(f"{path}/github/start", json={"request_id": request_id}).status_code == 200
    (record,) = _pending_for_ticket(ticket)
    envelope = record.to_envelope()
    assert intake.dispatch_issue_event(envelope)["ok"] is False
    revoked = client.post(
        f"{path}/dispatch-revoke",
        json={"request_id": str(uuid.uuid4()), "note": "保留原单并等待此前已派发执行器的回执。"},
    )
    assert revoked.status_code == 200
    assert (
        revoked.json()["ticket"]["dispatch_revocation"]["execution_stop"]["state"]
        == "stop_unconfirmed"
    )
    if already_acknowledged:
        assert db_outbox.mark_dispatched(record.id)

    with get_session_factory()() as db:
        previous = db.get(CustomerServiceAction, record.payload["github_workspace"]["action_id"])
        other_owner = User(username=uuid.uuid4().hex, password_hash="x")
        db.add(other_owner)
        db.flush()
        session = CustomerServiceSession(user_id=other_owner.id)
        db.add(session)
        db.flush()
        other_ticket = CustomerServiceTicket(
            user_id=other_owner.id,
            session_id=session.id,
            ticket_no=uuid.uuid4().hex,
            title="独立客户的下一张工单",
        )
        db.add(other_ticket)
        db.flush()
        next_action = bridge.build_action(
            db,
            ticket_id=other_ticket.id,
            user_id=other_owner.id,
            action_type=bridge.RUN_ACTION,
            target_type="github",
            target_id="next",
            request={"repository": "42433422/XCMAX"},
        )
        db.commit()

        def check_again():
            if already_acknowledged:
                return runner._claim_worker_slot(db, next_action)
            return intake.dispatch_issue_event(envelope)["ok"]

        assert not check_again()  # An ambiguous GitHub marker must not release the slot.
        db.refresh(previous)
        assert "run_id" not in bridge.json_loads(previous.result_json, {})
        workflow_runs.pop()
        assert not check_again()  # Unique identity, but still in progress.
        db.refresh(previous)
        assert bridge.json_loads(previous.result_json, {})["run_id"] == 456
        assert db.get(MacControlSyncLease, "github-worker").owner == str(previous.id)
        assert db.get(OutboxEvent, record.id).status == (
            "dispatched" if already_acknowledged else "pending"
        )

        row = {"role": "fix", "status": "dispatching", "attempt_id": "old-para-attempt"}
        payload = {**record.payload, "_team_claim": {"team": [row]}}
        event_id, _ = intake._persist_incident(
            intake.INTAKE_EVENT,
            payload,
            "customer-issue-intake",
            uuid.uuid4().hex,
            60,
            envelope["id"],
        )
        run.update(status="completed", conclusion="cancelled")
        assert not check_again()  # The VM ended; the prior durable attempt still lacks a receipt.
        row.update(status="cancelled")
        db.get(IncidentEvent, event_id).payload_json = bridge.json_dumps(payload)
        db.commit()
        assert check_again()
        if not already_acknowledged:
            assert db_outbox.mark_dispatched(record.id)
            assert runner._claim_worker_slot(db, next_action)
        runner._record_runner_submission(db, previous, "requested")
        assert not runner._save(db, previous, "running")
        db.refresh(previous)
        assert previous.status == "runner_stopped"
        assert bridge.json_loads(previous.result_json, {})["run_id"] == 456
        assert db.get(OutboxEvent, record.id).status == "dispatched"
        assert db.get(MacControlSyncLease, "github-worker").owner == str(next_action.id)
        assert db.get(CustomerServiceTicket, ticket).status == "open"
    assert posts == [
        "/repos/42433422/XCMAX/issues",
        f"/repos/42433422/XCMAX/actions/workflows/{runner.WORKFLOW}/dispatches",
    ]


def test_revocation_between_runner_ready_and_incident_publish(client, ticket, monkeypatch):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner

    admin = app.dependency_overrides[require_admin]()
    path = f"/api/customer-service/tickets/{ticket}"
    assert (
        client.post(
            f"{path}/assign", json={"assignee_id": admin.id, "reason": "接手原工单"}
        ).status_code
        == 200
    )
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        payload = {
            "ticket_id": ticket,
            "user_id": original.user_id,
            "github_workspace": {"action_id": 1},
        }

    def ready_during_revocation(_db, _payload):
        stopped = client.post(
            f"{path}/dispatch-revoke",
            json={"request_id": str(uuid.uuid4()), "note": "撤销后续新派发，保留原工单处理记录。"},
        )
        assert stopped.status_code == 200
        return True

    monkeypatch.setattr(runner, "ensure_runner", ready_during_revocation)
    monkeypatch.setattr(
        "modstore_server.incident_bus.publish",
        lambda *args, **kwargs: pytest.fail("Stale readiness must not publish another incident"),
    )
    result = intake.dispatch_issue_event({"id": "stale-ready-envelope", "data": payload})
    assert result["ok"] is False and result["skipped"] is True


def test_github_fix_receipt_is_bound_to_pushed_branch_and_commit(ticket, monkeypatch):
    from modstore_server.para_github_runner import verified_code_identity

    value = {
        "source": "executor_git_readback",
        "pushed": True,
        "branch": "devfleet/codex/test",
        "commit_sha": "a" * 40,
        "archive_sha256": "b" * 64,
    }
    snapshot = {
        "subtasks": [{"branch": value["branch"]}],
        "logs_tail": [{"content": bridge.json_dumps(value)}],
    }
    monkeypatch.setattr(bridge, "github", lambda *args: {"object": {"sha": "a" * 40}})
    assert verified_code_identity(snapshot)["commit_sha"] == "a" * 40
    monkeypatch.setattr(bridge, "github", lambda *args: {"object": {"sha": "c" * 40}})
    with pytest.raises(ValueError, match="不一致"):
        verified_code_identity(snapshot)
    snapshot["subtasks"] = [{"branch": "unrelated"}]
    with pytest.raises(ValueError, match="缺少"):
        verified_code_identity(snapshot)


def test_worker_slot_keeps_pending_jobs_in_management_until_prior_run_is_settled(
    ticket, monkeypatch
):
    from modstore_server import para_github_runner as runner

    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        actions = [
            bridge.build_action(
                db,
                ticket_id=ticket,
                user_id=original.user_id,
                action_type=bridge.RUN_ACTION,
                target_type="github",
                target_id=str(i),
                request={"repository": "42433422/XCMAX"},
            )
            for i in range(2)
        ]
        db.commit()
        assert runner._claim_worker_slot(db, actions[0])
        assert runner._claim_worker_slot(db, actions[0])
        assert not runner._claim_worker_slot(db, actions[1])  # Unknown dispatch remains owned.
        receipt = {
            "run_id": 123,
            "receipts": [{"state": "running", "requires_reconciliation": True}],
        }
        monkeypatch.setattr(bridge, "_execution", lambda *args: (receipt, []))
        monkeypatch.setattr(bridge, "github", lambda *args: {"status": "completed"})
        assert not runner._claim_worker_slot(
            db, actions[1]
        )  # Ending the VM is not task settlement.
        receipt["receipts"] = [{"state": "completed", "completed": True}]
        monkeypatch.setattr(bridge, "github", lambda *args: {"status": "in_progress"})
        assert not runner._claim_worker_slot(db, actions[1])
        monkeypatch.setattr(bridge, "github", lambda *args: {"status": "completed"})
        assert runner._claim_worker_slot(db, actions[1])
        assert actions[0].status == "runner_stopped"


def test_worker_slot_waits_for_completed_original_pr_repair_run(ticket, monkeypatch):
    from modstore_server import para_github_runner as runner
    from modstore_server.db.mac_control import MacControlSyncLease, MacControlTask

    run = {"status": "in_progress"}
    calls = []

    def github(method, path):
        calls.append((method, path))
        return run

    monkeypatch.setattr(bridge, "github", github)
    with get_session_factory()() as db:
        original = db.get(CustomerServiceTicket, ticket)
        action = bridge.build_action(
            db,
            ticket_id=ticket,
            user_id=original.user_id,
            action_type=bridge.RUN_ACTION,
            target_type="github",
            target_id="after-repair",
            request={"repository": "42433422/XCMAX"},
        )
        task_id = uuid.uuid4().hex
        db.add(
            MacControlTask(
                id=task_id,
                actor="test-repair",
                request_key=task_id,
                request_digest="a" * 64,
                request_json=bridge.json_dumps({"repository": "42433422/XCMAX"}),
                state="execution_completed",
                snapshot_json=bridge.json_dumps({"runner_intent": True, "run_id": 123}),
                created_at=0,
                updated_at=0,
            )
        )
        slot = MacControlSyncLease(id="github-worker", owner=f"repair:{task_id}", until=0)
        db.add(slot)
        db.commit()
        assert not runner._claim_worker_slot(db, action)
        assert slot.owner == f"repair:{task_id}"
        run["status"] = "completed"
        assert runner._claim_worker_slot(db, action)
        db.refresh(slot)
        assert slot.owner == str(action.id)
        assert calls == [("GET", "/repos/42433422/XCMAX/actions/runs/123")] * 2


@pytest.mark.parametrize("intent", ["product_issue", "custom_delivery"])
def test_private_prerequisite_only_publishes_reviewed_summary(client, ticket, monkeypatch, intent):
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.intent = intent
        row.evidence_json = bridge.json_dumps(
            {
                "issue_domain": "custom",
                "shared_core_prerequisite": "PRIVATE prerequisite",
            }
        )
        db.commit()
    sent = []
    monkeypatch.setattr(
        bridge,
        "github",
        lambda method, path, body=None: sent.append(body) or {"number": 124},
    )
    response = client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT)
    assert response.status_code == 200, response.text
    assert len(sent) == 1 and "PRIVATE" not in str(sent)
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        assert row.intent == intent and "PRIVATE" in row.summary


@pytest.mark.parametrize(
    "evidence",
    [
        {"shared_core_prerequisite": ""},
        {"shared_core_prerequisite": {"unsafe": "not text"}},
        {
            "shared_core_prerequisite": "host fix",
            "shared_core_prerequisite_release": "released",
        },
    ],
)
def test_private_prerequisite_rejects_missing_or_released_scope(
    client, ticket, monkeypatch, evidence
):
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.evidence_json = bridge.json_dumps({"issue_domain": "custom", **evidence})
        db.commit()
    monkeypatch.setattr(bridge, "github", lambda *a: pytest.fail("no external operation"))
    assert (
        client.post(f"/api/customer-service/tickets/{ticket}/github", json=DRAFT).status_code == 409
    )


@pytest.mark.usefixtures("isolated_publisher_stub")
def test_private_prerequisite_start_keeps_private_delivery_and_scopes_host(
    client, ticket, monkeypatch
):

    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        row.intent = "custom_delivery"
        row.evidence_json = bridge.json_dumps(
            {
                "issue_domain": "custom",
                "shared_core_prerequisite": "PRIVATE host requirement",
            }
        )
        db.commit()
    monkeypatch.setattr(
        bridge,
        "github",
        lambda method, path, body=None: {"number": 124, "state": "open"},
    )
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    captured = []
    monkeypatch.setattr(
        db_outbox,
        "enqueue",
        lambda db, kind, key, payload, **kw: captured.append(payload),
    )
    response = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 200, response.text
    assert len(captured) == 1
    assert captured[0]["intake_source"] == "private_mod_prerequisite"
    assert captured[0]["resolution"]["route"] == "shared_core"
    assert captured[0]["delivery_managed_by"] == "custom_delivery"
    assert captured[0]["github_workspace"]["issue_number"] == 124
    with get_session_factory()() as db:
        row = db.get(CustomerServiceTicket, ticket)
        assert row.intent == "custom_delivery" and "PRIVATE" in row.summary


def test_unavailable_publisher_blocks_start_and_reports_capability(client, ticket, monkeypatch):
    from modstore_server import para_github_runner as runner

    monkeypatch.setenv("PARA_GITHUB_ISOLATED_PUBLISHER", "true")
    monkeypatch.setattr(
        runner,
        "publisher_capability",
        lambda: {
            "available": False,
            "status": "blocked",
            "reason": "blocked_isolated_publisher_required",
        },
    )
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123})
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    monkeypatch.setattr(bridge, "github", lambda *args: pytest.fail("No GitHub call after block"))
    response = client.post(path + "/start", json={"request_id": str(uuid.uuid4())})
    assert response.status_code == 503
    capability = runner.publisher_capability()
    assert capability == response.json()["detail"]
    assert capability["available"] is False
    assert capability["reason"] == "blocked_isolated_publisher_required"
    assert (
        client.get("/api/customer-service/github/workspace").json()["publisher_capability"]
        == capability
    )
    assert not _pending_for_ticket(ticket)
    with get_session_factory()() as db:
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket, action_type=bridge.RUN_ACTION)
            .count()
            == 0
        )


def test_existing_queued_dispatch_becomes_durable_block_without_external_calls(
    client, ticket, monkeypatch
):
    from modstore_server import customer_issue_intake as intake
    from modstore_server import para_github_runner as runner

    request_id = str(uuid.uuid4())
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123, "state": "open"})
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    with monkeypatch.context() as permitted:
        permitted.setattr(runner, "publisher_capability", lambda: {"available": True})
        assert client.post(path + "/start", json={"request_id": request_id}).status_code == 200
    (record,) = _pending_for_ticket(ticket)
    monkeypatch.setattr(
        runner,
        "publisher_capability",
        lambda: {
            "available": False,
            "status": "blocked",
            "reason": "blocked_isolated_publisher_required",
        },
    )
    monkeypatch.setattr(
        bridge,
        "github",
        lambda *args: pytest.fail("Blocked runner must not call GitHub"),
    )
    result = intake.dispatch_issue_event(record.to_envelope())
    assert result["status"] == "blocked"
    assert result["reason"] == "blocked_isolated_publisher_required"
    with get_session_factory()() as db:
        assert runner.ensure_runner(db, record.payload) is None
        status = runner.run_status(db, request_id)
        assert status["finished"] is True
        assert status["status"] == "blocked"
        assert status["reason"] == "blocked_isolated_publisher_required"


def test_disabling_platform_pool_clears_waiting_allocation_before_dispatch(
    client, ticket, monkeypatch
):
    from modstore_server import para_github_runner as runner
    from modstore_server import para_model_admission
    from modstore_server.customer_service_tools import json_dumps, json_loads

    request_id = str(uuid.uuid4())
    monkeypatch.setattr(bridge, "github", lambda *args: {"number": 123, "state": "open"})
    monkeypatch.setattr(runner, "publisher_capability", lambda: {"available": True})
    path = f"/api/customer-service/tickets/{ticket}/github"
    assert client.post(path, json=DRAFT).status_code == 200
    assert client.post(path + "/start", json={"request_id": request_id}).status_code == 200
    (record,) = _pending_for_ticket(ticket)
    payload = record.payload
    monkeypatch.setattr(runner, "_claim_worker_slot", lambda *args: True)
    monkeypatch.setattr(
        para_model_admission, "platform_model_admission", lambda: {"status": "waiting"}
    )
    with get_session_factory()() as db:
        row = db.get(CustomerServiceAction, payload["github_workspace"]["action_id"])
        row.result_json = json_dumps({"existing": "preserved"})
        db.commit()
        assert runner.ensure_runner(db, payload) is False
        db.refresh(row)
        assert json_loads(row.result_json, {})["model_allocation"]["status"] == "waiting"
        monkeypatch.setattr(para_model_admission, "platform_model_admission", lambda: None)
        assert runner.ensure_runner(db, payload) is False
        db.refresh(row)
        assert row.status == "requested"
        assert json_loads(row.result_json, {}) == {"existing": "preserved"}
