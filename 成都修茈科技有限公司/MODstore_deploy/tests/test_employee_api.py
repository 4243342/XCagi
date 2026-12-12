"""employee_api 模块冒烟（路径解析、路由元数据）。"""

from __future__ import annotations

import os
import types
from unittest.mock import patch

import pytest

import modstore_server.employee_api as employee_api


def test_router_prefix_and_tags() -> None:
    assert employee_api.router.prefix == "/api/employees"
    assert "employees" in employee_api.router.tags


def test_runtime_dir_uses_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path))
    assert employee_api._runtime_dir() == tmp_path


def test_employee_download_jobs_root_creates_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path))
    root = employee_api._employee_download_jobs_root()
    assert root.is_dir()
    assert root.name == "employee_output_downloads"


def test_resolve_taiyangniao_backend_from_env(monkeypatch) -> None:
    with patch.dict(os.environ, {"TAIYANGNIAO_BACKEND_PATH": "/opt/taiyangniao/backend"}):
        data: dict = {}
        employee_api._resolve_taiyangniao_backend(data)
    assert data["taiyangniao_backend_path"] == "/opt/taiyangniao/backend"


@pytest.mark.parametrize(
    "relative",
    [
        "mods/custom",
        "xc/mods/custom",
        "FHD/mods/custom",
        "mods/industry",
        "mods",
        "XCAGI/mods",
    ],
)
def test_taiyangniao_backend_resolves_editable_and_installed_roots(tmp_path, monkeypatch, relative):
    backend = tmp_path / relative / "taiyangniao-pro" / "backend"
    backend.mkdir(parents=True)
    monkeypatch.delenv("TAIYANGNIAO_BACKEND_PATH", raising=False)
    monkeypatch.setenv("MODSTORE_REPO_ROOT", str(tmp_path))
    data = {}
    employee_api._resolve_taiyangniao_backend(data)
    assert data["taiyangniao_backend_path"] == str(backend)


@pytest.mark.parametrize("field", ["taiyangniao_backend_path", "source_backend_path"])
def test_taiyangniao_backend_keeps_explicit_request_path(monkeypatch, field):
    monkeypatch.setenv("TAIYANGNIAO_BACKEND_PATH", "/another/backend")
    data = {field: "/selected/backend"}
    employee_api._resolve_taiyangniao_backend(data)
    assert data == {field: "/selected/backend"}


