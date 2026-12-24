"""非 direct_python（agent 型）已安装员工包必须出现在已授权员工发现结果中的回归测试。"""

from __future__ import annotations

import copy
import json

import pytest

from app.application import capability_catalog
from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

PERMS = ["employee.list", "employee.execute"]


@pytest.fixture
def agent_and_direct_packs(tmp_path, monkeypatch):
    from app.application.employee_runtime import loader

    root = tmp_path / "mods" / "_employees"
    rows = [
        {"pack_id": "xc-smart-accountant", "label": "XC智能会计", "description": "会计凭证与税务问答员工", "runtime_ok": True, "handlers": ["agent"]},
        {"pack_id": "csv-full-read-employee", "label": "CSV 全量读取员", "description": "CSV 读取", "runtime_ok": True, "handlers": ["direct_python"]},
        {"pack_id": "untrusted-direct", "label": "不可信直跑", "description": "未过直跑信任校验", "runtime_ok": True, "handlers": ["direct_python"]},
        {"pack_id": "denied-by-tenant", "label": "未授权会计", "description": "租户授权外员工", "runtime_ok": True, "handlers": ["agent"]},
        {"pack_id": "disabled-pack", "label": "停用员工", "description": "已停用", "runtime_ok": True, "enabled": False, "handlers": ["agent"]},
    ]
    paths = {}
    for row in rows:
        pdir = root / row["pack_id"]
        pdir.mkdir(parents=True)
        (pdir / "manifest.json").write_text(
            json.dumps({"id": row["pack_id"], "name": row["label"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        paths[row["pack_id"]] = pdir

    monkeypatch.setattr(loader, "resolve_pack_dir", lambda pid: paths.get(pid))
    monkeypatch.setattr(
        loader, "pack_has_direct_python_runtime", lambda path: path.name != "xc-smart-accountant" and path.name != "denied-by-tenant"
    )
    monkeypatch.setattr(
        loader,
        "verify_direct_python_pack_trust",
        lambda path: (path.name != "untrusted-direct", "fixture"),
    )
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory",
        lambda **kwargs: copy.deepcopy(rows),
    )
    monkeypatch.setattr(
        "app.application.employee_runtime.tool_scope.host_employee_denial",
        lambda ids, _payload, _ctx: {"error_code": "forbidden"} if "denied-by-tenant" in ids else None,
    )
    monkeypatch.setattr(
        capability_catalog, "_employee_execution_facts",
        lambda _ctx, ids: {i: {"capacity": {"status": "unknown"}} for i in ids},
    )
    return paths


def test_agent_handler_employee_appears_in_catalog_and_list(agent_and_direct_packs, trusted_actor):
    actor = trusted_actor(permissions=list(PERMS))
    rows = capability_catalog.available_employees(actor.context)
    ids = [r["employee_id"] for r in rows]
    assert "xc-smart-accountant" in ids, ids
    assert "csv-full-read-employee" in ids, ids
    assert "untrusted-direct" not in ids, "direct_python 包仍须通过直跑信任校验"
    assert "denied-by-tenant" not in ids, "租户/宿主授权拒绝的员工仍须隐藏"
    assert "disabled-pack" not in ids

    listed = _registered_router_employee("list", {}, actor.context, "standard", "")
    assert listed["success"] is True
    assert "xc-smart-accountant" in {r["employee_id"] for r in listed["data"]}


def test_employee_catalog_still_requires_live_permissions(agent_and_direct_packs, trusted_actor):
    actor = trusted_actor(permissions=[])
    assert capability_catalog.available_employees(actor.context) == []


def test_rank_available_employees_matches_accountant_name(agent_and_direct_packs):
    rows = [{"employee_id": "xc-smart-accountant", "label": "XC智能会计", "description": "会计与税务问答"}]
    assert capability_catalog.rank_available_employees("XC智能会计", rows)[0]["employee_id"] == "xc-smart-accountant"
    assert capability_catalog.rank_available_employees("会计", rows)[0]["employee_id"] == "xc-smart-accountant"
