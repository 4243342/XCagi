"""Enterprise XiaoC employee delegation boundary tests."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from modstore_server import agent_butler_api as butler
from modstore_server import employee_executor
from modstore_server import xiaoc_employee_delegate as delegate
from modstore_server.agent_butler_api_merged import (
    _build_messages,
    _butler_tools_with_capabilities,
    _partition_with_capabilities,
)
from modstore_server.models import (
    Base,
    CatalogItem,
    Entitlement,
    PlanTemplate,
    User,
    UserMod,
    UserPlan,
)


@pytest.fixture
def delegate_env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(
        engine,
        tables=[
            model.__table__
            for model in (
                User,
                CatalogItem,
                Entitlement,
                PlanTemplate,
                UserPlan,
                UserMod,
            )
        ],
    )
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    catalog = tmp_path / "catalog"
    (catalog / "files").mkdir(parents=True)
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(catalog))
    monkeypatch.setenv("MODSTORE_EMPLOYEE_MANIFEST_LIBRARY_FALLBACK", "1")
    monkeypatch.setattr("modman.repo_config.resolved_library", lambda _cfg: library)
    monkeypatch.setattr(employee_executor, "get_session_factory", lambda: factory)
    monkeypatch.setattr("modstore_server.webhook_dispatcher.publish_event", lambda *_a, **_k: None)
    with factory() as db:
        enterprise = User(
            id=101,
            username="enterprise",
            email="enterprise@example.test",
            password_hash="fixture",
            is_enterprise=True,
            is_admin=False,
        )
        ordinary = User(
            id=202,
            username="ordinary",
            email="ordinary@example.test",
            password_hash="fixture",
            is_enterprise=False,
            is_admin=False,
        )
        admin = User(
            id=606,
            username="admin",
            email="admin@example.test",
            password_hash="fixture",
            is_admin=True,
        )
        author = User(
            id=999,
            username="other-author",
            email="author@example.test",
            password_hash="fixture",
        )
        db.add_all([enterprise, ordinary, admin, author])
        db.flush()
        for pid, name, desc, public, price in [
            ("public-free", "免费员工", "公开免费的 AI 员工", True, 0),
            ("public-paid", "付费员工", "需要订阅的 AI 员工", True, 10),
            ("entitled-employee", "已购员工", "当前账号已授权的 AI 员工", False, 10),
            ("private-employee", "他人员工", "其他账号的私有 AI 员工", False, 10),
        ]:
            manifest = {
                "id": pid,
                "name": name,
                "description": desc,
                "artifact": "employee_pack",
                "version": "1.0.0",
                "employee_config_v2": {"cognition": {"system_prompt": f"FIXTURE-{pid}"}},
            }
            with zipfile.ZipFile(catalog / "files" / f"{pid}.xcemp", "w") as archive:
                archive.writestr(f"{pid}/manifest.json", json.dumps(manifest))
            db.add(
                CatalogItem(
                    pkg_id=pid,
                    name=name,
                    description=desc,
                    version="1.0.0",
                    artifact="employee_pack",
                    author_id=999,
                    is_public=public,
                    price=price,
                    stored_filename=f"{pid}.xcemp",
                )
            )
        db.flush()
        entitled_id = db.query(CatalogItem).filter_by(pkg_id="entitled-employee").one().id
        db.add(
            Entitlement(
                user_id=101,
                catalog_id=entitled_id,
                entitlement_type="purchase",
                is_active=True,
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        db.add(PlanTemplate(id="generic", name="Generic subscription"))
        db.commit()
        users = {
            101: enterprise,
            202: ordinary,
            606: admin,
        }
    (catalog / "packages.json").write_text(json.dumps({"packages": []}), encoding="utf-8")

    class FakeClient:
        def __init__(self):
            self.calls: list[dict] = []
            self.result = {
                "status": "ok",
                "outputs": [{"handler": "llm_md", "output": "已按任务生成结果"}],
            }
            self.error: Exception | None = None

        def execute_task(self, **kwargs):
            self.calls.append(kwargs)
            if self.error is not None:
                raise self.error
            return self.result

    fake_client = FakeClient()
    monkeypatch.setattr(delegate, "get_default_employee_client", lambda: fake_client)
    return SimpleNamespace(
        factory=factory,
        users=users,
        client=fake_client,
    )


def _db(delegate_env):
    return delegate_env.factory()


def test_authorized_employees_and_tool_schema_are_account_scoped(delegate_env):
    with _db(delegate_env) as db:
        enterprise = db.get(User, 101)
        employees = delegate.authorized_employees(db, enterprise)
        assert {row["employee_id"] for row in employees} == {
            "public-free",
            "entitled-employee",
        }
        assert all("他人员工" not in row["name"] for row in employees)


@pytest.mark.asyncio
async def test_butler_tools_and_prompt_include_only_account_employees(delegate_env):
    with _db(delegate_env) as db:
        enterprise = db.get(User, 101)
        ordinary = db.get(User, 202)
        tools = await _butler_tools_with_capabilities(enterprise, [], db=db)
        by_name = {tool["function"]["name"]: tool["function"] for tool in tools}
        assert "delegate_employee" in by_name
        schema = by_name["delegate_employee"]["parameters"]["properties"]
        assert set(schema["employee_id"]["enum"]) == {"public-free", "entitled-employee"}
        assert "已购员工" in by_name["delegate_employee"]["description"]

        ordinary_tools = await _butler_tools_with_capabilities(ordinary, [], db=db)
        assert "delegate_employee" not in {tool["function"]["name"] for tool in ordinary_tools}
        assert delegate.employee_delegate_context(ordinary, db) == ""

        body = SimpleNamespace(
            messages=[SimpleNamespace(role="user", content="帮我处理这个月工资条")]
        )
        enterprise_messages = _build_messages(body, None, user=enterprise, db=db)
        system = enterprise_messages[0]["content"]
        assert "delegate_employee" in system and "已购员工" in system
        ordinary_messages = _build_messages(body, None, user=ordinary, db=db)
        assert "delegate_employee" not in ordinary_messages[0]["content"]


@pytest.mark.asyncio
async def test_delegate_executes_with_signed_in_user_and_returns_verified_result(delegate_env):
    with _db(delegate_env) as db:
        enterprise = db.get(User, 101)
        receipts: list[dict] = []
        page, brief = await _partition_with_capabilities(
            [
                {
                    "id": "call-1",
                    "name": "delegate_employee",
                    "args": {"employee_id": "entitled-employee", "task": "生成本月工资条"},
                }
            ],
            user=enterprise,
            db=db,
            request_id="turn-1",
            receipts=receipts,
        )
        assert page == []
        assert delegate_env.client.calls == [
            {
                "employee_id": "entitled-employee",
                "task": "生成本月工资条",
                "input_data": {},
                "user_id": 101,
            }
        ]
        assert "已购员工" in brief and "已按任务生成结果" in brief
        assert receipts[0]["name"] == "delegate_employee"
        result = receipts[0]["result"]
        assert result["success"] is True
        assert result["execution_state"] == "completed"
        assert result["request_id"] == "employee-butler:turn-1:0"
        assert result["reply_text"] == "已按任务生成结果"
        assert result["employee_id"] == "entitled-employee"


@pytest.mark.asyncio
async def test_delegate_rejects_unauthorized_or_non_enterprise_without_execution(delegate_env):
    with _db(delegate_env) as db:
        enterprise = db.get(User, 101)
        receipts: list[dict] = []
        page, brief = await _partition_with_capabilities(
            [
                {
                    "id": "call-1",
                    "name": "delegate_employee",
                    "args": {"employee_id": "private-employee", "task": "读取隐私数据"},
                }
            ],
            user=enterprise,
            db=db,
            request_id="turn-2",
            receipts=receipts,
        )
        assert page == []
        assert delegate_env.client.calls == []
        result = receipts[0]["result"]
        assert result["success"] is False
        assert result["execution_state"] == "rejected"
        assert "未授权" in result["message"]
        assert "他人员工" not in brief

        ordinary = db.get(User, 202)
        rejected = await delegate.employee_delegate_receipt(
            ordinary,
            db,
            "delegate_employee",
            {"employee_id": "public-free", "task": "任意任务"},
            request_id="turn-3",
            index=0,
        )
        assert rejected["success"] is False
        assert rejected["execution_state"] == "rejected"
        assert delegate_env.client.calls == []


@pytest.mark.asyncio
async def test_delegate_failure_and_unknown_receipts_stop_remaining_calls(delegate_env):
    with _db(delegate_env) as db:
        enterprise = db.get(User, 101)
        delegate_env.client.result = {
            "status": "ok",
            "outputs": [{"ok": False, "error": "员工额度不足"}],
        }
        receipts: list[dict] = []
        page, brief = await _partition_with_capabilities(
            [
                {
                    "id": "call-1",
                    "name": "delegate_employee",
                    "args": {"employee_id": "public-free", "task": "生成报表"},
                },
                {"id": "call-2", "name": "navigate", "args": {"route": "/workbench"}},
            ],
            user=enterprise,
            db=db,
            request_id="turn-4",
            receipts=receipts,
        )
        assert page == []
        result = receipts[0]["result"]
        assert result["success"] is False and result["execution_state"] == "failed"
        assert "员工额度不足" in result["message"]
        assert "未完成" in brief and "员工额度不足" in brief

        delegate_env.client.error = RuntimeError("upstream timeout")
        unknown = await delegate.employee_delegate_receipt(
            enterprise,
            db,
            "delegate_employee",
            {"employee_id": "public-free", "task": "生成报表"},
            request_id="turn-5",
            index=0,
        )
        assert unknown["success"] is False
        assert unknown["execution_state"] == "unknown"
        assert unknown["requires_reconciliation"] is True
        assert "勿重复提交" in unknown["message"]


@pytest.mark.asyncio
async def test_delegate_allows_one_employee_task_per_turn(delegate_env):
    with _db(delegate_env) as db:
        enterprise = db.get(User, 101)
        receipts: list[dict] = []
        await _partition_with_capabilities(
            [
                {
                    "id": "call-1",
                    "name": "delegate_employee",
                    "args": {"employee_id": "public-free", "task": "任务一"},
                },
                {
                    "id": "call-2",
                    "name": "delegate_employee",
                    "args": {"employee_id": "entitled-employee", "task": "任务二"},
                },
            ],
            user=enterprise,
            db=db,
            request_id="turn-6",
            receipts=receipts,
        )
        assert len(delegate_env.client.calls) == 1
        assert receipts[0]["result"]["success"] is True
        assert receipts[1]["result"]["execution_state"] == "rejected"
        assert "每轮只执行一个" in receipts[1]["result"]["message"]


@pytest.mark.asyncio
async def test_enterprise_stream_route_returns_delegation_receipts(monkeypatch):
    user = SimpleNamespace(id=101, is_enterprise=True, is_admin=False, deleted_at=None)
    payload = {
        "text": "",
        "tool_calls": [],
        "capability_receipts": [
            {
                "tool_call_id": "call-1",
                "name": "delegate_employee",
                "result": {
                    "request_id": "employee-butler:turn-7:0",
                    "success": True,
                    "execution_state": "completed",
                    "employee_id": "entitled-employee",
                    "employee_name": "已购员工",
                    "reply_text": "已按任务生成结果",
                    "message": "",
                },
            }
        ],
        "conversation_id": 12,
        "charge_amount": 0.0,
    }
    monkeypatch.setattr(butler, "butler_chat", AsyncMock(return_value=payload))
    app = FastAPI()
    app.include_router(butler.router)
    app.dependency_overrides[butler._get_current_user] = lambda: user
    app.dependency_overrides[butler.get_db] = lambda: object()
    with TestClient(app) as api:
        response = api.post(
            "/api/agent/butler/chat/stream",
            json={
                "messages": [{"role": "user", "content": "帮我处理任务"}],
                "request_id": "turn-7",
            },
        )
    assert response.status_code == 200
    assert "employee-butler:turn-7:0" in response.text
    assert "delegate_employee" in response.text
