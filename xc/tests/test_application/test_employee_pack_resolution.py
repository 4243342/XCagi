"""员工包显示名解析与执行前失败（零副作用）不进入 unknown 对账的回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.employee_runtime import loader
from app.application.employee_runtime.agent import EmployeeAgent
from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee
from app.domain.task_lifecycle.results import (
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
    execution_result_requires_reconciliation,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _write_pack(root: Path, pack_id: str, name: str, *, manifest_id: str | None = None) -> Path:
    pdir = root / pack_id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "id": manifest_id or pack_id,
                "name": name,
                "version": "1.0.0",
                "employee_config_v2": {"actions": {"handlers": ["echo"]}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return pdir


@pytest.fixture
def pack_root(tmp_path, monkeypatch):
    root = tmp_path / "mods" / "_employees"
    root.mkdir(parents=True)
    _write_pack(root, "xc-smart-accountant", "XC智能会计")
    monkeypatch.setattr(loader, "_employee_roots", lambda: [root])
    monkeypatch.setattr("app.mod_sdk.duty_roster.is_retired_duty_employee_id", lambda _pid: False)
    return root


def test_resolve_employee_identifier_by_exact_display_name(pack_root, monkeypatch):
    assert loader.resolve_employee_identifier("XC智能会计") == "xc-smart-accountant"
    assert loader.resolve_employee_identifier("  xc-smart-accountant  ") == "xc-smart-accountant"
    assert loader.resolve_employee_identifier("不存在会计") == "不存在会计"

    _write_pack(pack_root, "other-pack", "XC智能会计")
    assert loader.resolve_employee_identifier("XC智能会计") == "XC智能会计", "重名不猜"

    (pack_root / "other-pack" / "manifest.json").unlink()
    _write_pack(pack_root, "retired-pack", "退役会计")
    monkeypatch.setattr(
        "app.mod_sdk.duty_roster.is_retired_duty_employee_id",
        lambda pid: pid == "retired-pack",
    )
    assert loader.resolve_employee_identifier("退役会计") == "退役会计"


def test_agent_run_resolves_display_name_before_loading(pack_root, monkeypatch):
    monkeypatch.setattr("app.application.employee_runtime.agent.company_duty_pack", lambda *_a: None)
    seen: list[list[str]] = []

    def fake_denial(ids, _payload, _ctx):
        seen.append(list(ids))
        return {"stopped_after_load": True}

    monkeypatch.setattr(
        "app.application.employee_runtime.tool_scope.store_employee_denial", fake_denial
    )
    result = EmployeeAgent("XC智能会计").run("测试任务", {}, user_id=1, runtime_context={})
    assert result == {"stopped_after_load": True}
    assert seen == [["xc-smart-accountant"]]


def test_missing_employee_pack_returns_proven_not_executed(pack_root, monkeypatch):
    def forbidden_denial(*_a, **_k):
        raise AssertionError("员工包加载失败后不应进入任何权限后/执行阶段")

    monkeypatch.setattr(
        "app.application.employee_runtime.tool_scope.store_employee_denial", forbidden_denial
    )
    res = EmployeeAgent("不存在会计XYZ").run("测试任务", {}, user_id=1, runtime_context={})
    assert res["success"] is False
    assert res["error_code"] == "employee_pack_not_found"
    assert execution_result_proven_not_executed(res) is True
    assert execution_result_outcome_unknown(res, include_execution=True) is False
    assert execution_result_requires_reconciliation(res) is False
    assert "XC智能会计" in str(res.get("error")) or "xc-smart-accountant" in str(res.get("error"))


def test_employee_router_preserves_pre_execution_attestation(pack_root):
    out = _registered_router_employee(
        "execute",
        {"employee_id": "不存在会计XYZ", "task": "测试任务"},
        {},
        "standard",
        "",
    )
    assert out["success"] is False
    assert out["error_code"] == "employee_pack_not_found"
    assert execution_result_proven_not_executed(out) is True
    assert execution_result_requires_reconciliation(out) is False


def test_tool_executor_keeps_proven_not_executed_out_of_unknown(pack_root, trusted_actor, monkeypatch):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor()
    pre_exec = {
        "success": False,
        "message": "员工包未安装：不存在会计XYZ",
        "error_code": "employee_pack_not_found",
        "employee_id": "不存在会计XYZ",
        "data": {
            "success": False,
            "error_code": "employee_pack_not_found",
            "outcome": "failed",
            "execution_state": "failed",
            "execution": {"outcome": "not_executed", "committed": False},
            "effect": "none",
        },
        "artifacts": [],
        "outcome": "failed",
        "execution_state": "failed",
        "execution": {"outcome": "not_executed", "committed": False},
        "effect": "none",
        "retryable": False,
    }
    box = {"result": pre_exec}
    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool",
        lambda *_a, **_k: box["result"],
    )
    params = {"employee_id": "不存在会计XYZ", "task": "测试任务"}

    out = AgentToolExecutor().execute(
        AgentStep(node_id="e1", tool_id="employee", action="execute", params=params),
        runtime_context={**actor.context, "idempotency_key": "pack-res-test-1"},
    )
    assert out.get("outcome") != "unknown", out
    assert out.get("reconciliation_required") is not True, out
    assert execution_result_proven_not_executed(out) is True, out

    box["result"] = {"success": False, "message": "模型网关连接中断", "error": "timeout"}
    ambiguous = AgentToolExecutor().execute(
        AgentStep(node_id="e2", tool_id="employee", action="execute", params=params),
        runtime_context={**actor.context, "idempotency_key": "pack-res-test-2"},
    )
    assert ambiguous.get("outcome") == "unknown", ambiguous
    assert ambiguous.get("reconciliation_required") is True, ambiguous


def test_employee_id_schema_documents_pack_id_and_name():
    spec = get_tool_action_spec("employee", "execute")
    desc = str(spec.input_schema["properties"]["employee_id"].get("description") or "")
    assert "包" in desc and ("名称" in desc or "显示名" in desc), desc
