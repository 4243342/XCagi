"""HTTP-level ACK loss, original-request readback and remaining fleet work."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from app.application.super_employee import canonical
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_super_employee_canonical import core as core
from tests.test_application.test_super_employee_canonical_para import approve_queued
from tests.test_application.test_super_employee_dispatch_recovery import _ack, _service


@pytest.fixture
def approved(core, monkeypatch):
    """Reach the native transport through the original real SQL approval and worker."""

    def submit(service, options, *, on_native_return=None):
        message = "修复登录问题"
        context = {**core.context, **options, "force_cli_direct": False}
        monkeypatch.setattr(canonical, "external_service", lambda tool: service)
        initial = service.invoke(user_id=core.actor.user_id, message=message, context=context)
        assert initial["execution_state"] == "waiting_approval"
        assert (
            service._messages.read_dispatch_request(core.actor.user_id, options["request_id"])
            is None
        )
        if on_native_return is not None:
            native = service._invoke_native

            def observe_attempt(**bound):
                result = native(**bound)
                # Fault injection stays in this running worker's original call.
                return on_native_return(result, bound)

            monkeypatch.setattr(service, "_invoke_native", observe_attempt)
        run = approve_queued(core, initial)
        assert len(run.tool_calls) == run.steps[0].attempt_count == 1
        return run.tool_calls[0].output["external_receipt"]

    return submit


def receipt(body, index):
    payload = {key: value for key, value in body.items() if key != "client_request_id"}
    return {
        "task": {"id": "task-original", "status": "running"},
        "subtask": {
            "id": f"sub-{index}",
            "task_id": "task-original",
            "device_id": body["device_id"],
        },
        "request": {
            "client_request_id": body["client_request_id"],
            "payload_sha256": hashlib.sha256(
                json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest(),
        },
    }


def server(tmp_path, monkeypatch, *, devices=1, lost_index=1):
    created = {}
    state = {"available": False}

    def submit(request):
        body = json.loads(request.content)
        key = body["client_request_id"]
        assert key not in created, "replayed a device dispatch"
        result = receipt(body, len(created) + 1)
        created[key] = (body, result)
        if len(created) == lost_index:
            raise httpx.ReadTimeout("server committed, acknowledgement lost", request=request)
        return httpx.Response(200, json=result)

    def read(request):
        if not state["available"]:
            return httpx.Response(404, json={"error": "request_not_found"})
        key = request.url.path.rsplit("/", 1)[-1]
        result = deepcopy(created[key][1])
        if mutate := state.get("mutate"):
            mutate(result)
        return httpx.Response(200, json=result)

    create, requests = _service(
        tmp_path, monkeypatch, submit, devices=devices, receipt_handler=read
    )
    return create, requests, created, state


def test_fresh_service_recovers_first_ack_from_original_key_without_post(
    tmp_path, monkeypatch, approved, core
):
    create, requests, created, state = server(tmp_path, monkeypatch)
    context = {"request_id": "lost-first-ack", "mode": "code"}
    result = approved(create(), context)
    assert result["dispatch"]["status"] == "dispatch_unknown"
    state["available"] = True
    # Reading history is the existing polling consumer, including after restart.
    messages = create().list_messages(user_id=core.actor.user_id)
    row = next(item for item in messages if item["role"] == "system")
    assert row["task_id"] == "task-original" and row["status"] == "running"
    recovered = create().read_dispatch_receipt(
        user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
    )
    assert recovered["dispatch"]["task_id"] == "task-original"
    assert len(created) == requests.count(("POST", "para.test", "/api/tasks")) == 1
    assert not any(host == "hook.test" for _, host, _ in requests)


def test_second_ack_readback_keeps_both_original_subtasks(tmp_path, monkeypatch, approved, core):
    create, requests, created, state = server(tmp_path, monkeypatch, devices=2, lost_index=2)
    context = {"request_id": "lost-second-ack", "mode": "code", "para_tier": 2}
    first = approved(create(), context)
    assert len(first["dispatch"]["devices"]) == 1
    state["available"] = True
    replay = create().read_dispatch_receipt(
        user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
    )
    assert replay["dispatch"]["accepted"] is True
    assert [item["subtask_id"] for item in replay["dispatch"]["devices"]] == ["sub-1", "sub-2"]
    assert len(created) == requests.count(("POST", "para.test", "/api/tasks")) == 2


def test_read_only_recovery_never_dispatches_remaining_devices(
    tmp_path, monkeypatch, approved, core
):
    create, requests, created, state = server(tmp_path, monkeypatch, devices=2)
    context = {"request_id": "partly-sent", "mode": "code", "para_tier": 2}

    def restart_within_approved_attempt(first, bound):
        outbox = Path(first["dispatch"]["outbox_path"])
        original = json.loads(outbox.read_text(encoding="utf-8"))
        pending = original.pop("dispatch_receipt")
        assert pending["status"] == "dispatch_unknown"
        state["available"] = True
        before = len(requests)
        result = create().read_dispatch_receipt(
            user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
        )
        assert result["dispatch"]["status"] == "dispatch_pending"
        assert result["dispatch"]["accepted"] is False
        assert result["dispatch"]["reconciliation_required"] is False
        assert requests[before:] == [
            ("GET", "para.test", f"/api/tasks/by-request/{pending['pending_request_id']}"),
            ("GET", "para.test", "/api/tasks/task-original"),
        ]
        saved = json.loads(outbox.read_text(encoding="utf-8"))
        reconciled = saved.pop("dispatch_receipt")
        assert saved == original
        assert reconciled["status"] == "dispatch_pending"
        assert reconciled["accepted"] is False
        assert reconciled["reconciliation_required"] is False
        assert reconciled["task_id"] == "task-original"
        assert [(row["device_id"], row["subtask_id"]) for row in reconciled["devices"]] == [
            ("device-0", "sub-1")
        ]
        assert "pending_request_id" not in reconciled
        assert reconciled["plan"] == pending["plan"]
        assert reconciled["plan_sha256"] == pending["plan_sha256"]
        assert len(created) == 1
        # An authorized continuation sends only the previously unsent frozen plan.
        monkeypatch.setenv("MODSTORE_PARA_BASE_BRANCH", "different-after-restart")
        return create()._invoke_native(**bound)

    resumed = approved(create(), context, on_native_return=restart_within_approved_attempt)
    assert resumed["dispatch"]["accepted"] is True
    bodies = [entry[0] for entry in created.values()]
    assert [body["device_id"] for body in bodies] == ["device-0", "device-1"]
    assert bodies[1]["task_id"] == "task-original"
    assert bodies[1]["branch"] == bodies[0]["branch"]
    assert requests.count(("POST", "para.test", "/api/tasks")) == 2


@pytest.mark.parametrize("field", ["client_request_id", "payload_sha256", "task_id", "device_id"])
def test_mismatched_original_receipt_stays_unknown(tmp_path, monkeypatch, field, approved, core):
    create, requests, created, state = server(tmp_path, monkeypatch)
    context = {"request_id": f"bad-receipt-{field}", "mode": "code"}
    first = approved(create(), context)
    state["available"] = True
    state["mutate"] = lambda value: value[
        "request" if field in {"client_request_id", "payload_sha256"} else "subtask"
    ].update({field: "unrelated"})
    result = create().read_dispatch_receipt(
        user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
    )
    assert result["dispatch"]["status"] == "dispatch_unknown"
    assert not result["dispatch"]["accepted"]
    assert len(created) == requests.count(("POST", "para.test", "/api/tasks")) == 1
    original = Path(first["dispatch"]["outbox_path"]).read_bytes()
    observed = create().read_dispatch_receipt(
        user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
    )
    assert observed["dispatch"]["status"] == "dispatch_unknown"
    assert observed["dispatch"]["reconciliation_required"] is True
    assert Path(first["dispatch"]["outbox_path"]).read_bytes() == original
    assert len(created) == requests.count(("POST", "para.test", "/api/tasks")) == 1


def test_another_local_user_cannot_reconcile_original_request(
    tmp_path, monkeypatch, approved, core
):
    create, requests, _, state = server(tmp_path, monkeypatch)
    initial = approved(create(), {"request_id": "owner-bound", "mode": "code"})
    assert initial["dispatch"]["status"] == "dispatch_unknown"
    assert requests.count(("POST", "para.test", "/api/tasks")) == 1
    state["available"] = True
    before = len(requests)
    assert (
        create().read_dispatch_receipt(
            user_id=core.actor.user_id + 1, request_id="owner-bound", task_id=""
        )
        is None
    )
    assert len(requests) == before


@pytest.mark.parametrize("version", [None, 0, 2, True, "1"])
def test_old_server_is_blocked_before_dispatch_and_can_resume_after_upgrade(
    tmp_path, monkeypatch, version, approved
):
    create, requests = _service(tmp_path, monkeypatch, _ack, recovery_version=version)
    context = {"request_id": f"requires-{type(version).__name__}-{version}", "mode": "code"}

    def upgrade_in_approved_attempt(result, bound):
        assert result["dispatch"]["status"] == "dispatch_error"
        assert result["dispatch"]["queued"] is False
        assert result["dispatch"]["reason"] == "para_original_request_recovery_unavailable"
        assert not any(method == "POST" for method, _, _ in requests)
        upgraded, upgraded_requests = _service(tmp_path, monkeypatch, _ack)
        resumed = upgraded()._invoke_native(**bound)
        assert resumed["dispatch"]["accepted"] is True
        assert upgraded_requests.count(("POST", "para.test", "/api/tasks")) == 1
        return resumed

    assert approved(create(), context, on_native_return=upgrade_in_approved_attempt)["dispatch"][
        "accepted"
    ]


@pytest.mark.parametrize("field", ["client_request_id", "payload_sha256", "task_id", "device_id"])
def test_first_post_must_return_bound_original_receipt(
    tmp_path, monkeypatch, field, approved, core
):
    def submit(request):
        value = _ack(request).json()
        value["request" if field in {"client_request_id", "payload_sha256"} else "subtask"][
            field
        ] = "unrelated"
        return httpx.Response(200, json=value)

    create, requests = _service(tmp_path, monkeypatch, submit)
    context = {"request_id": f"bad-initial-ack-{field}", "mode": "code"}
    original = approved(create(), context)
    observed = create().read_dispatch_receipt(
        user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
    )
    for result in (original, observed):
        assert result["dispatch"]["status"] == "dispatch_unknown"
        assert not result["dispatch"]["accepted"]
    assert requests.count(("POST", "para.test", "/api/tasks")) == 1


def test_restart_after_last_device_ack_only_finalizes_original_receipt(
    tmp_path, monkeypatch, approved, core
):
    create, requests = _service(tmp_path, monkeypatch, _ack)
    first = create()
    persist = first._dispatching._persist_receipt

    def stop_before_accepted(request, result):
        if result.get("status") == "accepted":
            raise SystemExit("last acknowledgement saved, final projection not yet saved")
        return persist(request, result)

    monkeypatch.setattr(first._dispatching, "_persist_receipt", stop_before_accepted)
    context = {"request_id": "last-ack-saved", "mode": "code"}
    with pytest.raises(SystemExit):
        approved(first, context)
    resumed = create().read_dispatch_receipt(
        user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
    )
    assert resumed["dispatch"]["accepted"] is True
    assert resumed["dispatch"]["devices"][0]["subtask_id"] == "sub-1"
    assert requests.count(("POST", "para.test", "/api/tasks")) == 1


@pytest.mark.parametrize("device_count,confirmed", [(2, 1), (3, 1), (3, 2)])
def test_restart_after_intermediate_device_ack_resumes_only_unsent_suffix(
    tmp_path, monkeypatch, approved, core, device_count, confirmed
):
    create, requests, created, _ = server(tmp_path, monkeypatch, devices=device_count, lost_index=0)
    first = create()
    persist = first._dispatching._persist_receipt
    native = first._invoke_native
    context = {
        "request_id": f"intermediate-ack-{device_count}-{confirmed}",
        "mode": "code",
        "para_tier": 2,
        "max_devices": device_count,
    }

    def stop_after_ack(request, result):
        saved = persist(request, result)
        if (
            result.get("status") == "dispatching"
            and not result.get("pending_request_id")
            and len(result.get("devices", [])) == confirmed
        ):
            raise SystemExit("intermediate acknowledgement saved")
        return saved

    def restart_within_approved_attempt(**bound):
        with pytest.raises(SystemExit, match="intermediate acknowledgement saved"):
            native(**bound)
        original = first._messages.read_dispatch_request(core.actor.user_id, context["request_id"])
        saved = original["dispatch_receipt"]
        assert saved["status"] == "dispatching"
        assert "pending_request_id" not in saved
        assert len(saved["devices"]) == confirmed == len(created)
        for _ in range(2):
            observed = create().read_dispatch_receipt(
                user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
            )
            assert observed["dispatch"]["status"] == "dispatch_pending"
            assert observed["dispatch"]["accepted"] is False
            assert observed["dispatch"]["reconciliation_required"] is False
            assert len(created) == confirmed
        reconciled = first._messages.read_dispatch_request(
            core.actor.user_id, context["request_id"]
        )["dispatch_receipt"]
        assert reconciled["plan"] == saved["plan"]
        assert reconciled["plan_sha256"] == saved["plan_sha256"]
        assert reconciled["devices"] == saved["devices"]
        assert reconciled["task_id"] == saved["task_id"]
        monkeypatch.setenv("MODSTORE_PARA_BASE_BRANCH", "changed-after-restart")
        return create()._invoke_native(**bound)

    monkeypatch.setattr(first._dispatching, "_persist_receipt", stop_after_ack)
    monkeypatch.setattr(first, "_invoke_native", restart_within_approved_attempt)
    final = approved(first, context)
    assert final["dispatch"]["accepted"] is True
    bodies = [entry[0] for entry in created.values()]
    assert [body["device_id"] for body in bodies] == [
        f"device-{index}" for index in range(device_count)
    ]
    assert all(body["task_id"] == "task-original" for body in bodies[1:])
    assert all(body["branch"] == bodies[0]["branch"] for body in bodies)
    assert requests.count(("POST", "para.test", "/api/tasks")) == device_count
    assert not any(host == "hook.test" for _, host, _ in requests)


@pytest.mark.parametrize(
    "status,version",
    [(200, None), (200, 0), (200, 2), (200, True), (200, "1"), (503, None), (429, None), (0, None)],
)
def test_resume_health_failure_keeps_frozen_ack(
    tmp_path, monkeypatch, approved, core, status, version
):
    create, requests, created, state = server(tmp_path, monkeypatch, devices=2)
    request_id = f"health-after-ack-{status}-{version}"
    context = {"request_id": request_id, "mode": "code", "para_tier": 2}

    def resume_after_health_failure(first, bound):
        assert first["dispatch"]["status"] == "dispatch_unknown"
        state["available"] = True
        observed = create().read_dispatch_receipt(
            user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
        )
        assert observed["dispatch"]["status"] == "dispatch_pending"
        path = Path(first["dispatch"]["outbox_path"])
        original = json.loads(path.read_text(encoding="utf-8"))["dispatch_receipt"]
        assert len(original["devices"]) == len(created) == 1
        original_get = httpx.Client.get

        def get(client, url, *args, **kwargs):
            if str(url).endswith("/api/health"):
                req = httpx.Request("GET", url)
                if status == 0:
                    raise httpx.ConnectTimeout("health unavailable", request=req)
                return httpx.Response(
                    status, json={"task_request_recovery_version": version}, request=req
                )
            return original_get(client, url, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(httpx.Client, "get", get)
            blocked = create()._invoke_native(**bound)["dispatch"]
            assert blocked["status"] == "dispatch_pending"
            assert blocked["accepted"] is blocked["safe_to_fallback"] is False
            assert blocked["reason"]
            saved = json.loads(path.read_text(encoding="utf-8"))["dispatch_receipt"]
            for key in ("request_id", "task_id", "devices", "plan", "plan_sha256", "para_tier"):
                assert saved[key] == original[key]
            read_only = create().read_dispatch_receipt(
                user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
            )
            assert read_only["dispatch"]["status"] == "dispatch_pending"
            assert len(created) == requests.count(("POST", "para.test", "/api/tasks")) == 1

        return create()._invoke_native(**bound)

    final = approved(create(), context, on_native_return=resume_after_health_failure)
    assert final["dispatch"]["accepted"] is True
    bodies = [entry[0] for entry in created.values()]
    assert [body["device_id"] for body in bodies] == ["device-0", "device-1"]
    assert bodies[1]["task_id"] == "task-original"
    assert requests.count(("POST", "para.test", "/api/tasks")) == 2
    assert not any(host == "hook.test" for _, host, _ in requests)


@pytest.mark.parametrize(
    "error_type", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]
)
@pytest.mark.parametrize("failed_index", [2, 3])
def test_confirmed_prefix_not_sent_resumes_original_suffix(
    tmp_path, monkeypatch, approved, core, error_type, failed_index
):
    created, attempts = {}, []

    def submit(request):
        body = json.loads(request.content)
        attempts.append(body)
        if len(attempts) == failed_index:
            raise error_type("connection not established", request=request)
        key = body["client_request_id"]
        assert key not in created
        result = receipt(body, len(created) + 1)
        created[key] = (body, result)
        return httpx.Response(200, json=result)

    create, requests = _service(tmp_path, monkeypatch, submit, devices=3)
    context = {
        "request_id": f"not-sent-{error_type.__name__}-{failed_index}",
        "mode": "code",
        "para_tier": 2,
        "max_devices": 3,
    }

    def restart(first, bound):
        saved = first["dispatch"]
        assert saved["status"] == "dispatch_pending"
        assert not saved["safe_to_fallback"] and not saved["reconciliation_required"]
        failed = attempts[-1]
        assert saved["not_sent"] == {
            "error_type": error_type.__name__,
            "client_request_id": failed["client_request_id"],
            "payload_sha256": receipt(failed, 0)["request"]["payload_sha256"],
            "device_id": failed["device_id"],
        }
        assert "pending_request_id" not in saved
        assert len(saved["devices"]) == len(created) == failed_index - 1
        for _ in range(2):
            observed = create().read_dispatch_receipt(
                user_id=core.actor.user_id, request_id=context["request_id"], task_id=""
            )["dispatch"]
            assert observed["status"] == "dispatch_pending"
            durable = create()._messages.read_dispatch_request(
                core.actor.user_id, context["request_id"]
            )["dispatch_receipt"]
            for field in ("plan", "plan_sha256", "devices", "task_id", "not_sent"):
                assert durable[field] == saved[field]
            assert len(attempts) == failed_index
        monkeypatch.setenv("MODSTORE_PARA_BASE_BRANCH", "changed-after-restart")
        return create()._invoke_native(**bound)

    final = approved(create(), context, on_native_return=restart)
    assert final["dispatch"]["accepted"] is True
    bodies = [body for body, _ in created.values()]
    assert [body["device_id"] for body in bodies] == ["device-0", "device-1", "device-2"]
    assert attempts[failed_index] == attempts[failed_index - 1]
    assert all(body["task_id"] == "task-original" for body in bodies[1:])
    assert len({body["branch"] for body in bodies}) == 1
    assert requests.count(("POST", "para.test", "/api/tasks")) == 4
    assert not any(host == "hook.test" for _, host, _ in requests)


def test_not_sent_evidence_write_failure_keeps_unknown_intent(tmp_path, monkeypatch):
    posts = []

    def submit(request):
        posts.append(json.loads(request.content))
        if len(posts) == 2:
            raise httpx.ConnectError("not connected", request=request)
        return _ack(request)

    create, requests = _service(tmp_path, monkeypatch, submit, devices=2)
    first = create()
    persist = first._dispatching._outbox

    def fail_evidence(request, **kwargs):
        if request["dispatch_receipt"].get("not_sent"):
            raise OSError("evidence storage unavailable")
        return persist(request, **kwargs)

    monkeypatch.setattr(first._dispatching, "_outbox", fail_evidence)
    bound = {
        "user_id": 7,
        "message": "修复登录问题",
        "context": {
            "request_id": "not-sent-write-failed",
            "mode": "code",
            "para_tier": 2,
        },
    }
    initial = first._invoke_native(**bound)["dispatch"]
    assert initial["status"] == "dispatch_unknown"
    assert initial["pending_request_id"] == posts[1]["client_request_id"]
    assert "not_sent" not in initial
    resumed = create()._invoke_native(**bound)["dispatch"]
    assert resumed["status"] == "dispatch_unknown"
    assert requests.count(("POST", "para.test", "/api/tasks")) == 2
    assert not any(host == "hook.test" for _, host, _ in requests)


def test_resumed_not_sent_evidence_failure_keeps_latest_confirmed_prefix(tmp_path, monkeypatch):
    posts, created = [], []

    def submit(request):
        body = json.loads(request.content)
        posts.append(body)
        if len(posts) in {2, 4}:
            raise httpx.ConnectTimeout("not connected", request=request)
        created.append(body)
        return httpx.Response(200, json=receipt(body, len(created)))

    create, requests = _service(tmp_path, monkeypatch, submit, devices=3)
    bound = {
        "user_id": 7,
        "message": "修复登录问题",
        "context": {
            "request_id": "resumed-evidence-write-failed",
            "mode": "code",
            "para_tier": 2,
            "max_devices": 3,
        },
    }
    assert create()._invoke_native(**bound)["dispatch"]["status"] == "dispatch_pending"
    resumed = create()
    persist = resumed._dispatching._outbox

    def fail_evidence(request, **kwargs):
        if request["dispatch_receipt"].get("not_sent"):
            raise OSError("evidence storage unavailable")
        return persist(request, **kwargs)

    monkeypatch.setattr(resumed._dispatching, "_outbox", fail_evidence)
    result = resumed._invoke_native(**bound)["dispatch"]
    assert result["status"] == "dispatch_unknown"
    assert result["pending_request_id"] == posts[-1]["client_request_id"]
    assert [row["subtask_id"] for row in result["devices"]] == ["sub-1", "sub-2"]
    assert "not_sent" not in result
    assert create()._invoke_native(**bound)["dispatch"]["status"] == "dispatch_unknown"
    assert requests.count(("POST", "para.test", "/api/tasks")) == 4
    assert [body["device_id"] for body in created] == ["device-0", "device-1"]


@pytest.mark.parametrize("poll_before_resume", [False, True])
@pytest.mark.parametrize("failed_write", ["device_ack", "accepted"])
def test_resumed_ack_write_failure_never_resends_confirmed_device(
    tmp_path, monkeypatch, poll_before_resume, failed_write
):
    create, requests, saved, state = server(tmp_path, monkeypatch, devices=2)
    bound = {
        "user_id": 7,
        "message": "修复登录问题",
        "context": {"request_id": "resume-write-loss", "mode": "code", "para_tier": 2},
    }
    assert create()._invoke_native(**bound)["dispatch"]["status"] == "dispatch_unknown"
    state["available"] = True
    if poll_before_resume:
        observed = create().read_dispatch_receipt(
            user_id=7, request_id="resume-write-loss", task_id=""
        )
        assert observed["dispatch"]["status"] == "dispatch_pending"
    resumed = create()
    persist = resumed._dispatching._outbox
    failed = False

    def fail_once(request, **kwargs):
        nonlocal failed
        row = request["dispatch_receipt"]
        target = "accepted" if failed_write == "accepted" else "dispatching"
        if not failed and row["status"] == target and len(row.get("devices", [])) == 2:
            failed = True
            # The service polls while projecting history, before returning.
            state["available"] = False
            raise OSError("transient outbox write failure")
        return persist(request, **kwargs)

    monkeypatch.setattr(resumed._dispatching, "_outbox", fail_once)
    result = resumed._invoke_native(**bound)["dispatch"]
    assert failed and len(saved) == 2
    if failed_write == "device_ack":
        assert result["status"] == "dispatch_unknown"
        blocked = create()._invoke_native(**bound)["dispatch"]
        assert blocked["pending_request_id"] == list(saved)[-1]
        assert blocked["accepted"] is blocked["safe_to_fallback"] is False
    state["available"] = True
    final = create()._invoke_native(**bound)["dispatch"]
    assert requests.count(("POST", "para.test", "/api/tasks")) == 2
    assert final["accepted"] is True
    assert [row["subtask_id"] for row in final["devices"]] == ["sub-1", "sub-2"]
    assert not any(host == "hook.test" for _, host, _ in requests)
