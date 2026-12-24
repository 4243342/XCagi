from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def entry(tmp_path, monkeypatch, trusted_actor):
    from app.application.agent_orchestrator import orchestrator, run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.mods.mod_manager import import_mod_backend_py

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    actor = trusted_actor(role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(orchestrator, "get_agent_run_repository", lambda: repository)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repository)
    app = FastAPI()
    for pack in ("csv-generate-employee", "csv-full-read-employee"):
        root = Path(__file__).resolve().parents[2] / "mods" / "_employees" / pack
        module = import_mod_backend_py(str(root), pack, "blueprints")
        module.register_fastapi_routes(app, pack)
    return SimpleNamespace(
        client=TestClient(app),
        actor=actor,
        repo=repository,
        root=tmp_path,
        write="/api/mod/csv-generate-employee/employees/csv-generate-employee/run",
        read="/api/mod/csv-full-read-employee/employees/csv-full-read-employee/run",
    )


def test_pack_route_checks_session_before_dispatch(entry):
    assert entry.client.post(entry.write, json={"action": "convert"}).status_code == 401


def test_pack_route_preserves_owned_office_delivery_and_replays_original(entry):
    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.infrastructure.tenant_scope import tenant_scope

    payload = {"action": "convert", "user_request": "销售额为十二元"}
    response = entry.client.post(entry.write, headers=entry.actor.headers, json=payload)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["success"] and receipt["data"]["ok"], receipt
    [artifact] = receipt["artifacts"]
    run_id = receipt["run_id"]
    assert artifact["uri"].startswith(f"/api/agent/runs/{run_id}/artifacts/")
    assert "销售额为十二元" in read_verified_run_file(run_id, artifact).decode("utf-8-sig")
    with tenant_scope(entry.actor.tenant_id):
        run = entry.repo.get(run_id)
        assert len(run.steps) == len(run.tool_calls) == 1
        assert run.tool_calls[0].tool_id == "employee"
    second = entry.client.post(entry.write, headers=entry.actor.headers, json=payload).json()
    assert second["deduplicated"] and second["run_id"] == run_id
    assert second["data"] == receipt["data"] and second["artifacts"] == receipt["artifacts"]


def test_existing_key_conflict_keeps_original_delivery(entry):
    headers = {**entry.actor.headers, "Idempotency-Key": "immutable-output"}
    first = entry.client.post(
        entry.write, headers=headers, json={"action": "convert", "user_request": "first"}
    )
    assert first.status_code == 200 and first.json()["data"]["ok"]
    changed = entry.client.post(
        entry.write, headers=headers, json={"action": "convert", "user_request": "second"}
    )
    assert changed.status_code == 409
    replay = entry.client.post(
        entry.write, headers=headers, json={"action": "convert", "user_request": "first"}
    )
    assert replay.json()["artifacts"] == first.json()["artifacts"]


def test_pack_rejects_missing_permission_and_foreign_file_scope(entry, trusted_actor):
    denied = trusted_actor(role="isolated", permissions=[])
    response = entry.client.post(
        entry.write,
        headers=denied.headers,
        json={"action": "status", "user_id": entry.actor.user_id},
    )
    assert response.status_code == 403 and not response.json()["success"]
    outside = entry.root.parent / "foreign-output.csv"
    response = entry.client.post(
        entry.write,
        headers=entry.actor.headers,
        json={"user_request": "denied", "output_relpath": str(outside)},
    )
    assert response.status_code == 403 and not outside.exists()


