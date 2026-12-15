from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from modstore_server.duty_workforce_contracts import workforce_contract_map
from modstore_server.employee_ai_scaffold import _normalize_action_handlers
from modstore_server.employee_runtime import employee_pack_runtime_issues
from modstore_server.integrations.doc_sync_handler import _match_glob
from modstore_server.scripts.onboard_yuangon_employees import (
    _manifest_from_employee_yaml,
)
from tests.duty_contract_fixtures import DutyFixtureSource, duty_fixture_source

HOST_ROOT = Path(__file__).resolve().parents[3] / "xc"


def _employees() -> dict[str, DutyFixtureSource]:
    roster = json.loads((HOST_ROOT / "config/duty_roster.json").read_text(encoding="utf-8"))
    contracts = workforce_contract_map(HOST_ROOT / "config/duty_employee_work_contracts.json")
    owners = roster["management_skill_owners"]
    assert len(contracts) == 12
    assert len(owners) == 43
    assert not set(contracts).intersection(owners)
    assert {
        skill: employee_id
        for employee_id, contract in contracts.items()
        for skill in contract["skills"]
    } == owners
    rows = {}
    for employee_id in sorted(set(contracts) | set(owners)):
        source = duty_fixture_source(employee_id)
        assert source.owner_id == owners.get(employee_id, employee_id)
        assert source.root in {
            HOST_ROOT / layer / "_employees" / source.owner_id for layer in ("mods", "mods_admin")
        }
        rows[employee_id] = source
    # Every contract test must visit the full roster, even when run independently.
    assert len(rows) == 55
    return rows


def _cycle_nodes(graph: dict[str, list[str]]) -> set[str]:
    state: dict[str, int] = {}
    stack: list[str] = []
    cycles: set[str] = set()

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dep in graph[node]:
            if state.get(dep, 0) == 0:
                visit(dep)
            elif state.get(dep) == 1:
                cycles.update(stack[stack.index(dep) :])
        stack.pop()
        state[node] = 2

    for node in graph:
        if state.get(node, 0) == 0:
            visit(node)
    return cycles


def test_all_yuangon_employees_are_explicit_and_complete():
    rows = _employees()
    assert len(rows) == 55
    assert "mobile-harmony-release-officer" not in rows
    known = set(rows)
    for employee_id, source in rows.items():
        data = source.manifest
        contract = source.work_contract()
        config = data["employee_config_v2"]
        assert data["id"] == source.owner_id, employee_id
        assert contract["employee_id"] == source.owner_id, employee_id
        assert contract.get("management_skill_id", "") == source.skill_id, employee_id
        # The retired YAML's prose and skills now live in the owner's manifest
        # or delegated contract; acceptance and triggers are in the work SSOT.
        assert data["description"].strip(), employee_id
        assert contract["mission"].strip(), employee_id
        assert contract["acceptance"] and all(contract["acceptance"]), employee_id
        assert contract["trigger"].get("cron") or contract["trigger"].get("events"), employee_id
        assert config["cognition"]["agent"]["system_prompt"].strip(), employee_id
        assert data["employee"]["capabilities"], employee_id
        skills = config["cognition"]["skills"]
        assert skills and all(skill["name"] and skill["brief"] for skill in skills), employee_id
        assert config["actions"]["handlers"], employee_id
        assert set(data["management_skill_dependencies"]).issubset(known), employee_id
        if source.skill_id:
            assert (source.root / "management_skills" / source.skill_id / "contract.json").is_file()
            assert source.skill_id not in {
                p.name
                for layer in ("mods", "mods_admin")
                for p in (HOST_ROOT / layer / "_employees").iterdir()
            }


def test_yuangon_dependency_graph_is_acyclic(monkeypatch):
    monkeypatch.syspath_prepend(str(HOST_ROOT))
    from app.application.employee_runtime import orchestrator
    from app.domain.employee.collaboration_graph import CollaborationGraph

    assert Path(orchestrator.__file__).resolve().is_relative_to(HOST_ROOT)
    rows = _employees()
    monkeypatch.setattr(
        orchestrator,
        "list_installed_pack_records",
        lambda: [
            {"pack_id": source.owner_id, "pack_dir": source.root, "manifest": source.manifest}
            for source in rows.values()
            if not source.skill_id
        ],
    )
    graph = orchestrator.build_global_collaboration_graph()
    expected = {
        "skill:" + source.skill_id if source.skill_id else source.owner_id
        for source in rows.values()
    }
    assert set(graph.edges) == expected
    runner = orchestrator.EmployeeOrchestrator(graph)
    for source in rows.values():
        root = "skill:" + source.skill_id if source.skill_id else source.owner_id
        reachable = graph.execution_order(root)
        plan = runner.build_plan(
            source.owner_id,
            "只读职责合同核验",
            runtime_context={"_management_skill_id": source.skill_id} if source.skill_id else {},
        )
        if len(reachable) == 1:
            assert plan is None
            continue
        assert plan is not None
        assert set(plan.metadata["employee_task_ids"]) == set(reachable)
        assert len(plan.nodes) == len(reachable)
        execution = {node.node_id: node.depends_on for node in plan.nodes}
        assert len(execution) == len(plan.nodes)
        assert all(set(deps).issubset(execution) for deps in execution.values())
        assert not _cycle_nodes(execution)
        assert all((node.tool_id, node.action) == ("employee", "context") for node in plan.nodes)
        if graph.execution_cycle(root):
            assert all(
                node.params["input"]["management_context_source"] == "declared_duties"
                for node in plan.nodes
            )

    # Reciprocal official declarations may only become read-only context DAGs.
    # A cycle through a non-roster employee must still be rejected before work.
    invalid = CollaborationGraph({"top-architect": ["unreviewed"], "unreviewed": ["top-architect"]})
    with pytest.raises(orchestrator.CollaborationPlanError) as rejected:
        orchestrator.EmployeeOrchestrator(invalid).build_plan("top-architect", "禁止执行")
    assert rejected.value.code == "employee_dependency_cycle"