def test_example_employee_finds_current_and_historical_sources(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1]
        / "examples/taiyangniao-attendance-employee/backend/employees/taiyangniao_attendance.py"
    )
    spec = importlib.util.spec_from_file_location("attendance_example", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("MODSTORE_REPO_ROOT", str(tmp_path))
    explicit = tmp_path / "selected/backend"
    candidates = module._candidate_backend_dirs({}, {"source_backend_path": str(explicit)})
    assert candidates[:2] == [source.parent.parent / "vendor", explicit]
    for relative in (
        "mods/custom",
        "xc/mods/custom",
        "FHD/mods/custom",
        "mods/industry",
        "mods",
        "XCAGI/mods",
    ):
        assert tmp_path / relative / "taiyangniao-pro/backend" in candidates
    assert len(candidates) == len(set(candidates))


@pytest.mark.asyncio
async def test_execute_endpoint_offloads_blocking_employee_runtime(monkeypatch) -> None:
    calls: list[dict] = []

    class Runtime:
        def execute_task(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True}

    offloaded: list[object] = []

    async def fake_run_in_threadpool(func, **kwargs):
        offloaded.append(func)
        return func(**kwargs)

    monkeypatch.setattr(employee_api, "_user_may_execute_employee_pack", lambda *_a: True)
    monkeypatch.setattr(employee_api, "get_default_employee_client", lambda: Runtime())
    monkeypatch.setattr(employee_api, "run_in_threadpool", fake_run_in_threadpool)
    result = await employee_api.execute_employee_task_endpoint(
        "employee-a",
        "只读任务",
        {"dry_run": True},
        db=object(),
        user=types.SimpleNamespace(id=7),
    )
    assert result == {"ok": True}
    assert len(offloaded) == 1
    assert calls == [
        {
            "employee_id": "employee-a",
            "task": "只读任务",
            "input_data": {"dry_run": True},
            "user_id": 7,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("employee_id", "admin", "expected"),
    [
        ("top-architect", True, 409),
        ("quality-validator", True, 410),
        ("top-architect", False, 403),
    ],
)
async def test_duty_exec_admission_does_not_create_a_store_run(
    monkeypatch, employee_id, admin, expected
):
    from fastapi import HTTPException

    user = types.SimpleNamespace(id=7, is_admin=admin)
    monkeypatch.setattr(
        employee_api,
        "_user_may_execute_employee_pack",
        lambda *_: pytest.fail("must reject before opening payload"),
    )
    monkeypatch.setattr(
        employee_api,
        "get_default_employee_client",
        lambda: pytest.fail("must not create a store run"),
    )
    for method in (
        employee_api.execute_employee_task_endpoint,
        employee_api.execute_employee_task_file_endpoint,
    ):
        with pytest.raises(HTTPException) as denied:
            await method(employee_id, task="fixture", db=object(), user=user)
        assert denied.value.status_code == expected
        if admin:
            assert denied.value.detail["management_endpoint"] == "/api/agent/tasks"
            assert "run_id" not in denied.value.detail


@pytest.fixture
def task_http(monkeypatch):
    from unittest.mock import Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modstore_server import webhook_dispatcher

    app = FastAPI()
    app.include_router(employee_api.router)
    app.dependency_overrides[employee_api.get_db] = lambda: object()
    app.dependency_overrides[employee_api._get_current_user] = lambda: types.SimpleNamespace(
        id=7, is_admin=True
    )
    runtime = Mock()
    runtime.execute_task.return_value = {"ok": True}
    monkeypatch.setattr(employee_api, "_user_may_execute_employee_pack", lambda *_: True)
    monkeypatch.setattr(employee_api, "get_default_employee_client", lambda: runtime)
    monkeypatch.setattr(webhook_dispatcher, "publish_event", Mock())
    with TestClient(app) as client:
        yield client, runtime.execute_task


@pytest.mark.parametrize("legacy", [True, False])
def test_task_http_preserves_inputs(task_http, legacy):
    client, execute = task_http
    data = {"order": 34, "nested": {"items": [2, 3]}}
    response = client.post(
        "/api/employees/employee-a/execute",
        params={"task": "检查"} if legacy else {},
        json=data if legacy else {"task": "检查", "input_data": data},
    )
    assert response.status_code == 200
    execute.assert_called_once_with(
        employee_id="employee-a", task="检查", input_data=data, user_id=7
    )


@pytest.mark.parametrize(
    ("employee", "payload", "status"),
    [
        ("employee-a", {"task": " "}, 422),
        ("employee-a", {"task": 2}, 422),
        ("employee-a", {"task": "执行", "input_data": []}, 422),
        ("employee-a", {"task": "执行", "unexpected": True}, 422),
        ("top-architect", {"task": "执行"}, 409),
        ("quality-validator", {"task": "执行"}, 410),
    ],
)
def test_task_http_rejects_invalid_or_management_task(task_http, employee, payload, status):
    client, execute = task_http
    response = client.post(f"/api/employees/{employee}/execute", json=payload)
    assert response.status_code == status
    execute.assert_not_called()


def test_task_http_checks_entitlement(task_http, monkeypatch):
    client, execute = task_http
    monkeypatch.setattr(employee_api, "_user_may_execute_employee_pack", lambda *_: False)
    response = client.post("/api/employees/employee-a/execute", json={"task": "检查"})
    assert response.status_code == 403
    execute.assert_not_called()