def test_reader_status_preserves_original_pack_help_with_no_file(entry):
    response = entry.client.post(entry.read, headers=entry.actor.headers, json={"action": "status"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["ok"] and data["meta"]["action"] == "help", data
    assert data["items"][0]["rule_spec"]["default_action"] == "convert"


def test_flat_convert_honors_existing_file_and_requested_output(entry):
    import json

    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.mod_sdk.owner_workspace import owner_workspace

    pack = "csv-generate-employee"
    workspace = owner_workspace(
        pack, owner_id=f"{entry.actor.tenant_id}/{entry.actor.user_id}"
    ).root
    workspace.mkdir(parents=True)
    (workspace / "原表.json").write_text(
        json.dumps({"columns": ["订单数"], "rows": [{"订单数": 3}]}), encoding="utf-8"
    )
    payload = {
        "file_path": "原表.json",
        "output_relpath": "deliveries/order.csv",
        "action": "convert",
    }
    response = entry.client.post(entry.write, headers=entry.actor.headers, json=payload)
    assert response.status_code == 200, response.text
    receipt = response.json()
    native = receipt["data"]
    assert receipt["success"] and native["ok"], receipt
    assert native["meta"]["action"] == "convert"
    assert native["items"][0]["output_path"] == str(workspace / "deliveries" / "order.csv")
    [artifact] = receipt["artifacts"]
    output = (workspace / "deliveries" / "order.csv").read_bytes()
    assert read_verified_run_file(receipt["run_id"], artifact) == output
    assert "订单数" in output.decode("utf-8-sig")


def test_missing_source_delivers_the_original_business_error_on_replay(entry):
    headers = {**entry.actor.headers, "Idempotency-Key": "missing-source"}
    payload = {"action": "convert", "file_path": "unavailable.json"}
    response = entry.client.post(entry.write, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    failed = response.json()
    assert failed["success"] and failed["execution_state"] == "failed"
    assert not failed["data"]["ok"] and failed["data"]["error"]
    assert not failed.get("artifacts")
    replay = entry.client.post(entry.write, headers=headers, json=payload).json()
    assert replay["run_id"] == failed["run_id"] and replay["deduplicated"]
    assert replay["success"] and replay["execution_state"] == "failed"
    assert replay["data"] == failed["data"]


@pytest.fixture
def install_market_employee(tmp_path, monkeypatch):
    from app.infrastructure.mods import employee_registry
    from app.infrastructure.mods.employee_registry import EmployeeRegistry
    from scripts.build_mod import build_xcemp
    from tests.test_mods.test_mod_ed25519_signing import _gen_keypair, _trust_only, _write_priv_pem

    key, _, pem = _gen_keypair()
    _trust_only(monkeypatch, pem)
    private_key = Path(_write_priv_pem(key, tmp_path / "signing.pem"))
    registry = EmployeeRegistry(str(tmp_path / "market-install"))
    monkeypatch.setattr(employee_registry, "get_employee_registry", lambda: registry)

    def install(skill):
        name = "store-" + skill
        source = Path(__file__).resolve().parents[2] / "mods" / "employees" / name
        archive, _ = build_xcemp(source, tmp_path / "archives", sign=True, private_key=private_key)
        ok, message = registry.install_from_package(str(archive))
        assert ok, message
        return name, Path(registry._root()) / name

    return install


def test_signed_formal_employee_contains_the_skill_used_after_source_is_absent(
    monkeypatch, trusted_actor, tmp_path
):
    from app.application.employee_runtime.management_skills import load_management_skill
    from app.infrastructure.mods.employee_registry import EmployeeRegistry
    from app.infrastructure.mods.mod_manager import import_mod_backend_py
    from scripts.build_mod import build_xcemp
    from tests.test_mods.test_mod_ed25519_signing import _gen_keypair, _trust_only, _write_priv_pem

    key, _, pem = _gen_keypair()
    _trust_only(monkeypatch, pem)
    signing = Path(_write_priv_pem(key, tmp_path / "signing.pem"))
    source = Path(__file__).resolve().parents[2] / "mods_admin" / "_employees" / "intake-dispatcher"
    archive, _ = build_xcemp(source, tmp_path / "archives", sign=True, private_key=signing)
    registry = EmployeeRegistry(str(tmp_path / "formal-install"))
    ok, message = registry.install_from_package(str(archive))
    assert ok, message
    installed = Path(registry._root()) / source.name
    pack = {"pack_id": source.name, "pack_dir": str(installed)}
    actor = trusted_actor(role="admin", tier="admin", tenant_id=None)
    context = {**actor.context, "run_id": "contract_lookup"}
    contract, implementation = load_management_skill(source.name, pack, "intent-analyst", context)
    assert implementation == installed / "management_skills" / "intent-analyst"
    module = import_mod_backend_py(
        str(implementation), source.name, f"employees/{contract['module']}"
    )
    fixture = contract["employee_config_v2"]["actions"]["direct_python"]["burn_in_fixture"]
    result = module.run(fixture, {})
    assert result["status"] == "approved" and result["side_effects"] == []
    load_management_skill(source.name, pack, "intent-analyst", context)
    entry = implementation / "backend" / "employees" / (contract["module"] + ".py")
    entry.write_bytes(entry.read_bytes() + b"\n# changed after install\n")
    with pytest.raises(ValueError, match="信任校验"):
        load_management_skill(source.name, pack, "intent-analyst", context)


def test_market_pack_uses_original_deterministic_auditor(
    monkeypatch, trusted_actor, tmp_path, install_market_employee
):
    import json

    from app.application.agent_orchestrator import orchestrator, run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.mods.mod_manager import import_mod_backend_py

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    name, root = install_market_employee("llm-ops-engineer")
    actor = trusted_actor(role="admin", tier="admin", tenant_id=None, mod_id=name)
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(orchestrator, "get_agent_run_repository", lambda: repository)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repository)
    config = json.loads((root / "manifest.json").read_text())["employee_config_v2"]["actions"][
        "direct_python"
    ]
    module = import_mod_backend_py(str(root), name, "blueprints")
    app = FastAPI()
    module.register_fastapi_routes(app, name)
    client = TestClient(app)
    url = f"/api/mod/{name}/employees/{name}/run"
    result = client.post(url, headers=actor.headers, json=config["burn_in_fixture"]).json()
    assert result["success"] and result["data"]["ok"], str(
        repository.get(result["run_id"]).final_output
    )
    assert result["data"]["read_only"] and result["data"]["health_matrix"]
    assert result["data"]["side_effects"] == []
    assert (
        client.post(url, headers=actor.headers, json=config["burn_in_fixture"]).json()["run_id"]
        == result["run_id"]
    )
    dbops, dbops_root = install_market_employee("dbops-engineer")
    dbops_actor = trusted_actor(role="admin", tier="admin", tenant_id=None, mod_id=dbops)
    import_mod_backend_py(str(dbops_root), dbops, "blueprints").register_fastapi_routes(app, dbops)
    dbops_url = f"/api/mod/{dbops}/employees/{dbops}/run"
    healthy = {"connection_ok": True, "read_only": True}
    for age, fresh in (
        (0, True),
        (1, True),
        (24, True),
        (24.5, False),
        (25, False),
        (-0.5, False),
        (-1, False),
        (None, False),
        ("", False),
        ("24", True),
    ):
        snapshot = {**healthy, "backup_age_hours": age}
        response = client.post(
            dbops_url, headers=dbops_actor.headers, json={"database_snapshot": snapshot}
        )
        receipt = response.json()
        assert receipt["success"], receipt
        audit = receipt["data"]
        assert audit["status"] == ("approved" if fresh else "needs_review"), (age, audit)
        assert [issue["code"] for issue in audit["issues"]] == ([] if fresh else ["backup_stale"])
        assert audit["read_only"] and audit["side_effects"] == []
    assert (
        client.post(
            "/api/mod/llm-ops-engineer/employees/llm-ops-engineer/run",
            headers=actor.headers,
            json={},
        ).status_code
        == 404
    )

    from app.application.employee_runtime import executor

    def reject_execution(*args, **kwargs):
        pytest.fail("unapproved release pack reached the employee action executor")

    monkeypatch.setattr(executor, "_actions_fhd", reject_execution)
    release = "deploy-release-officer"
    release_root = Path(__file__).resolve().parents[2] / "mods_admin" / "_employees" / release
    import_mod_backend_py(str(release_root), release, "blueprints").register_fastapi_routes(
        app, release
    )
    for handler in ("echo", "not-declared", "shell_exec", "ssh_exec"):
        response = client.post(
            f"/api/mod/{release}/employees/{release}/run",
            headers=actor.headers,
            json={"handler": handler, "release": "review-only"},
        )
        receipt = response.json()
        assert response.status_code in {202, 403} or receipt.get("success") is False, receipt


def test_code_validator_locates_only_requested_python_definitions(
    monkeypatch, trusted_actor, tmp_path, install_market_employee
):
    import hashlib

    from app.application.agent_orchestrator import orchestrator, run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.infrastructure.mods.mod_manager import import_mod_backend_py

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    name, root = install_market_employee("code-validator")
    actor = trusted_actor(role="admin", tier="admin", tenant_id=None, mod_id=name)
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(orchestrator, "get_agent_run_repository", lambda: repository)
    monkeypatch.setattr(run_repository, "get_agent_run_repository", lambda: repository)
    app = FastAPI()
    import_mod_backend_py(str(root), name, "blueprints").register_fastapi_routes(app, name)
    client = TestClient(app)
    url = f"/api/mod/{name}/employees/{name}/run"

    def validate(source, **params):
        result = client.post(
            url, headers=actor.headers, json={"language": "python", "source": source, **params}
        )
        assert result.status_code == 200, result.text
        return result.json()["data"]

    source = (
        "class Invoice:\n"
        "    if True:\n"
        "        async def total(self):\n"
        "            return 42\n"
        "def total(): return 0\n"
    )
    output = validate(source, symbol="Invoice.total")
    assert output["status"] == "approved" and output["side_effects"] == []
    assert output["symbol_lookup"] == {
        "qualified_name": "Invoice.total",
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "definitions": [{"kind": "async_function", "line": 3, "end_line": 4}],
        "truncated": False,
    }
    assert "symbol_lookup" not in validate(source)
    assert validate(source, symbol="Invoice.absent")["symbol_lookup"]["definitions"] == []
    unicode_source = "class 𝑭ee:\n    def 𝑓(self): pass\n"
    for spelling in ("𝑭ee.𝑓", "Fee.f"):
        result = validate(unicode_source, symbol=spelling)["symbol_lookup"]
        assert result["qualified_name"] == spelling
        assert result["definitions"] == [{"kind": "function", "line": 2, "end_line": 2}]
    duplicates = validate("def total(): pass\n" * 40, symbol="total")["symbol_lookup"]
    assert duplicates["truncated"] and len(duplicates["definitions"]) == 20
    assert [row["line"] for row in duplicates["definitions"]] == list(range(1, 21))
    rejected = validate("import socket\ndef total(): pass", symbol="total")
    assert rejected["status"] == "rejected" and not rejected["safe"]
    assert validate(source, symbol="*.total")["error_code"] == "invalid_symbol"
    invalid = validate("def unfinished(", symbol="unfinished")
    assert not invalid["syntax_valid"] and "symbol_lookup" not in invalid


def test_pack_manifests_resolve_one_registered_entry_per_product():
    import ast
    import json

    from app.infrastructure.mods.mod_manager import import_mod_backend_py

    root = Path(__file__).resolve().parents[2]
    seen = {}
    for directory in ("mods/_employees", "mods_admin/_employees", "mods/employees"):
        for surface in (root / directory).glob("*/backend/pack_surface.py"):
            src = surface.read_text()
            if "app.mod_sdk.employee_pack_runtime" not in src:
                continue
            pack = surface.parents[1]
            entry = import_mod_backend_py(str(pack), pack.name, "pack_surface")
            manifest = json.loads((pack / "manifest.json").read_text())
            assert manifest["id"] == entry.EMPLOYEE_ID == pack.name
            assert manifest["id"] not in seen
            seen[manifest["id"]] = directory
            actions = manifest["employee_config_v2"]["actions"]
            assert actions["handlers"]
            assert (actions.get("direct_python") or {}).get("module", entry.STEM) == entry.STEM
            worker = surface.parent / "employees" / (entry.STEM + ".py")
            module = ast.parse(worker.read_text())
            assert any(
                getattr(n, "name", "") == "run"
                or isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "run" for t in n.targets)
                for n in module.body
            )
    assert "csv-generate-employee" in seen and seen["store-llm-ops-engineer"] == "mods/employees"
    assert "llm-ops-engineer" not in seen


def test_unkeyed_office_read_follows_current_owned_file_and_explicit_key_keeps_its_snapshot(entry):
    from app.application.agent_orchestrator.artifact_files import read_verified_run_file

    source = entry.root / "tenants" / str(entry.actor.tenant_id) / "shipment_outputs" / "orders.csv"
    source.parent.mkdir(parents=True)
    payload = {"action": "convert", "file_path": str(source)}
    headers = {**entry.actor.headers, "Idempotency-Key": "fixed-orders-read"}

    def read(auth):
        response = entry.client.post(entry.read, headers=auth, json=payload)
        body = response.json()
        assert response.status_code == 200 and body["success"], response.text
        [file] = body["artifacts"]
        content = read_verified_run_file(body["run_id"], file)
        return body, content.decode("utf-8-sig")

    source.write_text("name,count\nold-order,1\n", encoding="utf-8")
    fixed, old = read(headers)
    first, first_version = read(entry.actor.headers)
    assert "old-order" in old and "old-order" in first_version
    source.write_text("name,count\nnew-order,2\n", encoding="utf-8")
    fresh, new_version = read(entry.actor.headers)
    assert fresh["run_id"] != first["run_id"] and "new-order" in new_version
    repeat, repeated_content = read(entry.actor.headers)
    assert repeat["run_id"] == fresh["run_id"] and repeated_content == new_version
    replay, frozen = read(headers)
    assert replay["run_id"] == fixed["run_id"] and frozen == old


def test_implicit_office_key_preserves_historical_uncertain_read(entry, monkeypatch):
    from app.application.agent_orchestrator.business_action_ledger import canonical_hash
    from app.mod_sdk import employee_pack_runtime

    payload = {"action": "convert", "file_path": "orders.csv"}
    legacy_key = "pack_" + canonical_hash([entry.read, payload])
    calls = []

    def interrupted(work, **kwargs):
        calls.append(work.idempotency_key)
        return {"success": False, "execution_state": "unknown", "requires_reconciliation": True}

    monkeypatch.setattr(employee_pack_runtime, "_execute_pack", interrupted)
    original = entry.client.post(
        entry.read, headers={**entry.actor.headers, "Idempotency-Key": legacy_key}, json=payload
    )
    replay = entry.client.post(entry.read, headers=entry.actor.headers, json=payload)
    assert original.status_code == replay.status_code == 202
    assert replay.json()["run_id"] == original.json()["run_id"]
    assert replay.json()["deduplicated"] and replay.json()["requires_reconciliation"]
    assert calls == [legacy_key]


def test_unkeyed_office_read_cannot_switch_source_after_admission(entry, monkeypatch):
    from contextlib import contextmanager

    from app.application.tools import workflow_spreadsheet_scope as files

    source = entry.root / "tenants" / str(entry.actor.tenant_id) / "shipment_outputs" / "orders.csv"
    source.parent.mkdir(parents=True)
    source.write_text("name\nold-order\n", encoding="utf-8")
    snapshots = []
    snapshot = files.workflow_file_snapshot

    @contextmanager
    def replace_after_snapshot(name, context):
        with snapshot(name, context) as staged:
            snapshots.append(name)
            yield staged
        if len(snapshots) == 1:
            source.write_text("name\nnew-order\n", encoding="utf-8")

    monkeypatch.setattr(files, "workflow_file_snapshot", replace_after_snapshot)
    payload = {"action": "convert", "file_path": str(source)}
    response = entry.client.post(entry.read, headers=entry.actor.headers, json=payload)
    assert response.status_code == 403, response.text
    denied = response.json()
    assert not denied["success"] and not denied.get("artifacts")
    assert denied["error_code"] == "employee_file_access_denied"
    fresh = entry.client.post(entry.read, headers=entry.actor.headers, json=payload).json()
    assert fresh["success"] and fresh["run_id"] != denied["run_id"] and fresh["artifacts"]


@pytest.mark.parametrize("configured", [False, True])
def test_platform_pack_retains_its_existing_workspace(
    entry, trusted_actor, monkeypatch, configured
):
    import json

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    platform = trusted_actor(role="admin", tier="admin", tenant_id=None)
    historical = entry.root / "mods" / "_employees" / "workspace"
    if configured:
        historical = entry.root / "previous desktop workspace"
        monkeypatch.setenv("EMPLOYEE_WORKSPACE_ROOT", str(historical))
    else:
        monkeypatch.delenv("EMPLOYEE_WORKSPACE_ROOT", raising=False)
    assert not historical.exists()
    provision = {"action": "convert", "user_request": "开通工作区验收"}
    assert entry.client.post(entry.write, json=provision).status_code == 401
    assert not historical.exists()
    created = entry.client.post(entry.write, headers=platform.headers, json=provision)
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["success"] and first["data"]["ok"], first
    assert historical.is_dir()
    generated = historical / "outputs" / "output.csv"
    assert first["data"]["items"][0]["output_path"] == str(generated)
    assert "开通工作区验收" in generated.read_text(encoding="utf-8-sig")

    source = historical / "existing-order.json"
    source.write_text(json.dumps({"columns": ["order"], "rows": [{"order": "old-470"}]}))
    payload = {"action": "convert", "file_path": source.name, "output_relpath": "saved.csv"}
    response = entry.client.post(entry.write, headers=platform.headers, json=payload)
    result = response.json()
    assert response.status_code == 200 and result["data"]["ok"], result
    target = historical / "saved.csv"
    assert result["data"]["items"][0]["output_path"] == str(target)
    assert b"old-470" in target.read_bytes()
    assert not result.get("artifacts")
    replay = entry.client.post(entry.write, headers=platform.headers, json=payload).json()
    assert replay["deduplicated"] and replay["run_id"] == result["run_id"]
    assert replay["data"] == result["data"]
    denied = entry.client.post(
        entry.write, headers=entry.actor.headers, json={**payload, "file_path": str(source)}
    )
    assert denied.status_code == 403


@pytest.mark.parametrize("success", [True, False])
def test_agent_pack_projects_its_original_runtime_reply(
    trusted_actor, monkeypatch, tmp_path, success, install_market_employee
):
    from app.application.agent_orchestrator import orchestrator
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.employee_runtime import executor
    from app.infrastructure.mods.mod_manager import import_mod_backend_py

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    name, root = install_market_employee("fhd-core-maintainer")
    actor = trusted_actor(role="admin", tier="admin", tenant_id=None, mod_id=name)
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(orchestrator, "get_agent_run_repository", lambda: repository)
    app = FastAPI()
    import_mod_backend_py(str(root), name, "blueprints").register_fastapi_routes(app, name)
    calls = []

    def existing_reply(*args, **kwargs):
        calls.append(1)
        return {
            "handler": "agent",
            "ok": success,
            "rounds": 2,
            "output": "已核对接口和测试。",
            "error": "" if success else "模型服务不可用",
            "tool_calls": [{"tool": "knowledge.read", "args": {"internal": "private"}}],
        }

    monkeypatch.setattr(executor, "run_agent_handler", existing_reply)
    api = TestClient(app)
    url = f"/api/mod/{name}/employees/{name}/run"
    headers = {**actor.headers, "Idempotency-Key": "original-model-reply"}
    response = api.post(url, headers=headers, json={"task": "请核对接口"})
    result = response.json()
    assert response.status_code == 200, result
    expected = {
        "ok": success,
        "summary": "已核对接口和测试。" if success else "模型服务不可用",
        "items": ["已核对接口和测试。"] if success else [],
        "warnings": [],
        "error": "" if success else "模型服务不可用",
        "meta": {
            "handler": "agent",
            "rounds": 2,
            **({"tools_used": ["knowledge.read"]} if success else {}),
        },
    }
    assert result["data"] == expected, result
    assert result["success"] is success and result["execution_state"] == (
        "completed" if success else "failed"
    )
    repeat = api.post(url, headers=headers, json={"task": "请核对接口"}).json()
    assert repeat["deduplicated"] and repeat["data"] == expected and len(calls) == 1


def test_delegated_agent_pack_displays_only_the_bound_child_result():
    import json

    from app.mod_sdk.employee_pack_runtime import _pack_response

    result = {"handler": "agent", "ok": True, "rounds": 1, "output": "原任务回执", "tool_calls": []}
    child = {
        "source": "child_run",
        "run_id": "child",
        "parent_run_id": "parent",
        "final_output": {"xiaox_result": result},
    }
    receipt = {
        "run_id": "parent",
        "child_run_id": "child",
        "success": True,
        "execution_state": "completed",
        "child_receipt": child,
    }
    native = json.loads(_pack_response(receipt).body)["data"]
    assert native["items"] == ["原任务回执"] and native["meta"]["rounds"] == 1
    mismatched = {**receipt, "child_receipt": {**child, "parent_run_id": "other"}}
    assert json.loads(_pack_response(mismatched).body)["data"]["items"] == []
    receipt.update(success=False, execution_state="unknown", requires_reconciliation=True)
    pending = _pack_response(receipt)
    body = json.loads(pending.body)
    assert pending.status_code == 202 and not body["success"] and not body["data"]["items"]


@pytest.mark.parametrize(
    "host,state,code",
    [
        ({"error_code": "tool_permission_denied"}, "failed", 403),
        ({"requires_reconciliation": True}, "unknown", 202),
        ({"error": "原调用超时", "result": {}}, "failed", 200),
    ],
)
def test_host_failures_keep_the_pack_delivery_unsuccessful(host, state, code):
    import json

    from app.mod_sdk.employee_pack_runtime import _pack_response

    native = {"ok": False, "error_code": "missing_item"}
    receipt = {
        "success": False,
        "source": "employee_runtime.local",
        "execution_state": state,
        "result": {
            "handlers": ["direct_python"],
            "outputs": [{"handler": "direct_python", "ok": False, "output": native}],
        },
        **host,
    }
    response = _pack_response(receipt)
    assert response.status_code == code and json.loads(response.body)["success"] is False


def _run_csv_employee(kind, source, destination, **payload):
    import asyncio
    from importlib import import_module

    pack = f"csv-{kind}-employee"
    module = import_module(f"mods._employees.{pack}.backend.employees.{pack.replace('-', '_')}")
    return asyncio.run(
        module.run(
            {"file_path": str(source), "output_relpath": str(destination), **payload},
            {"workspace_root": str(destination.parent)},
        )
    )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("invalid", ["row", "delimiter", "encoding"])
def test_csv_employee_failed_export_preserves_destination(tmp_path, existing, invalid):
    import json

    source = tmp_path / "data.json"
    target = tmp_path / "output.csv"
    original = b"sku\r\nold\r\n"
    if existing:
        target.write_bytes(original)
    rows = [{"sku": "0012"}, {"sku": "new"}]
    payload = {}
    if invalid == "row":
        rows.append(["invalid"])
    elif invalid == "encoding":
        rows.append({"sku": "\ud800"})
    else:
        payload["delimiter"] = "||"
    source.write_text(json.dumps({"columns": ["sku"], "rows": rows}), encoding="utf-8")
    receipt = _run_csv_employee("generate", source, target, **payload)
    assert receipt["ok"] is False and receipt["error"] and not receipt["items"]
    if existing:
        assert target.read_bytes() == original
    else:
        assert not target.exists()
    assert not list(tmp_path.glob(".csv-*"))


def test_csv_employee_full_read_roundtrip_preserves_columns_and_record_widths(tmp_path):
    import csv

    source = tmp_path / "original.csv"
    facts = tmp_path / "facts.json"
    target = tmp_path / "output.csv"
    target.write_bytes(b"previous")
    records = [
        ["sku", "sku", "", "price"],
        ["0012", "1002", "unit", "13.00"],
        ["short", ""],
        [],
        ["wide", "x", "quoted, text", "3", "extra"],
    ]
    with source.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows(records)
    assert _run_csv_employee("full-read", source, facts)["ok"] is True
    receipt = _run_csv_employee("generate", facts, target)
    assert receipt["ok"] is True, receipt
    with target.open(encoding="utf-8-sig", newline="") as handle:
        readback = list(csv.reader(handle))
    assert readback == records
    assert receipt["items"][0]["row_count"] == len(readback) - 1


def test_csv_employee_honors_structured_order_rows_in_http_delivery(entry):
    import csv
    from io import StringIO

    from app.application.agent_orchestrator.artifact_files import read_verified_run_file

    request = {
        "action": "convert",
        "user_request": "请生成销售清单",
        "table_json": {
            "columns": ["订单号", "金额"],
            "rows": [{"订单号": "A-007", "金额": "13.00"}, {"订单号": "B-002", "金额": 0}],
        },
    }
    response = entry.client.post(entry.write, headers=entry.actor.headers, json=request)
    assert response.status_code == 200, response.text
    delivery = response.json()
    assert delivery["success"] and delivery["data"]["ok"], delivery
    [artifact] = delivery["artifacts"]
    raw = read_verified_run_file(delivery["run_id"], artifact)
    with StringIO(raw.decode("utf-8-sig"), newline="") as handle:
        assert list(csv.reader(handle)) == [["订单号", "金额"], ["A-007", "13.00"], ["B-002", "0"]]


@pytest.mark.parametrize(
    "table", [None, {}, {"columns": "sku", "rows": []}, {"columns": [3], "rows": []}, {"rows": [1]}]
)
def test_csv_employee_rejects_invalid_explicit_table_before_text_fallback(tmp_path, table):
    source = tmp_path / "request.txt"
    source.write_text("请生成销售清单", encoding="utf-8")
    destination = tmp_path / "order.csv"
    destination.write_bytes(b"existing order")
    result = _run_csv_employee("generate", source, destination, table_json=table)
    assert result["ok"] is False and result["error"] and not result["items"]
    assert destination.read_bytes() == b"existing order"


def test_csv_employee_infers_columns_across_all_structured_rows(tmp_path):
    import csv

    source = tmp_path / "request.json"
    source.write_text("{}", encoding="utf-8")
    target = tmp_path / "sales.csv"
    table = {"rows": [{"订单号": "A-007"}, {"订单号": "B-002", "备注": "次日付"}]}
    result = _run_csv_employee("generate", source, target, table_json=table)
    assert result["ok"]
    with target.open(encoding="utf-8-sig", newline="") as handle:
        assert list(csv.reader(handle)) == [["订单号", "备注"], ["A-007", ""], ["B-002", "次日付"]]


@pytest.mark.parametrize("entry", ["pack_http", "admin_execute"])
def test_agent_pack_child_admission_under_no_replay_ledger(
    runtime_entry, tmp_path, monkeypatch, entry
):
    from app.application.admin_control.employee_run import execute_admitted_employee
    from app.domain.task_lifecycle.employee_work import EmployeeWork
    from app.fastapi_routes.admin_control.employee_backend import CanonicalEmployeeBackend

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    employee_id = "xc-smart-accountant"
    pack_root = tmp_path / "pack" / employee_id
    (pack_root / "backend" / "employees").mkdir(parents=True)
    (pack_root / "backend" / "employees" / "xc_smart_accountant.py").write_text(
        "def run(payload, ctx):\n    return {'ok': True}\n", encoding="utf-8"
    )
    manifest = {
        "id": employee_id,
        "version": "1.1.1",
        "risk": "low",
        "actions": {"handlers": ["agent"], "tools": []},
        "employee_config_v2": {
            "identity": {"id": employee_id, "version": "1.1.1"},
            "cognition": {"agent": {"system_prompt": "测试会计员工", "model": {}}},
            "actions": {"handlers": ["agent"], "tools": []},
        },
    }
    (pack_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    import app.application.employee_runtime.agent as agent_module

    monkeypatch.setattr(
        agent_module,
        "load_employee_pack_from_disk",
        lambda _eid: {
            "pack_id": employee_id,
            "pack_dir": str(pack_root),
            "version": "1.1.1",
            "manifest": manifest,
        },
    )
    if entry == "pack_http":
        from app.mod_sdk.employee_pack_runtime import build_employee_pack

        app = FastAPI()
        build_employee_pack(employee_id, "xc_smart_accountant", "XC智能会计", "")[
            "register_fastapi_routes"
        ](app, employee_id)
        resp = TestClient(app, headers=runtime_entry.actor.headers).post(
            f"/api/mod/{employee_id}/employees/{employee_id}/run",
            json={"task": "请核对接口", "idempotency_key": "agent-child-http"},
        )
        assert resp.status_code == 200 and resp.json()["success"], resp.text
        assert resp.json()["execution_state"] == "completed"
        return

    backend = CanonicalEmployeeBackend()

    def run(work):
        run_id = backend.start(work)
        result = backend.execute(work, run_id)
        backend.verify(work.employee_id, result)
        return result

    for attempt in (1, 2):
        receipt = execute_admitted_employee(
            EmployeeWork(
                employee_id=employee_id,
                task="请核对接口",
                payload={"task": "请核对接口"},
                user_id=int(runtime_entry.actor.user_id),
                tenant_id=int(runtime_entry.actor.tenant_id or 0),
                session_id=runtime_entry.actor.session_id,
                workspace_root=str(tmp_path),
                idempotency_key=f"agent-child-exec-{attempt}",
                runtime_context={**runtime_entry.actor.context, "workspace_root": str(tmp_path)},
            ),
            run,
        )
        assert receipt["success"] and receipt["execution_state"] == "completed", receipt
        outputs = receipt["result"]["outputs"]
        assert outputs[0]["ok"] and outputs[0]["runtime"] == "xiaox", outputs


@pytest.mark.parametrize("damage", ["manual_recovery", "expired_deadline"])
def test_unreconciled_ancestor_still_blocks_xiaox_child(runtime_entry, damage):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime import gateway

    rt = runtime_entry
    context = {
        **rt.actor.context,
        "session_id": None,
        "conversation_id": None,
        "turn_id": "ancestor-turn",
    }
    parent = AgentRun(user_id=str(rt.actor.user_id), message="parent", status="running")
    parent.metadata.update(
        runtime_context=context,
        non_retryable=True,
        admin_employee_receipt_deadline="2999-01-01T00:00:00+00:00",
    )
    if damage == "manual_recovery":
        parent.metadata["recovery"] = {"state": "manual_reconciliation_required"}
    else:
        parent.metadata["admin_employee_receipt_deadline"] = "2020-01-01T00:00:00+00:00"
    parent, _ = rt.repository.create_task_run(parent, initial_only=False)

    result = gateway.run_runtime_task(
        task="child",
        system_prompt="child",
        settings=rt.settings,
        runtime_context={
            **context,
            "turn_id": "child-" + damage,
            "parent_run_id": parent.run_id,
            "run_id": parent.run_id,
            "step_id": "step-1",
            "node_id": "node-1",
        },
    )
    assert result["ok"] is False and result["error_code"] == "reconciliation_required", result
