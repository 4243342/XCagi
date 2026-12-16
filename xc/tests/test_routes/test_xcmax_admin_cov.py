"""Administration of market accounts, impersonation and user profiles."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import app.fastapi_routes.xcmax_admin as admin_routes
from tests.fixtures.xcmax_admin_routes import (
    admin_request_with_query,
    assert_admin_list,
    authenticated_admin,
)
from tests.fixtures.xcmax_admin_routes import client as client


@contextmanager
def impersonation_session(session_update):
    with (
        patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value="sid123",
        ),
        patch(
            "app.application.session_account_meta.load_session_account_meta",
            return_value={"account_kind": "admin", "market_is_admin": True},
        ),
        patch(session_update),
        patch(
            "app.application.market_account.resolve_valid_market_access_token",
            new=AsyncMock(return_value="Bearer tok"),
        ),
        patch(
            "app.enterprise.mod_entitlements.refresh_session_entitlements_from_market",
            new=AsyncMock(return_value=["mod1"]),
        ),
        patch("app.enterprise.mod_entitlements.persist_entitlements_to_session_row"),
        patch(
            "app.enterprise.mod_entitlements.reload_enterprise_mods_after_login",
            new=AsyncMock(),
        ),
        patch("app.application.session_account_meta.audit_admin_action"),
    ):
        yield None


class TestAdminSetUserProfileDeep:
    """Cover the new user creation and entitled_industries validation branches."""

    def _make_user(self, **kwargs):
        user = MagicMock()
        user.username = kwargs.get("username", "existing")
        user.tier = kwargs.get("tier", "")
        user.industry_id = kwargs.get("industry_id", "")
        user.account_tier = kwargs.get("account_tier")
        user.budget_range = kwargs.get("budget_range", "")
        user.entitled_industries = kwargs.get("entitled_industries", [])
        user.market_user_id = kwargs.get("market_user_id")
        return user

    @pytest.mark.asyncio
    async def test_market_user_id_survives_username_change(self):
        req = admin_request_with_query()
        existing = self._make_user(
            username="old-name",
            market_user_id=81,
            tier="enterprise",
            entitled_industries=["通用"],
        )
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.side_effect = [existing, None]
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                81,
                {"username": "new-name", "tier": "enterprise"},
            )
        assert result["success"] is True
        assert result["data"]["market_user_id"] == 81
        assert existing.username == "new-name"

    @pytest.mark.asyncio
    async def test_market_user_id_username_conflict_returns_409(self):
        req = admin_request_with_query()
        by_id = self._make_user(username="customer-a", market_user_id=82)
        by_username = self._make_user(username="customer-b", market_user_id=83)
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.side_effect = [
            by_id,
            by_username,
        ]
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                82,
                {"username": "customer-b"},
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 409

    @pytest.mark.asyncio
    async def test_new_user_creation(self):
        """Lines 717-718: user not found → create new User."""
        req = admin_request_with_query()
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = None
        mock_db.query.return_value = mock_query
        new_user = self._make_user(username="newuser", tier="", entitled_industries=[])
        mock_user_class = MagicMock(return_value=new_user)

        # get_db is used as `with get_db() as db:` — need context manager
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False

        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
            patch("app.db.models.user.User", mock_user_class),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                1,
                {"username": "newuser", "tier": "personal"},
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        mock_db.add.assert_called_once()
        mock_db.flush.assert_called_once()
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_industry_id_not_in_entitled_provided_returns_422(self):
        """Lines 735-742: industry_id not in provided entitled_industries → 422."""
        req = admin_request_with_query()
        existing = self._make_user(username="u1", entitled_industries=["retail"])
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = existing
        mock_db.query.return_value = mock_query
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False

        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                1,
                {
                    "username": "u1",
                    "industry_id": "manufacturing",
                    "entitled_industries": ["retail", "services"],
                },
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 422

    @pytest.mark.asyncio
    async def test_industry_id_not_provided_entitled_merges(self):
        """Lines 744-746: industry_id provided, entitled not provided → merge."""
        req = admin_request_with_query()
        existing = self._make_user(username="u1", entitled_industries=["retail"])
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = existing
        mock_db.query.return_value = mock_query
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False

        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                1,
                {"username": "u1", "industry_id": "manufacturing"},
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        # entitled_industries should be set
        assert existing.entitled_industries is not None

    @pytest.mark.asyncio
    async def test_set_all_fields_success(self):
        """Lines 749, 751, 753, 755, 757, 758->761: set tier, industry_id, budget_range, account_tier, entitled."""
        req = admin_request_with_query()
        existing = self._make_user(username="u1", tier="", entitled_industries=[])
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = existing
        mock_db.query.return_value = mock_query
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False

        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                1,
                {
                    "username": "u1",
                    "tier": "enterprise",
                    "industry_id": "retail",
                    "budget_range": "100k-500k",
                    "account_tier": "pro",
                    "entitled_industries": ["retail"],
                },
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        assert existing.tier == "enterprise"
        assert existing.industry_id == "retail"
        assert existing.budget_range == "100k-500k"

    @pytest.mark.asyncio
    async def test_personal_tier_clears_account_tier(self):
        """Lines 756-757: tier=personal and no account_tier → clear account_tier."""
        req = admin_request_with_query()
        existing = self._make_user(username="u1", tier="personal", account_tier="pro")
        mock_db = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value.first.return_value = existing
        mock_db.query.return_value = mock_query
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False

        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                1,
                {"username": "u1", "tier": "personal"},
            )
        assert isinstance(result, dict)
        assert result["success"] is True
        assert existing.account_tier is None

    @pytest.mark.asyncio
    async def test_db_error_returns_500(self):
        """Lines 771-773: DB error → 500."""
        req = admin_request_with_query()
        mock_get_db = MagicMock()
        mock_get_db.return_value.__enter__.side_effect = ConnectionError("db down")
        mock_get_db.return_value.__exit__.return_value = False

        with (
            authenticated_admin(),
            patch("app.db.session.get_db", mock_get_db),
        ):
            result = await admin_routes.admin_set_user_profile(
                req,
                1,
                {"username": "u1"},
            )
        assert isinstance(result, JSONResponse)
        assert result.status_code == 500


class TestAdminActivateEnterpriseImpersonation:
    """Cover the full activate-enterprise flow."""

    def test_missing_bridge_token_returns_400(self, client: TestClient):
        """Line 945: no bridge_token → 400."""
        resp = client.post("/api/xcmax/admin/impersonate/activate-enterprise", json={})
        assert resp.status_code == 400

    def test_empty_bridge_token_returns_400(self, client: TestClient):
        """Line 945: empty bridge_token → 400."""
        resp = client.post(
            "/api/xcmax/admin/impersonate/activate-enterprise",
            json={"bridge_token": "  "},
        )
        assert resp.status_code == 400

    def test_invalid_bridge_token_returns_400(self, client: TestClient):
        """Lines 947-951: consume returns None → 400."""
        with patch(
            "app.application.impersonation_bridge.consume_impersonation_bridge_token",
            return_value=None,
        ):
            resp = client.post(
                "/api/xcmax/admin/impersonate/activate-enterprise",
                json={"bridge_token": "invalid"},
            )
        assert resp.status_code == 400

    def test_value_error_returns_400(self, client: TestClient):
        """Lines 959-960: mirror raises ValueError → 400."""
        with (
            patch(
                "app.application.impersonation_bridge.consume_impersonation_bridge_token",
                return_value="admin-sid",
            ),
            patch(
                "app.application.impersonation_bridge.mirror_admin_impersonation_to_enterprise_session",
                side_effect=ValueError("bad session"),
            ),
        ):
            resp = client.post(
                "/api/xcmax/admin/impersonate/activate-enterprise",
                json={"bridge_token": "valid"},
            )
        assert resp.status_code == 400
        assert resp.json()["message"] == "代管会话无法激活，请核对登录状态"
        assert "bad session" not in resp.text

    def test_success_with_enterprise_session_id(self, client: TestClient):
        """Lines 952-961: success path with enterprise_session_id in body."""
        with (
            patch(
                "app.application.impersonation_bridge.consume_impersonation_bridge_token",
                return_value="admin-sid",
            ),
            patch(
                "app.application.impersonation_bridge.mirror_admin_impersonation_to_enterprise_session",
                return_value="ent-sid",
            ),
        ):
            resp = client.post(
                "/api/xcmax/admin/impersonate/activate-enterprise",
                json={"bridge_token": "valid", "enterprise_session_id": "ent-123"},
            )
        assert resp.status_code == 200
        assert resp.json()["session_id"] == "ent-sid"

    def test_success_with_cookie_session(self, client: TestClient):
        """Lines 953-955: use cookie for enterprise_sid."""
        with (
            patch(
                "app.application.impersonation_bridge.consume_impersonation_bridge_token",
                return_value="admin-sid",
            ),
            patch(
                "app.application.impersonation_bridge.mirror_admin_impersonation_to_enterprise_session",
                return_value="ent-sid",
            ),
        ):
            client.cookies.set("session_id", "cookie-sid")
            resp = client.post(
                "/api/xcmax/admin/impersonate/activate-enterprise",
                json={"bridge_token": "valid"},
            )
            client.cookies.delete("session_id")
        assert resp.status_code == 200


class TestAdminSetUserProfile:
    """Cover validation branches for admin_set_user_profile."""

    def test_missing_username_422(self, client: TestClient):
        """Lines 691-692: empty username → 422."""
        with authenticated_admin():
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": ""},
            )
        assert resp.status_code == 422

    def test_invalid_tier_422(self, client: TestClient):
        """Lines 693-697: tier not in _VALID_TIERS → 422."""
        with authenticated_admin():
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": "alice", "tier": "superadmin"},
            )
        assert resp.status_code == 422

    def test_invalid_account_tier_422(self, client: TestClient):
        """Lines 699-708: account_tier not in VALID_ACCOUNT_TIERS → 422."""
        with (
            authenticated_admin(),
            patch(
                "app.domain.app_pure.account_tier_derivation.normalize_account_tier",
                return_value=None,
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.VALID_ACCOUNT_TIERS",
                {"normal", "pro", "max", "ultra"},
            ),
        ):
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": "bob", "account_tier": "galaxy"},
            )
        assert resp.status_code == 422

    def test_account_tier_on_non_enterprise_422(self, client: TestClient):
        """Lines 724-728: account_tier set for non-enterprise user → 422."""
        mock_user = MagicMock()
        mock_user.tier = "personal"
        mock_user.entitled_industries = []
        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)
        mock_db.query.return_value.filter.return_value.first.return_value = mock_user

        with (
            authenticated_admin(),
            patch(
                "app.domain.app_pure.account_tier_derivation.normalize_account_tier",
                return_value="pro",
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.VALID_ACCOUNT_TIERS",
                {"normal", "pro", "max", "ultra"},
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.should_have_account_tier",
                return_value=False,
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.merge_entitled_industries",
                return_value=["通用"],
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.validate_industry_in_entitled",
                return_value=True,
            ),
            patch("app.db.session.get_db", return_value=mock_db),
        ):
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": "charlie", "account_tier": "pro"},
            )
        assert resp.status_code == 422

    def test_industry_id_not_in_entitled_provided_422(self, client: TestClient):
        """Lines 734-742: industry_id not in provided entitled_industries → 422."""
        mock_user = MagicMock()
        mock_user.tier = "enterprise"
        mock_user.entitled_industries = ["通用"]
        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)
        mock_db.query.return_value.filter.return_value.first.return_value = mock_user

        with (
            authenticated_admin(),
            patch(
                "app.domain.app_pure.account_tier_derivation.normalize_account_tier",
                return_value=None,
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.VALID_ACCOUNT_TIERS",
                {"normal", "pro", "max", "ultra"},
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.should_have_account_tier",
                return_value=True,
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.merge_entitled_industries",
                return_value=["行业A"],
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.validate_industry_in_entitled",
                return_value=False,
            ),
            patch("app.db.session.get_db", return_value=mock_db),
        ):
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={
                    "username": "dave",
                    "industry_id": "行业B",
                    "entitled_industries": ["行业A"],
                },
            )
        assert resp.status_code == 422

    def test_admin_session_gate_returns_early(self, client: TestClient):
        """Lines 675-677: gate not None → early return."""
        with patch(
            "app.fastapi_routes.xcmax_admin._require_market_admin_session",
            return_value=JSONResponse(
                {"success": False, "message": "需要管理员账号登录后访问"}, status_code=403
            ),
        ):
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": "eve"},
            )
        assert resp.status_code == 403

    def test_entitled_industries_list_passed(self, client: TestClient):
        """Lines 684-689: entitled_raw is list → merge_entitled_industries called."""
        mock_user = SimpleNamespace(
            username="frank",
            market_user_id=1,
            tier="enterprise",
            entitled_industries=["通用"],
            industry_id="",
            account_tier=None,
            budget_range="",
        )
        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)
        mock_db.query.return_value.filter.return_value.first.return_value = mock_user

        with (
            authenticated_admin(),
            patch(
                "app.domain.app_pure.account_tier_derivation.normalize_account_tier",
                return_value=None,
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.VALID_ACCOUNT_TIERS",
                {"normal", "pro"},
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.should_have_account_tier",
                return_value=True,
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.merge_entitled_industries",
                return_value=["通用", "行业A"],
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.validate_industry_in_entitled",
                return_value=True,
            ),
            patch("app.db.session.get_db", return_value=mock_db),
        ):
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": "frank", "entitled_industries": ["通用", "行业A"]},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "success": True,
            "data": {
                "market_user_id": 1,
                "username": "frank",
                "tier": "enterprise",
                "entitled_industries": ["通用", "行业A"],
                "industry_id": "",
                "account_tier": None,
                "budget_range": "",
            },
        }
        assert mock_user.entitled_industries == ["通用", "行业A"]
        mock_db.commit.assert_called_once()
        mock_db.add.assert_not_called()

    def test_db_error_returns_500(self, client: TestClient):
        """Lines 771-773: RECOVERABLE_ERRORS from DB → 500."""
        with (
            authenticated_admin(),
            patch(
                "app.domain.app_pure.account_tier_derivation.normalize_account_tier",
                return_value=None,
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.VALID_ACCOUNT_TIERS",
                {"normal"},
            ),
            patch(
                "app.domain.app_pure.account_tier_derivation.should_have_account_tier",
                return_value=True,
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.merge_entitled_industries",
                return_value=[],
            ),
            patch(
                "app.domain.app_pure.entitled_industries_init.validate_industry_in_entitled",
                return_value=True,
            ),
            patch("app.db.session.get_db", side_effect=RuntimeError("db down")),
        ):
            resp = client.put(
                "/api/xcmax/admin/users/1/profile",
                json={"username": "grace"},
            )
        assert resp.status_code == 500


class TestAdminListUserProfiles:
    def test_gate_blocks(self, client: TestClient):
        """Session gate returns 403."""
        with patch(
            "app.fastapi_routes.xcmax_admin._require_market_admin_session",
            return_value=JSONResponse({"success": False}, status_code=403),
        ):
            resp = client.get("/api/xcmax/admin/users/profiles")
        assert resp.status_code == 403

    def test_db_error_500(self, client: TestClient):
        """DB error → 500."""
        with (
            authenticated_admin(),
            patch("app.db.session.get_db", side_effect=RuntimeError("db")),
        ):
            resp = client.get("/api/xcmax/admin/users/profiles")
        assert resp.status_code == 500

    def test_success_returns_dict(self, client: TestClient):
        """Happy path returns success dict."""
        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)
        mock_db.query.return_value.all.return_value = [
            (41, "alice", "enterprise", "行业A", "pro", "medium", ["通用"])
        ]
        with (
            authenticated_admin(),
            patch("app.db.session.get_db", return_value=mock_db),
        ):
            resp = client.get("/api/xcmax/admin/users/profiles")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["by_market_user_id"]["41"]["tier"] == "enterprise"


class TestAdminRouteHandlers:
    @pytest.mark.asyncio
    async def test_admin_list_market_users(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            "/api/xcmax/admin/market/users",
        )

    @pytest.mark.asyncio
    async def test_admin_list_assignable_mods(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            "/api/xcmax/admin/market/assignable-mods",
        )

    @pytest.mark.asyncio
    async def test_admin_list_user_mods(self, client: TestClient):
        assert_admin_list(
            client,
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            "/api/xcmax/admin/market/users/1/mods",
        )

    @pytest.mark.asyncio
    async def test_admin_bind_user_mod(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.application.session_account_meta.audit_admin_action"),
        ):
            response = client.post("/api/xcmax/admin/market/users/1/mods/test_mod")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_admin_unbind_user_mod(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"success": True}),
            ),
            patch("app.application.session_account_meta.audit_admin_action"),
        ):
            response = client.delete("/api/xcmax/admin/market/users/1/mods/test_mod")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_admin_set_user_admin(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value={"success": True}),
        ):
            response = client.put("/api/xcmax/admin/market/users/1/admin?is_admin=true")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_admin_set_user_enterprise(self, client: TestClient):
        with patch(
            "app.fastapi_routes.xcmax_admin._market_admin_proxy",
            new=AsyncMock(return_value={"success": True}),
        ):
            response = client.put("/api/xcmax/admin/market/users/1/enterprise?is_enterprise=false")
        assert response.status_code == 200


class TestImpersonateRoutesAdditional:
    @pytest.mark.asyncio
    async def test_impersonate_success(self, client: TestClient):
        with impersonation_session(
            session_update="app.application.session_account_meta.persist_session_account_meta"
        ):
            response = client.post(
                "/api/xcmax/admin/impersonate",
                json={"market_user_id": 42, "username": "alice"},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_impersonate_no_token(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch("app.application.session_account_meta.persist_session_account_meta"),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                new=AsyncMock(return_value=None),
            ),
            patch("app.application.session_account_meta.audit_admin_action"),
        ):
            response = client.post(
                "/api/xcmax/admin/impersonate",
                json={"market_user_id": 42, "username": "alice"},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_end_impersonate_success(self, client: TestClient):
        with impersonation_session(
            session_update="app.application.session_account_meta.clear_impersonation"
        ):
            response = client.post("/api/xcmax/admin/impersonate/end")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_end_impersonate_no_token(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
            patch("app.application.session_account_meta.clear_impersonation"),
            patch(
                "app.application.market_account.resolve_valid_market_access_token",
                new=AsyncMock(return_value=None),
            ),
            patch("app.application.session_account_meta.audit_admin_action"),
        ):
            response = client.post("/api/xcmax/admin/impersonate/end")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_end_impersonate_no_session(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            response = client.post("/api/xcmax/admin/impersonate/end")
        assert response.status_code == 401


class TestRequireMarketAdminSession:
    """Cover all branches of _require_market_admin_session."""

    def test_no_session_returns_401(self):
        """When no session id, should return 401."""
        req = MagicMock(spec=Request)
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            result = admin_routes._require_market_admin_session(req)
        assert isinstance(result, JSONResponse)
        assert result.status_code == 401

    def test_not_admin_returns_403(self):
        """When account_kind is not admin, should return 403."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "user", "market_is_admin": True},
            ),
        ):
            result = admin_routes._require_market_admin_session(req)
        assert isinstance(result, JSONResponse)
        assert result.status_code == 403

    def test_not_market_admin_returns_403(self):
        """When market_is_admin is False, should return 403."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": False},
            ),
        ):
            result = admin_routes._require_market_admin_session(req)
        assert isinstance(result, JSONResponse)
        assert result.status_code == 403

    def test_admin_session_returns_none(self):
        """When admin session is valid, should return None."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value={"account_kind": "admin", "market_is_admin": True},
            ),
        ):
            result = admin_routes._require_market_admin_session(req)
        assert result is None

    def test_meta_none_returns_403(self):
        """When meta is None, should return 403."""
        req = MagicMock(spec=Request)
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid123",
            ),
            patch(
                "app.application.session_account_meta.load_session_account_meta",
                return_value=None,
            ),
        ):
            result = admin_routes._require_market_admin_session(req)
        assert isinstance(result, JSONResponse)
        assert result.status_code == 403
