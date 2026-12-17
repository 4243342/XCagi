"""Physical-device fencing and durable receipts across the existing Agent boundary."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from types import SimpleNamespace

import pytest
from filelock import FileLock

from app.application import computer_use as module
from app.application.computer_use import ComputerUseService


class Adapter:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {
            "success": True,
            "executed": True,
            "verified": True,
            "status": "verified",
            "steps_completed": 1,
            "observation": {
                "data_url": "data:image/png;base64,private",
                "aria_snapshot": "private",
                "width": 100,
            },
        }

    def validate(self, steps, verification):
        if steps == [{"action": "unsafe"}]:
            raise ValueError("unknown action")

    def execute(self, steps, verification, *, cancelled, **kwargs):
        self.calls.append((steps, verification))
        if cancelled():
            return {
                "success": False,
                "status": "cancelled",
                "verified": False,
                "steps_completed": 0,
            }
        return copy.deepcopy(self.result)

    def observe(self):
        return {
            "success": True,
            "data_url": "data:image/png;base64,private",
            "sha256": "a" * 64,
            "width": 100,
            "height": 200,
            "input_width": 100,
            "input_height": 200,
            "coordinate_space": "input",
        }


@pytest.fixture
def setup(tmp_path, monkeypatch):
    from app.application.agent_orchestrator import run_repository, tool_permission
    from app.infrastructure.auth import agent_mod_scope

    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setenv("XCAGI_COMPUTER_USE_USER_ID", "7")
    monkeypatch.setenv("XCAGI_COMPUTER_USE_TENANT_ID", "9")
    monkeypatch.setattr(
        agent_mod_scope,
        "_bound_actor",
        lambda context: SimpleNamespace(id=context["user_id"], tenant_id=context["tenant_id"]),
    )
    params = {
        "request_id": "receipt-1",
        "target": "browser",
        "steps": [{"action": "navigate", "url": "https://example.com"}],
        "verification": {"kind": "url", "expected": "https://example.com/"},
    }
    context = {"user_id": "7", "tenant_id": "9", "run_id": "run-1", "step_id": "step-1"}
    run = SimpleNamespace(
        status="running",
        steps=[
            SimpleNamespace(
                step_id="step-1",
                tool_id="desktop_automation",
                action="computer_execute",
                status="running",
                params=copy.deepcopy(params),
            )
        ],
        metadata={
            "runtime_context": context.copy(),
            "approval_receipt": {
                "step_id": "step-1",
                "tool_id": "desktop_automation",
                "action": "computer_execute",
                "approved_by": "reviewer",
            },
        },
    )
    repo = SimpleNamespace(
        get=lambda run_id: run if run_id == "run-1" else None,
        latest_task_control=lambda run_id: None,
    )
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repo)
    monkeypatch.setattr(tool_permission, "approval_execution_denial", lambda *args: None)
    adapter = Adapter()
    service = ComputerUseService(tmp_path / "computer-use")
    monkeypatch.setattr(service, "_browser", lambda: adapter)
    monkeypatch.setattr(service, "_desktop", lambda: adapter)
    return service, adapter, params, context, run, repo


def _legacy_fingerprint(value):
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode()).hexdigest()


@pytest.mark.parametrize(
    "value",
    [None, True, -0.0, "中文🧪", ["9", "7"], {"b": 2, "a": [1, "值"]}],
)
def test_fingerprint_preserves_legacy_digest(value):
    assert module._fingerprint(value) == _legacy_fingerprint(value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1, 2}, b"bytes"])
def test_fingerprint_preserves_legacy_rejection(value):
    with pytest.raises((TypeError, ValueError)) as legacy:
        _legacy_fingerprint(value)
    with pytest.raises(type(legacy.value)) as current:
        module._fingerprint(value)
    assert str(current.value) == str(legacy.value)


def test_legacy_fingerprint_receipt_replays_after_upgrade(setup, monkeypatch):
    service, adapter, params, context, *_ = setup
    current_fingerprint = module._fingerprint
    with monkeypatch.context() as patch:
        patch.setattr(module, "_fingerprint", _legacy_fingerprint)
        assert service.invoke("computer_execute", params, context)["verified"] is True
    owner = _legacy_fingerprint(["9", "7"])
    path = service.root / owner / f"effect-{_legacy_fingerprint(params['request_id'])}.json"
    original = path.read_bytes()
    assert json.loads(original)["fingerprint"] == _legacy_fingerprint(params)
    assert module._fingerprint is current_fingerprint

    restarted = ComputerUseService(service.root)
    monkeypatch.setattr(restarted, "_browser", lambda: adapter)
    assert restarted._owner(context) == owner
    query = {"request_id": params["request_id"]}
    assert restarted.invoke("computer_result", query, context)["verified"] is True
    assert restarted.invoke("computer_execute", params, context)["replayed"] is True
    changed = {**params, "steps": [{"action": "click", "target": {"selector": "#submit"}}]}
    assert restarted.invoke("computer_execute", changed, context)["error_code"] == (
        "computer_request_conflict"
    )
    assert len(adapter.calls) == 1
    assert path.read_bytes() == original


def test_replays_only_original_receipt_without_repeating_input(setup):
    service, adapter, params, context, *_ = setup
    assert service.invoke("computer_execute", params, context)["verified"] is True
    reloaded = ComputerUseService(service.root)
    lookup = reloaded.invoke("computer_result", {"request_id": params["request_id"]}, context)
    assert lookup["success"] and lookup["verified"]
    replay = reloaded.invoke("computer_execute", params, context)
    assert replay["replayed"] is True and replay["verified"] is True
    assert len(adapter.calls) == 1
    saved = list(service.root.rglob("effect-*.json"))[0].read_text()
    assert "data:image" not in saved and "aria_snapshot" not in saved
    assert replay["observation"]["width"] == 100


@pytest.mark.parametrize("damaged", [b"{}", b"{", b"[]", b"\xff", b'{"state":"finished"}'])
def test_unreadable_effect_cannot_repeat_input_after_restart(setup, monkeypatch, damaged):
    service, adapter, params, context, *_ = setup
    assert service.invoke("computer_execute", params, context)["verified"] is True
    path = service._path(service._owner(context), "effect", params["request_id"])
    path.write_bytes(damaged)
    restarted = ComputerUseService(service.root)
    monkeypatch.setattr(restarted, "_browser", lambda: adapter)

    query = {"request_id": params["request_id"]}
    for action, body in (
        ("computer_result", query),
        ("computer_stop", query),
        ("computer_execute", params),
    ):
        result = restarted.invoke(action, body, context)
        assert result["outcome"] == "unknown" and result["reconciliation_required"]
        assert not result["success"] and not result["verified"] and not result["retryable"]
    assert len(adapter.calls) == 1
    assert path.read_bytes() == damaged


@pytest.mark.parametrize(
    "fingerprint",
    ["", "a" * 63, "a" * 65, "g" * 64, "A" * 64],
    ids=["empty", "short", "long", "nonhex", "uppercase"],
)
def test_malformed_effect_fingerprint_requires_reconciliation(setup, fingerprint):
    service, adapter, params, context, *_ = setup
    assert service.invoke("computer_execute", params, context)["verified"]
    path = service._path(service._owner(context), "effect", params["request_id"])
    service._write(path, {**service._read(path), "fingerprint": fingerprint})
    damaged = path.read_bytes()
    restarted = ComputerUseService(service.root)

    query = {"request_id": params["request_id"]}
    for action, body in (
        ("computer_result", query),
        ("computer_stop", query),
        ("computer_execute", params),
    ):
        result = restarted.invoke(action, body, context)
        assert result["error_code"] == "computer_outcome_unknown"
        assert result["reconciliation_required"]
        assert not result["success"] and not result["verified"] and not result["retryable"]
    assert path.read_bytes() == damaged and len(adapter.calls) == 1


@pytest.mark.parametrize(
    "damage",
    [
        "unfinished", "missing_success", "other_request", "missing_request",
        "other_run", "missing_verified", "unverified",
    ],
)
def test_readback_requires_a_matching_terminal_result(setup, damage):
    service, adapter, params, context, *_ = setup
    assert service.invoke("computer_execute", params, context)["verified"] is True
    path = service._path(service._owner(context), "effect", params["request_id"])
    record = service._read(path)
    if damage == "unfinished":
        record["state"] = "running"
    elif damage == "missing_success":
        del record["result"]["success"]
    elif damage == "missing_request":
        del record["result"]["request_id"]
    elif damage == "other_request":
        record["result"]["request_id"] = "other-request"
    elif damage == "other_run":
        record["result"]["run_id"] = "other-run"
    elif damage == "missing_verified":
        del record["result"]["verified"]
    else:
        record["result"]["verified"] = False
    service._write(path, record)
    query = {"request_id": params["request_id"]}
    for action, body in (("computer_result", query), ("computer_execute", params)):
        result = service.invoke(action, body, context)
        assert result["reconciliation_required"] and not result["success"]
    assert len(adapter.calls) == 1


def test_same_request_with_changed_plan_is_never_executed(setup):
    service, adapter, params, context, *_ = setup
    service.invoke("computer_execute", params, context)
    changed = {**params, "steps": [{"action": "click", "target": {"selector": "#submit"}}]}
    assert (
        service.invoke("computer_execute", changed, context)["error_code"]
        == "computer_request_conflict"
    )
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("field", ["run_id", "step_id"])
def test_execution_receipt_cannot_complete_another_task_or_step(setup, field):
    service, adapter, params, context, *_ = setup
    assert service.invoke("computer_execute", params, context)["verified"] is True
    restarted = ComputerUseService(service.root)
    other = restarted.invoke("computer_execute", params, {**context, field: "another"})
    assert other["error_code"] == "computer_request_conflict"
    assert not other["verified"] and not other["retryable"]
    assert restarted.invoke("computer_execute", params, context)["verified"] is True
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("missing", [("run_id",), ("step_id",), ("run_id", "step_id")])
def test_incomplete_historical_binding_requires_reconciliation_on_execute(setup, missing):
    service, adapter, params, context, *_ = setup
    assert service.invoke("computer_execute", params, context)["verified"] is True
    path = service._path(service._owner(context), "effect", params["request_id"])
    original = {k: v for k, v in service._read(path).items() if k not in missing}
    service._write(path, original)

    restarted = ComputerUseService(service.root)
    result = restarted.invoke("computer_execute", params, context)
    assert result["error_code"] == "computer_outcome_unknown"
    assert result["reconciliation_required"] and not result["verified"] and not result["retryable"]
    lookup = restarted.invoke("computer_result", {"request_id": params["request_id"]}, context)
    assert lookup["receipt_state"] == "finished" and lookup["verified"] is True
    assert restarted._read(path) == original and len(adapter.calls) == 1


@pytest.mark.parametrize(
    "mutation", ["unapproved", "waiting", "wrong_step", "tampered_params", "wrong_tenant"]
)
def test_requires_persisted_matching_approved_agent_step(setup, mutation):
    service, adapter, params, context, run, _ = setup
    if mutation == "unapproved":
        run.metadata.pop("approval_receipt")
    elif mutation == "waiting":
        run.status = "waiting_user"
    elif mutation == "wrong_step":
        context["step_id"] = "other"
    elif mutation == "tampered_params":
        params["steps"] = [{"action": "click", "target": {"selector": "#delete"}}]
    else:
        run.metadata["runtime_context"]["tenant_id"] = "88"
    assert (
        service.invoke("computer_execute", params, context)["error_code"]
        == "computer_permission_denied"
    )
    assert adapter.calls == []


def test_unbound_identity_cannot_grant_desktop_by_claiming_user_id(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_COMPUTER_USE_USER_ID", "7")
    monkeypatch.setenv("XCAGI_COMPUTER_USE_TENANT_ID", "9")
    result = ComputerUseService(tmp_path).invoke(
        "computer_status", {}, {"user_id": "7", "tenant_id": "9", "approved": True}
    )
    assert result["error_code"] == "computer_permission_denied"


@pytest.mark.parametrize("changes", [{"user_id": "8"}, {"tenant_id": "8"}])
def test_receipts_are_owner_and_tenant_bound(setup, changes):
    service, adapter, params, context, *_ = setup
    service.invoke("computer_execute", params, context)
    result = service.invoke(
        "computer_result", {"request_id": params["request_id"]}, {**context, **changes}
    )
    assert result["error_code"] == "computer_permission_denied"


def test_unknown_write_receipt_survives_restart_and_is_not_replayed(setup, monkeypatch):
    service, adapter, params, context, *_ = setup

    def lost(*args, **kwargs):
        adapter.calls.append("input issued")
        raise RuntimeError("reply lost")

    monkeypatch.setattr(adapter, "execute", lost)
    result = service.invoke("computer_execute", params, context)
    assert result["reconciliation_required"] and not result["retryable"]
    replay = ComputerUseService(service.root).invoke("computer_execute", params, context)
    assert replay["replayed"] and replay["outcome"] == "unknown"
    assert len(adapter.calls) == 1


def test_started_receipt_cannot_be_reexecuted_after_crash(setup):
    service, adapter, params, context, *_ = setup
    path = service._path(service._owner(context), "effect", params["request_id"])
    service._write(path, {"state": "running", "fingerprint": module._fingerprint(params)})
    result = service.invoke("computer_execute", params, context)
    assert result["error_code"] == "computer_outcome_unknown"
    assert result["reconciliation_required"] and adapter.calls == []


def test_executed_but_unverified_is_not_business_success(setup):
    service, adapter, params, context, *_ = setup
    adapter.result.update(success=False, verified=False, status="needs_verification")
    result = service.invoke("computer_execute", params, context)
    assert result["success"] is False and result["reconciliation_required"] is True
    assert service.invoke("computer_execute", params, context)["replayed"] is True
    assert len(adapter.calls) == 1


def test_partial_first_input_is_reconciled_even_with_zero_complete_steps(setup):
    service, adapter, params, context, *_ = setup
    adapter.result = {
        "success": False,
        "verified": False,
        "status": "cancelled",
        "code": "failsafe",
        "executed": None,
        "may_have_executed": True,
        "steps_completed": 0,
    }
    result = service.invoke("computer_execute", params, context)
    assert result["reconciliation_required"] and result["outcome"] == "unknown"
    assert result["error_code"] == "failsafe"


def test_same_request_cannot_cross_target_locks(setup):
    service, adapter, params, context, *_ = setup
    path = service._path(service._owner(context), "effect", params["request_id"])
    path.parent.mkdir(parents=True)
    with FileLock(str(path) + ".lock"):
        browser = service.invoke("computer_execute", params, context)
        desktop = service.invoke("computer_execute", {**params, "target": "desktop"}, context)
    assert browser["error_code"] == desktop["error_code"] == "computer_busy"
    assert adapter.calls == []


def test_device_lease_prevents_parallel_observation(setup):
    service, adapter, params, context, *_ = setup
    service.root.mkdir()
    with FileLock(str(service.root / "device.lock")):
        assert service.invoke("computer_observe", {}, context)["error_code"] == "computer_busy"


@pytest.mark.parametrize("headful", [False, True])
def test_headful_browser_shares_the_physical_desktop_lease(setup, monkeypatch, headful):
    service, adapter, params, context, *_ = setup
    monkeypatch.setenv("XCAGI_COMPUTER_USE_HEADFUL", "1" if headful else "0")
    service.root.mkdir()
    with FileLock(str(service.root / "device.lock")):
        result = service.invoke("computer_execute", params, context)
    if headful:
        assert result["error_code"] == "computer_busy" and adapter.calls == []
    else:
        assert result["success"] is True and len(adapter.calls) == 1


def test_stale_observation_and_reuse_are_rejected(setup):
    service, adapter, params, context, run, _ = setup
    observed = service.invoke("computer_observe", {}, context)
    params.update(target="desktop", snapshot_id=observed["snapshot_id"])
    run.steps[0].params = copy.deepcopy(params)
    assert service.invoke("computer_execute", params, context)["success"] is True
    params["request_id"] = "another"
    run.steps[0].params = copy.deepcopy(params)
    result = service.invoke("computer_execute", params, context)
    assert result["error_code"] == "stale_observation"
    assert len(adapter.calls) == 1


def test_expired_observation_is_rejected_before_input(setup):
    service, adapter, params, context, run, _ = setup
    observed = service.invoke("computer_observe", {}, context)
    path = service._path(service._owner(context), "observation", observed["snapshot_id"])
    body = service._read(path)
    service._write(path, {**body, "created_at": 1})
    params.update(target="desktop", snapshot_id=observed["snapshot_id"])
    run.steps[0].params = copy.deepcopy(params)
    assert service.invoke("computer_execute", params, context)["error_code"] == "stale_observation"
    assert adapter.calls == []


def test_stop_signal_does_not_wait_for_execution_lock(setup, monkeypatch):
    service, adapter, params, context, *_ = setup
    entered, proceed = threading.Event(), threading.Event()

    def execute(*args, cancelled, **kwargs):
        entered.set()
        assert proceed.wait(5)
        return (
            {
                "success": False,
                "status": "cancelled",
                "verified": False,
                "executed": False,
                "steps_completed": 0,
            }
            if cancelled()
            else {"success": True}
        )

    monkeypatch.setattr(adapter, "execute", execute)
    outputs = []
    thread = threading.Thread(
        target=lambda: outputs.append(service.invoke("computer_execute", params, context))
    )
    thread.start()
    try:
        assert entered.wait(5)
        monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "0")
        result = service.invoke("computer_stop", {"request_id": params["request_id"]}, context)
        assert result["status"] == "stop_requested" and not result["stopped"]
    finally:
        proceed.set()
        thread.join(5)
    assert not thread.is_alive() and outputs[0]["status"] == "cancelled"


def test_task_cancel_command_is_observed_before_input(setup):
    service, adapter, params, context, run, repo = setup
    repo.latest_task_control = lambda run_id: SimpleNamespace(action="cancel")
    assert service.invoke("computer_execute", params, context)["status"] == "cancelled"


def test_terminal_receipt_write_failure_stays_unknown(setup, monkeypatch):
    service, adapter, params, context, *_ = setup
    write = service._write

    def failed_write(path, body):
        if body.get("state") == "finished":
            raise OSError("disk full")
        return write(path, body)

    monkeypatch.setattr(service, "_write", failed_write)
    result = service.invoke("computer_execute", params, context)
    assert result["error_code"] == "computer_receipt_unknown"
    assert (
        ComputerUseService(service.root).invoke("computer_execute", params, context)["outcome"]
        == "unknown"
    )
    assert len(adapter.calls) == 1


def test_host_disabled_still_allows_owned_receipt_lookup(setup, monkeypatch):
    service, adapter, params, context, *_ = setup
    service.invoke("computer_execute", params, context)
    monkeypatch.setenv("XCAGI_COMPUTER_USE_ENABLED", "0")
    assert (
        service.invoke("computer_result", {"request_id": params["request_id"]}, context)["verified"]
        is True
    )
    assert (
        service.invoke("computer_execute", {**params, "request_id": "new"}, context)["error_code"]
        == "computer_use_disabled"
    )


def test_full_browser_plan_is_validated_before_started_receipt(setup):
    service, adapter, params, context, run, _ = setup
    params["steps"] = [{"action": "unsafe"}]
    run.steps[0].params = copy.deepcopy(params)
    assert (
        service.invoke("computer_execute", params, context)["error_code"]
        == "computer_params_invalid"
    )
    assert not list(service.root.rglob("effect-*.json")) and adapter.calls == []


def test_catalog_declares_approval_no_automatic_input_retry():
    from pathlib import Path

    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    spec = get_tool_action_spec("desktop_automation", "computer_execute")
    assert spec.risk == "high" and not spec.idempotent and spec.retry["max_attempts"] == 1
    source = Path(__file__).resolve().parents[1] / "config/risk_actions.registry.json"
    registry = json.loads(source.read_text())
    policy = registry["tools"]["desktop_automation"]["actions"]["computer_execute"]
    assert policy["approval"] == "desktop_session" and policy["requires_write_approval"] is True


@pytest.mark.parametrize("truncated", [False, True])
def test_control_observation_binds_only_eligible_ids_in_original_receipt(
    setup, monkeypatch, truncated
):
    service, adapter, params, context, run, _ = setup
    screenshot = adapter.observe()
    tree = {
        "window_handle": 301,
        "process_id": 22,
        "truncated": truncated,
        "controls": [
            {
                "automation_id": "save",
                "name": "private label",
                "control_type": "Button",
                "enabled": True,
            },
            {"automation_id": "off", "control_type": "Button", "enabled": False},
            {"automation_id": "edit", "control_type": "Edit", "enabled": True},
        ],
    }

    def observe(*, include_controls):
        assert include_controls is True
        return {**screenshot, "native_controls": tree}

    monkeypatch.setattr(adapter, "observe", observe)
    observed = service.invoke("computer_observe", {"include_controls": True}, context)
    assert observed["native_controls"] == tree
    snapshot_path = service._path(service._owner(context), "observation", observed["snapshot_id"])
    saved = json.loads(snapshot_path.read_text())
    assert "private label" not in snapshot_path.read_text()
    if truncated:
        assert "button_ids" not in saved
    else:
        assert (saved["window_handle"], saved["process_id"], saved["button_ids"]) == (
            301,
            22,
            ["save"],
        )

    params.update(
        target="desktop",
        snapshot_id=observed["snapshot_id"],
        steps=[{"action": "invoke_button", "automation_id": "save"}],
    )
    run.steps[0].params = copy.deepcopy(params)
    run.metadata.pop("approval_receipt")
    assert (
        service.invoke("computer_execute", params, context)["error_code"]
        == "computer_permission_denied"
    )
    assert adapter.calls == []


@pytest.mark.parametrize(
    "params", [{"include_controls": "true"}, {"window_handle": 3}, {"include_controls": 1}]
)
def test_native_observe_rejects_unrecognised_parameters(setup, params):
    service, _, _, context, *_ = setup
    assert (
        service.invoke("computer_observe", params, context)["error_code"]
        == "computer_params_invalid"
    )


def test_grounded_recovery_requires_new_snapshot_request_and_approval(setup, monkeypatch):
    from app.desktop_automation.control_grounding import bind_text_target

    service, adapter, params, context, run, _ = setup
    query = "private unique label"
    view = {
        **adapter.observe(),
        "grounding": {
            "source": "local_ocr",
            "status": "candidate",
            "coordinate_space": "input",
            "candidate": {"x": 12, "y": 21},
        },
    }
    monkeypatch.setattr(adapter, "observe", lambda **opts: copy.deepcopy(view))
    original = service.invoke("computer_observe", {"grounding_query": query}, context)
    params.update(
        target="desktop",
        snapshot_id=original["snapshot_id"],
        steps=[{"action": "click_text", "text": query}],
    )
    del params["verification"]
    run.steps[0].params = copy.deepcopy(params)
    moved = {**view, "sha256": "b" * 64}
    adapter.result = {
        "code": "stale_observation",
        "executed": False,
        "may_have_executed": False,
        "success": False,
        "steps_completed": 0,
        "fresh_observation": moved,
    }
    receipt = service.invoke("computer_execute", params, context)
    replacement_id = receipt["recovery"]["snapshot_id"]
    assert receipt["executed"] is False and replacement_id != original["snapshot_id"]
    assert "fresh_observation" not in receipt
    replacement = service._read(
        service._path(service._owner(context), "observation", replacement_id)
    )
    assert replacement["text_target"] == bind_text_target(query, moved)
    assert query not in str(replacement)
    assert receipt["recovery"]["data_url"] == moved["data_url"]
    replay = service.invoke("computer_execute", params, context)
    assert (
        "data_url" not in replay["recovery"] and replay["recovery"]["snapshot_id"] == replacement_id
    )
    params.update(request_id="new-request", snapshot_id=replacement_id)
    assert (
        service.invoke("computer_execute", params, context)["error_code"]
        == "computer_permission_denied"
    )
    assert len(adapter.calls) == 1
    run.steps[0].params = copy.deepcopy(params)
    adapter.result = {"executed": True, "verified": False, "success": False, "steps_completed": 1}
    assert service.invoke("computer_execute", params, context)["executed"] is True
    assert len(adapter.calls) == 2


def test_recovery_snapshot_failure_does_not_strand_original_receipt(setup, monkeypatch):
    service, adapter, params, context, run, _ = setup
    observed = service.invoke("computer_observe", {}, context)
    params.update(
        target="desktop",
        snapshot_id=observed["snapshot_id"],
        steps=[{"action": "click_text", "text": "submit"}],
    )
    run.steps[0].params = copy.deepcopy(params)
    adapter.result = {
        "success": False,
        "code": "stale_observation",
        "status": "stale_observation",
        "executed": False,
        "verified": False,
        "steps_completed": 0,
        "fresh_observation": adapter.observe(),
    }

    def lost_snapshot(*_args):
        raise OSError("disk full during fresh observation")

    monkeypatch.setattr(service, "_save_observation", lost_snapshot)
    result = service.invoke("computer_execute", params, context)
    assert result["error_code"] == "stale_observation"
    assert result["executed"] is False and not result.get("recovery")
    replay = ComputerUseService(service.root).invoke(
        "computer_result", {"request_id": params["request_id"]}, context
    )
    assert replay["receipt_state"] == "finished"
    assert replay["error_code"] == "stale_observation"
    assert len(adapter.calls) == 1
