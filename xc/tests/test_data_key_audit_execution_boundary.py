"""Isolated execution-boundary regression; no production credentials or data."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from app.infrastructure.mods.state_lock import state_lock
from app.mod_sdk import data_key_audit as bridge

ROOT = Path(__file__).resolve().parents[1]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def boundary(monkeypatch, tmp_path):
    payload = {"csv_text": "id\n1\n1\n \n", "key_columns": ["id"]}
    actor = {"tenant_id": "A", "_actor_authorization": {"mod_id": "", "session_row_id": 1}}
    control = SimpleNamespace(
        owner="tenant:A", allowed=True, ready=True, imports=0, reads=0, receipt_override=None,
        employee_installed=True,
    )
    directory = tmp_path / "receipt"
    directory.mkdir()
    employee_directory = tmp_path / "employee-receipt"
    employee_directory.mkdir()

    def verify_employee(_):
        if not control.employee_installed:
            raise PermissionError("employee not installed")

    monkeypatch.setattr(bridge, "_verified_employee", verify_employee)
    audit = load("mods/tools/xcagi-data-key-audit/backend/audit.py", "audit_boundary")
    worker = load(
        "mods/_employees/data-key-audit-employee/backend/employees/data_key_audit_employee.py",
        "audit_worker_boundary",
    )

    def stub(name, **attrs):
        module = ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    class Denied(ValueError):
        pass

    def check(context, *, required_mod_ids):
        assert required_mod_ids in {(bridge.MODULE_ID,), (bridge.MODULE_ID, bridge.EMPLOYEE_ID)}
        if not control.allowed:
            raise Denied("revoked")
        return SimpleNamespace(tenant_id="A", id="user")

    def read(mod_id, *, mods_root=None):
        control.reads += 1
        return {
            "owner_scope": control.owner,
            "requires_restart": not control.ready,
            "runtime_status": "running",
            "installed_root": str(tmp_path / "installed"),
        }

    def import_backend(root, mod_id, stem):
        control.imports += 1
        assert root == str(tmp_path / "installed")
        # Actual OS lock, not a mocked context manager: a writer cannot enter.
        with pytest.raises(BlockingIOError):
            with state_lock(directory):
                pytest.fail("installation writer entered during audit")
        if control.receipt_override is not None:
            return SimpleNamespace(audit=control.receipt_override)
        return audit

    stub(
        "app.infrastructure.auth.agent_mod_scope",
        AgentModAuthorizationError=Denied,
        _bound_actor=check,
    )
    stub(
        "app.infrastructure.mods.install_receipts",
        _root=lambda _: tmp_path,
        _state_dir=lambda _, mid: employee_directory if mid == bridge.EMPLOYEE_ID else directory,
        state_lock=state_lock,
        read_verified_install=read,
    )
    stub("app.mod_sdk.mods_bus", import_mod_backend_py=import_backend)
    stub("app.fastapi_routes.domains.agent.route_support", request_runtime_context=lambda _: actor)
    return SimpleNamespace(
        payload=payload, actor=actor, control=control, directory=directory,
        employee_directory=employee_directory, worker=worker, audit=audit,
    )


def test_http_consumes_single_authorized_receipt_and_audits(boundary):
    result = bridge.audit_request(None, boundary.payload)
    assert result["duplicate_groups"] == [[1, 2]]
    assert result["missing_key_records"] == [3]
    assert result["source_modified"] is False
    assert boundary.control.reads == boundary.control.imports == 1


@pytest.mark.parametrize("change", ["owner", "allowed", "ready", "employee_installed"])
def test_employee_reauthorizes_after_admission(boundary, change):
    assert bridge.employee_admission_denial(bridge.EMPLOYEE_ID, boundary.actor) is None
    setattr(boundary.control, change, "tenant:B" if change == "owner" else False)
    result = boundary.worker.run(
        boundary.payload, {"run_data_key_audit": bridge.employee_audit_runner(boundary.actor)}
    )
    assert result["ok"] is False
    assert result["items"] == []
    assert result["error_code"] == "tool_permission_denied"
    assert boundary.control.imports == 0


def test_employee_real_result_and_missing_host_callback(boundary):
    missing = boundary.worker.run(boundary.payload, {})
    assert missing["ok"] is False and missing["error_code"] == "tool_permission_denied"
    result = boundary.worker.run(
        boundary.payload, {"run_data_key_audit": bridge.employee_audit_runner(boundary.actor)}
    )
    assert result["ok"] and result["items"][0]["verdict"] == "review_required"
    assert boundary.control.reads == boundary.control.imports == 1


def test_http_lock_busy_is_retryable_without_import(boundary):
    with state_lock(boundary.directory):
        with pytest.raises(bridge.HTTPException) as exc:
            bridge.audit_request(None, boundary.payload)
    assert exc.value.status_code == 503
    assert boundary.control.imports == 0
    assert bridge.audit_request(None, boundary.payload)["verdict"] == "review_required"


def test_http_other_tenant_install_is_denied(boundary):
    boundary.control.owner = "tenant:B"
    with pytest.raises(bridge.HTTPException) as exc:
        bridge.audit_request(None, boundary.payload)
    assert exc.value.status_code == 403
    assert boundary.control.imports == 0


@pytest.mark.parametrize("handler", ["specialized", " specialized "])
def test_employee_admission_rejects_specialized_dispatch(boundary, handler):
    result = bridge.employee_admission_denial(
        bridge.EMPLOYEE_ID, boundary.actor, payload={"handler": handler}
    )
    assert result["success"] is False
    assert result["error_code"] == "data_key_audit_action_unsupported"
    assert result["retryable"] is False
    assert boundary.control.imports == 0
    assert bridge.employee_admission_denial(
        bridge.EMPLOYEE_ID, boundary.actor, payload=boundary.payload
    ) is None
    assert bridge.employee_admission_denial(
        "another-employee", boundary.actor, payload={"handler": "specialized"}
    ) is None


@pytest.mark.parametrize(
    "kind",
    [
        "stale",
        "wrong_keys",
        "overlap",
        "bool_count",
        "false_pass",
        "missing_count",
        "short_count",
        "long_count",
        "modified",
        "mutation",
        "raw_csv",
        "debug_values",
        "raw_rows",
    ],
)
def test_receipt_rejects_stale_or_malformed_result_then_recovers(boundary, kind):
    payload = {"csv_text": "id,site\n001,A\n001,A\n,B", "key_columns": [" id ", "site"]}

    # The actual audit implementation creates both the valid and stale receipts.
    def corrupt(current):
        result = boundary.audit.audit(current)
        other_csv = "id,site\n001,A\n002,A\n003,B"
        if kind == "stale":
            return boundary.audit.audit({**current, "csv_text": other_csv})
        if kind == "mutation":
            current["csv_text"] = other_csv
            return boundary.audit.audit(current)
        if kind == "missing_count":
            del result["record_count"]
            return result
        patches = {
            "wrong_keys": {"key_columns": ["site", "id"]},
            "overlap": {"missing_key_records": [2]},
            "bool_count": {"record_count": True},
            "short_count": {
                "record_count": 2,
                "missing_key_records": [],
                "duplicate_groups": [],
                "duplicate_record_count": 0,
                "verdict": "pass",
            },
            "long_count": {"record_count": 4},
            "false_pass": {"verdict": "pass"},
            "modified": {"source_modified": True},
            "raw_csv": {"raw_csv": current["csv_text"]},
            "debug_values": {"debug": {"duplicate_values": ["001"]}},
            "raw_rows": {"rows": ["001,A"]},
        }
        return {**result, **patches[kind]}

    boundary.control.receipt_override = corrupt
    with pytest.raises(bridge.HTTPException) as exc:
        bridge.audit_request(None, dict(payload))
    assert exc.value.status_code == 502
    assert "回执" in exc.value.detail
    run = bridge.employee_audit_runner(boundary.actor)
    failed = boundary.worker.run(dict(payload), {"run_data_key_audit": run})
    assert failed["ok"] is False and failed["items"] == []
    assert "回执" in failed["error"]
    boundary.control.receipt_override = None
    expected = boundary.audit.audit(payload)
    assert bridge.audit_request(None, dict(payload)) == expected
    assert boundary.worker.run(dict(payload), {"run_data_key_audit": run})["items"] == [expected]


@pytest.mark.parametrize(
    "raw",
    [
        "id\n",
        'id\n"unterminated',
        "other\n1",
        "id,id\n1,2",
        "id,\n1,2",
        "id,site\n1",
        "id\n1,2",
        "id,site\n\n",
    ],
)
def test_receipt_rejects_success_for_invalid_source(boundary, raw):
    payload = {"csv_text": raw, "key_columns": ["id"]}
    result = boundary.audit.audit({"csv_text": "id\n1", "key_columns": ["id"]})
    result["source_sha256"] = bridge.hashlib.sha256(
        bridge.json.dumps([raw, ["id"]], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    with pytest.raises(bridge.AuditReceiptError):
        bridge._verify_receipt(bridge._receipt_source(payload), result)


@pytest.mark.parametrize(
    "raw,keys",
    [
        ("id,site\n001,A\n001,A\n,B", [" id ", "site"]),
        ('\ufeff编号,备注\r\n甲,"a\nb"\r\n乙,正常\r\n', ["编号"]),
        ("id\n1\n2", ["id"]),
    ],
)
def test_receipt_preserves_exact_valid_module_result(boundary, raw, keys):
    payload = {"csv_text": raw, "key_columns": keys}
    expected = boundary.audit.audit(payload)
    assert bridge.audit_request(None, payload) == expected
    run = bridge.employee_audit_runner(boundary.actor)
    assert boundary.worker.run(payload, {"run_data_key_audit": run})["items"] == [expected]


def test_employee_install_lock_busy_then_recovers_without_affecting_manual_audit(boundary):
    run = bridge.employee_audit_runner(boundary.actor)
    with state_lock(boundary.employee_directory):
        failed = boundary.worker.run(boundary.payload, {"run_data_key_audit": run})
        assert not failed["ok"] and failed["error_code"] == "data_key_audit_install_unavailable"
        assert boundary.control.imports == 0
        assert bridge.audit_request(None, boundary.payload)["verdict"] == "review_required"
    assert boundary.worker.run(boundary.payload, {"run_data_key_audit": run})["ok"]


@pytest.mark.parametrize(
    "missing,groups",
    [
        ([], []),
        ([], [[1, 2, 3, 4]]),
        ([5, 6], [[1, 2, 3, 4]]),
        ([5], []),
        ([5], [[1, 2, 3]]),
        ([5], [[1, 2], [3, 4]]),
        ([5], [[1, 2, 3, 4, 6]]),
        ([5], [[1, 2, 3, 4], [6, 7]]),
        ([6], [[1, 2, 3, 4]]),
    ],
)
def test_receipt_rejects_structurally_valid_wrong_partition(boundary, missing, groups):
    payload = {
        "csv_text": "id,site\n001,A\n001,A\n001,A\n001,A\n,B\n1,A\n002,A",
        "key_columns": ["id", "site"],
    }

    def corrupt(current):
        return {
            **boundary.audit.audit(current),
            "missing_key_records": missing,
            "duplicate_groups": groups,
            "duplicate_record_count": sum(map(len, groups)),
            "verdict": "review_required" if missing or groups else "pass",
        }

    boundary.control.receipt_override = corrupt
    with pytest.raises(bridge.HTTPException) as exc:
        bridge.audit_request(None, payload)
    assert exc.value.status_code == 502
    run = bridge.employee_audit_runner(boundary.actor)
    failed = boundary.worker.run(payload, {"run_data_key_audit": run})
    assert failed["ok"] is False and failed["items"] == []
    boundary.control.receipt_override = None
    expected = boundary.audit.audit(payload)
    assert bridge.audit_request(None, payload) == expected
    assert boundary.worker.run(payload, {"run_data_key_audit": run})["items"] == [expected]