def test_duty_context_rejects_an_untrusted_owner(monkeypatch):
    monkeypatch.syspath_prepend(str(HOST_ROOT))
    from app.application.employee_runtime import management_skills

    source = _employees()["top-architect"]
    checked = []

    def untrusted(root, *, context):
        checked.append((root, context))
        return False, "fixture: source trust denied"

    monkeypatch.setattr(management_skills, "verify_direct_python_pack_trust", untrusted)
    result = management_skills.management_role_context(
        source.owner_id,
        None,
        source.root,
        source.manifest,
        {
            "invoke_mode": "collaboration_context",
            "source": "employee_collaboration",
            "client_surface": "employee_runtime",
            "management_context_source": "declared_duties",
        },
        {"employee_collaboration_run": True},
    )
    assert checked == [(source.root, {"employee_collaboration_run": True})]
    assert result == {"success": False, "error_code": "management_context_untrusted"}


def test_handler_normalizer_keeps_executor_supported_handlers():
    handlers = _normalize_action_handlers(
        ["doc_sync", "direct_python", "openapi_tool", "fhd_business", "shell_exec"]
    )
    assert handlers == [
        "doc_sync",
        "direct_python",
        "openapi_tool",
        "fhd_business",
        "shell_exec",
    ]


def test_yuangon_manifest_generation_preserves_declared_handlers():
    rows = _employees()
    for employee_id, source in rows.items():
        data = source.manifest
        config = data["employee_config_v2"]
        # Keep the legacy import boundary covered with all current declarations,
        # bound to their formal owner rather than reviving retired identities.
        manifest, error = _manifest_from_employee_yaml(
            {
                "id": source.owner_id,
                "name": data["name"],
                "version": data["version"],
                "domain": data["description"],
                "capabilities": data["employee"]["capabilities"],
                "skills": [skill["name"] for skill in config["cognition"]["skills"]],
                "actions": config["actions"],
            }
        )
        assert error == "", employee_id
        assert manifest is not None, employee_id
        assert manifest["id"] == source.owner_id, employee_id
        assert manifest["employee_config_v2"]["actions"] == config["actions"], employee_id


def test_root_anchored_scope_glob_does_not_match_nested_file():
    assert _match_glob("main.js", ["./main.js"])
    assert not _match_glob("desktop-shell/main.js", ["./main.js"])


def test_yuangon_manifest_without_actions_uses_safe_knowledge_worker_fallback():
    manifest, error = _manifest_from_employee_yaml(
        {
            "id": "sample-role",
            "name": "示例岗位",
            "version": "1.0.0",
            "domain": "只读分析",
            "owner": "admin",
            "capabilities": ["sample.audit"],
            "skills": [],
            "scope_globs": ["docs/**"],
            "forbidden_globs": ["**/*.db"],
        }
    )
    assert error == ""
    assert manifest is not None
    actions = manifest["employee_config_v2"]["actions"]
    assert actions == {"handlers": ["llm_md", "echo"]}


def test_runtime_validator_rejects_generic_dispatch_for_direct_python(tmp_path, monkeypatch):
    import modstore_server.employee_runtime as runtime

    monkeypatch.setattr(runtime, "files_dir", lambda: tmp_path)
    manifest = {
        "id": "broken-worker",
        "employee_config_v2": {
            "actions": {
                "handlers": ["direct_python"],
                "direct_python": {"module": "broken_worker"},
            }
        },
    }
    archive = tmp_path / "broken-worker.xcemp"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("broken-worker/manifest.json", json.dumps(manifest))
        zf.writestr(
            "broken-worker/backend/employees/broken_worker.py",
            "_DISPATCH = {'echo': object()}\n",
        )
    issues = employee_pack_runtime_issues(
        {
            "pack_id": "broken-worker",
            "stored_filename": archive.name,
            "manifest": manifest,
        }
    )
    assert any("通用分发模板" in issue for issue in issues)
    assert any("vendor 运行时缺失" in issue for issue in issues)


def test_runtime_validator_accepts_reviewed_employee_module_without_vendor(tmp_path, monkeypatch):
    import modstore_server.employee_runtime as runtime

    monkeypatch.setattr(runtime, "files_dir", lambda: tmp_path)
    manifest = {
        "id": "reviewed-worker",
        "employee_config_v2": {
            "actions": {
                "handlers": ["direct_python"],
                "direct_python": {
                    "module": "reviewed_worker",
                    "action": "audit",
                    "implementation": "employee_module",
                    "execution_mode": "deterministic",
                    "read_only": True,
                },
            }
        },
    }
    archive = tmp_path / "reviewed-worker.xcemp"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("reviewed-worker/manifest.json", json.dumps(manifest))
        zf.writestr(
            "reviewed-worker/backend/employees/reviewed_worker.py",
            "def run(payload, ctx): return {'ok': True}\n",
        )
    assert (
        employee_pack_runtime_issues(
            {
                "pack_id": "reviewed-worker",
                "stored_filename": archive.name,
                "manifest": manifest,
            }
        )
        == []
    )
