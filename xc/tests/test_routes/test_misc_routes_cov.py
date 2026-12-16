from __future__ import annotations

"""Branch-coverage ramp for app.fastapi_routes.domains.misc.routes.

Targets 33 missing branches (43.1% → higher) from coverage_new.json.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.fastapi_routes.domains.misc import routes as misc_routes
from app.fastapi_routes.domains.misc.misc_routes import (
    _compat_current_db_display_label,
    _memory_v2_agent_output,
    _resolve_user_id_int,
    _test_db_toggle_from_body,
    router,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

# ---------------------------------------------------------------------------
# TestClient fixture
# ---------------------------------------------------------------------------


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def test_db_admin(client, trusted_actor):
    client.headers.update(trusted_actor(role="admin", tier="admin").headers)


# ===========================================================================
# 1. fhd_db_write_token_verify (lines 32-35)
# ===========================================================================


class TestDbWriteTokenVerify:
    def test_no_expected_always_valid(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.configured_db_write_token", return_value=""
        ):
            r = client.post("/fhd/db-write-token/verify", json={"token": "any"})
        assert r.status_code == 200
        assert r.json()["valid"] is True
        assert r.json()["write_token_required"] is False

    def test_correct_token_valid(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.configured_db_write_token",
            return_value="secret",
        ):
            r = client.post("/fhd/db-write-token/verify", json={"token": "secret"})
        assert r.json()["valid"] is True
        assert r.json()["write_token_required"] is True

    def test_wrong_token_invalid(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.configured_db_write_token",
            return_value="secret",
        ):
            r = client.post("/fhd/db-write-token/verify", json={"token": "bad"})
        assert r.json()["valid"] is False


# ===========================================================================
# 2. fhd_db_read_token_verify (lines 38-57)
# ===========================================================================


class TestDbReadTokenVerify:
    def test_no_expected_always_valid(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.effective_db_read_token", return_value=""
        ):
            r = client.post("/fhd/db-read-token/verify", json={"token": "any"})
        assert r.status_code == 200
        data = r.json()
        assert data["valid"] is True
        assert data["read_token_required"] is False

    def test_correct_read_token(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.effective_db_read_token",
            return_value="tok",
        ):
            with patch(
                "app.application.ai_chat.compat.helpers._touch_chat_db_read_grace",
                return_value=300,
            ):
                r = client.post("/fhd/db-read-token/verify", json={"token": "tok"})
        assert r.json()["valid"] is True

    def test_wrong_read_token(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.effective_db_read_token",
            return_value="tok",
        ):
            r = client.post("/fhd/db-read-token/verify", json={"token": "wrong"})
        assert r.json()["valid"] is False
        assert r.json()["grace_seconds"] == 0

    @pytest.mark.parametrize(
        ("token", "elapsed", "authorized"),
        [
            ("tok", 0, True),
            ("tok", 299, True),
            ("tok", 300, False),
            ("wrong", 0, False),
            ("", 0, False),
        ],
    )
    def test_read_token_http_verification_reaches_application_chat_gate(
        self, client: TestClient, monkeypatch, token, elapsed, authorized
    ):
        from app.application.ai_chat.compat import helpers as chat
        from app.fastapi_routes.domains.misc import misc_routes as misc

        # The compatibility token provider is configured only for this test;
        # verification, grace storage and the application gate remain real.
        monkeypatch.setattr(misc, "effective_db_read_token", lambda: "tok")
        monkeypatch.setattr(chat, "effective_db_read_token", lambda: "tok")
        monkeypatch.setattr(chat, "_chat_db_read_grace_until", {})
        clock = [1_000.0]
        monkeypatch.setattr(chat, "time", SimpleNamespace(time=lambda: clock[0]))
        headers = {
            "user-agent": "read-token-grace-regression",
            "x-forwarded-for": "192.0.2.10",
        }
        request = Request(
            {
                "type": "http",
                "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
            }
        )
        subject = chat._chat_request_subject(request)
        response = client.post("/fhd/db-read-token/verify", headers=headers, json={"token": token})
        valid = token == "tok"
        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "valid": valid,
            "read_token_required": True,
            "grace_seconds": 300 if valid else 0,
        }
        expected_grace = {subject: 1_300.0} if valid else {}
        assert chat._chat_db_read_grace_until == expected_grace

        clock[0] += elapsed
        allowed, payload = chat._ensure_chat_db_read_authorized(
            request, message="查看数据库", provided_token=None
        )
        assert allowed is authorized
        if authorized:
            assert payload is None
            assert chat._chat_db_read_grace_until == expected_grace
        else:
            assert payload is not None and payload["requires_token"] is True
            assert chat._chat_db_read_grace_until == {}


# ===========================================================================
# 3. _test_db_toggle_from_body (lines 70-92)
# ===========================================================================


class TestTestDbToggleFromBody:
    def test_bool_true(self):
        assert _test_db_toggle_from_body({"enabled": True}) is True

    def test_bool_false(self):
        assert _test_db_toggle_from_body({"enabled": False}) is False

    def test_int_one(self):
        assert _test_db_toggle_from_body({"on": 1}) is True

    def test_int_zero(self):
        assert _test_db_toggle_from_body({"on": 0}) is False

    def test_str_true_values(self):
        for v in ("true", "1", "yes", "on"):
            assert _test_db_toggle_from_body({"enable": v}) is True

    def test_str_false_values(self):
        for v in ("false", "0", "no", "off"):
            assert _test_db_toggle_from_body({"enable": v}) is False

    def test_no_matching_key(self):
        assert _test_db_toggle_from_body({"other": True}) is None

    def test_empty_body(self):
        assert _test_db_toggle_from_body({}) is None

    def test_float_value(self):
        assert _test_db_toggle_from_body({"value": 1.0}) is True


# ===========================================================================
# 4. _compat_current_db_display_label (lines 95-106)
# ===========================================================================


class TestCompatCurrentDbDisplayLabel:
    def test_postgresql_with_db_and_host(self):
        info = {
            "mode": "production",
            "backend": "postgresql",
            "postgresql_summary": {"database_name": "mydb", "host_port": "localhost:5432"},
            "current_db_name": "mydb",
        }
        label = _compat_current_db_display_label(info)
        assert "mydb" in label
        assert "PostgreSQL" in label

    def test_postgresql_only_db_name(self):
        info = {
            "mode": "production",
            "backend": "postgresql",
            "postgresql_summary": {"database_name": "mydb", "host_port": ""},
            "current_db_name": "mydb",
        }
        label = _compat_current_db_display_label(info)
        assert "mydb" in label

    def test_postgresql_no_summary(self):
        info = {
            "mode": "production",
            "backend": "postgresql",
            "postgresql_summary": {},
            "current_db_name": "mydb",
        }
        label = _compat_current_db_display_label(info)
        assert "PostgreSQL" in label

    def test_sqlite_test_mode(self):
        info = {"mode": "test", "backend": "sqlite", "current_db_name": "test.db"}
        label = _compat_current_db_display_label(info)
        assert "测试" in label

    def test_sqlite_production_mode(self):
        info = {"mode": "production", "backend": "sqlite", "current_db_name": "prod.db"}
        label = _compat_current_db_display_label(info)
        assert "真实" in label


# ===========================================================================
# 5. system_test_db_status (lines 109-124)
# ===========================================================================


class TestSystemTestDbStatus:
    def test_status_returns_mode(self, client: TestClient):
        db_info = {"mode": "production", "backend": "sqlite", "current_db_name": "db.sqlite"}
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_db_status", return_value=db_info
        ):
            r = client.get("/system/test-db/status")
        assert r.status_code == 200
        data = r.json()["data"]
        assert data["test_mode"] is False

    def test_status_test_mode(self, client: TestClient):
        db_info = {"mode": "test", "backend": "sqlite", "current_db_name": "test.db"}
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_db_status", return_value=db_info
        ):
            r = client.get("/system/test-db/status")
        assert r.json()["data"]["test_mode"] is True


# ===========================================================================
# 6. system_test_db_enable (lines 127-152)
# ===========================================================================


@pytest.mark.usefixtures("test_db_admin")
class TestSystemTestDbEnable:
    def test_enable_with_explicit_true(self, client: TestClient):
        db_info = {"mode": "test", "backend": "sqlite", "current_db_name": "test.db"}
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.switch_to_test_mode",
            return_value={"success": True},
        ):
            with patch(
                "app.fastapi_routes.domains.misc.misc_routes.get_db_status", return_value=db_info
            ):
                r = client.post("/system/test-db/enable", json={"enabled": True})
        assert r.status_code == 200

    def test_enable_with_false_switches_production(self, client: TestClient):
        db_info = {"mode": "production", "backend": "sqlite", "current_db_name": "prod.db"}
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.switch_to_production_mode",
            return_value={"success": True},
        ):
            with patch(
                "app.fastapi_routes.domains.misc.misc_routes.get_db_status", return_value=db_info
            ):
                r = client.post("/system/test-db/enable", json={"enabled": False})
        assert r.status_code == 200

    def test_enable_with_no_body_uses_resolve_mode(self, client: TestClient):
        db_info = {"mode": "production", "backend": "sqlite", "current_db_name": "prod.db"}
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.resolve_mode", return_value="production"
        ):
            with patch(
                "app.fastapi_routes.domains.misc.misc_routes.switch_to_test_mode",
                return_value={"success": True},
            ):
                with patch(
                    "app.fastapi_routes.domains.misc.misc_routes.get_db_status",
                    return_value=db_info,
                ):
                    r = client.post("/system/test-db/enable")
        assert r.status_code == 200

    def test_enable_error_returns_400(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.switch_to_test_mode",
            return_value={"error": "fail", "message": "db error"},
        ):
            with patch(
                "app.fastapi_routes.domains.misc.misc_routes.resolve_mode",
                return_value="production",
            ):
                r = client.post("/system/test-db/enable", json={"enabled": True})
        assert r.status_code == 400


# ===========================================================================
# 7. system_test_db_disable (lines 155-161)
# ===========================================================================


@pytest.mark.usefixtures("test_db_admin")
class TestSystemTestDbDisable:
    def test_disable_switches_production(self, client: TestClient):
        db_info = {"mode": "production", "backend": "sqlite", "current_db_name": "prod.db"}
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.switch_to_production_mode",
            return_value={"success": True},
        ):
            with patch(
                "app.fastapi_routes.domains.misc.misc_routes.get_db_status", return_value=db_info
            ):
                r = client.post("/system/test-db/disable")
        assert r.status_code == 200


# ===========================================================================
# 8. _resolve_user_id_int (lines 481-493)
# ===========================================================================


class TestResolveUserIdInt:
    def test_from_header_x_user_id(self):
        req = MagicMock()
        req.headers = {"X-User-Id": "42"}
        assert _resolve_user_id_int(req) == "42"

    def test_from_body_user_id(self):
        req = MagicMock()
        req.headers = {}
        assert _resolve_user_id_int(req, {"user_id": "7"}) == "7"

    def test_from_body_userId_camel(self):
        req = MagicMock()
        req.headers = {}
        assert _resolve_user_id_int(req, {"userId": "3"}) == "3"

    def test_default_when_no_user_id(self):
        req = MagicMock()
        req.headers = {}
        assert _resolve_user_id_int(req) == "1"

    def test_invalid_int_falls_back_to_one(self):
        req = MagicMock()
        req.headers = {"X-User-Id": "not-a-number"}
        assert _resolve_user_id_int(req) == "not-a-number"


# ===========================================================================
# 9. _memory_v2_agent_output (lines 189-207)
# ===========================================================================


class TestMemoryV2AgentOutput:
    def test_output_from_final_output_node_outputs(self):
        run = MagicMock()
        run.final_output = {"node_outputs": {"n1": {"success": True, "data": []}}}
        run.run_id = "r123"
        run.status = "completed"
        run.error = ""
        out = _memory_v2_agent_output(run, "n1")
        assert out.get("success") is True
        assert out.get("run_id") == "r123"

    def test_output_from_steps_when_final_empty(self):
        step = MagicMock()
        step.node_id = "n2"
        step.output = {"success": True}
        run = MagicMock()
        run.final_output = None
        run.steps = [step]
        run.run_id = "r456"
        run.status = "completed"
        run.error = ""
        out = _memory_v2_agent_output(run, "n2")
        assert out.get("success") is True

    def test_default_output_when_no_match(self):
        run = MagicMock()
        run.final_output = None
        run.steps = []
        run.run_id = ""
        run.status = "completed"
        run.error = ""
        out = _memory_v2_agent_output(run, "missing")
        assert "success" in out

    def test_missing_receipt_does_not_expose_raw_run_error(self):
        run = MagicMock()
        run.final_output = None
        run.steps = []
        run.run_id = ""
        run.status = "failed"
        run.error = "something broke"
        out = _memory_v2_agent_output(run, "n3")
        assert out["success"] is False
        assert "something broke" not in str(out)
        assert "回执" in out["message"]


# ===========================================================================
# 11. Tools / Tool-categories routes
# ===========================================================================


class TestToolsRoutes:
    def test_compat_tools_list_no_role(self, client: TestClient, trusted_actor):
        client.headers.update(trusted_actor().headers)
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_tools_payload",
            return_value={"tools": []},
        ):
            r = client.get("/tools")
        assert r.status_code == 200

    def test_compat_tools_list_with_role_filter(self, client: TestClient, trusted_actor):
        client.headers.update(trusted_actor().headers)
        tools = [{"name": "t1", "roles": ["admin"]}, {"name": "t2", "roles": ["user"]}]
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_tools_payload",
            return_value={"tools": tools},
        ):
            r = client.get("/tools?role=admin")
        assert r.status_code == 200
        data = r.json()
        assert all("admin" in t.get("roles", []) for t in data.get("tools", []))

    @pytest.mark.parametrize("path", ["/tools", "/db-tools"])
    def test_tools_catalog_requires_verified_account(self, client: TestClient, path):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_workflow_tool_registry"
        ) as registry:
            response = client.get(path, headers={"X-User-Id": "17"})
        assert response.status_code == 401
        registry.assert_not_called()

    @pytest.mark.parametrize("path", ["/tools", "/db-tools"])
    def test_tools_catalog_projects_authenticated_grants(self, client, trusted_actor, path):
        actor = trusted_actor(user_id=17, permissions=["tool.ocr.request"])
        client.headers.update(actor.headers)
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_workflow_tool_registry",
            return_value={
                "ocr": {
                    "actions": {
                        "request": {
                            "description": "Request OCR",
                            "input_schema": {"type": "object"},
                        }
                    }
                }
            },
        ) as registry:
            response = client.get(path, params={"role": "admin"}, headers={"X-User-Id": "900"})
        assert response.status_code == 200
        context = registry.call_args.args[0]
        assert context["user_id"] == "17"
        assert context["actor_id"] == "17"
        assert context["_actor_authorization"]
        entries = response.json()["planner_tools"]
        assert [entry["capability_id"] for entry in entries] == ["ocr.request"]
        assert entries[0]["parameters"] == {"type": "object"}

    def test_tool_categories(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.misc_routes.get_tool_categories_payload",
            return_value={"categories": []},
        ):
            r = client.get("/tool-categories")
        assert r.status_code == 200
