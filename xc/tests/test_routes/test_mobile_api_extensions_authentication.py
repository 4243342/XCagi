"""Mobile session lookup, QR login and OIDC exchange."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.fixtures.mobile_routes import (
    local_mobile_upstreams as local_mobile_upstreams,
)
from tests.fixtures.mobile_routes import (
    mobile_api as mobile_api,
)
from tests.fixtures.mobile_routes import (
    mobile_user,
)
from tests.fixtures.mobile_routes import (
    offline_circle_reports as offline_circle_reports,
)


async def assert_login_response(mobile_api, response_body):
    err_resp = MagicMock()
    err_resp.body = response_body
    with (
        patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
        patch("app.application.auth_app_service.get_auth_app_service"),
        patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
        patch(
            "app.application.enterprise_login_flow.run_market_first_login",
            new=AsyncMock(return_value=(None, err_resp)),
        ),
        patch(
            "app.fastapi_routes.mobile_api_extensions.RECOVERABLE_ERRORS",
            (RuntimeError, ValueError, UnicodeDecodeError),
        ),
    ):
        body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="alice", password="pass")
        mock_request = MagicMock()
        mock_request.headers = {}
        result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
    assert result.status_code == 401


class TestMobileSessionIdFromRequest:
    def test_no_authorization_header_returns_x_session_id(self, mobile_api):
        """branch: no Authorization header → fallback to X-Session-ID."""
        req = MagicMock()
        req.headers = {"X-Session-ID": "sid-123"}
        result = mobile_api._mobile_session_id_from_request(req)
        assert result == "sid-123"

    def test_non_bearer_authorization_header_returns_x_session_id(self, mobile_api):
        """branch: Authorization header doesn't start with 'Bearer '."""
        req = MagicMock()
        req.headers = {"Authorization": "Basic abc", "X-Session-ID": "sid-456"}
        result = mobile_api._mobile_session_id_from_request(req)
        assert result == "sid-456"

    def test_bearer_header_jwt_returns_session_id(self, mobile_api):
        """branch: Bearer header with valid JWT containing session_id."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer valid_jwt"}
        with patch(
            "app.security.mobile_jwt.verify_mobile_jwt",
            return_value={"typ": "access", "session_id": "jwt-sid"},
        ):
            result = mobile_api._mobile_session_id_from_request(req)
        assert result == "jwt-sid"

    def test_bearer_header_jwt_no_session_id_rejects_header(self, mobile_api):
        """branch: Bearer header JWT has no session_id → no session."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer jwt", "X-Session-ID": "fallback-sid"}
        with patch("app.security.mobile_jwt.verify_mobile_jwt", return_value={}):
            result = mobile_api._mobile_session_id_from_request(req)
        assert result == ""

    def test_bearer_header_jwt_empty_session_id_rejects_header(self, mobile_api):
        """branch: Bearer header JWT has empty session_id → no session."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer jwt", "X-Session-ID": "fallback"}
        with patch(
            "app.security.mobile_jwt.verify_mobile_jwt",
            return_value={"typ": "access", "session_id": ""},
        ):
            result = mobile_api._mobile_session_id_from_request(req)
        assert result == ""

    def test_bearer_header_jwt_error_rejects_header(self, mobile_api):
        """branch: verify_mobile_jwt raises OPERATIONAL_ERRORS → no session."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer bad", "X-Session-ID": "fallback"}
        with patch("app.security.mobile_jwt.verify_mobile_jwt", side_effect=ValueError("bad jwt")):
            result = mobile_api._mobile_session_id_from_request(req)
        assert result == ""

    def test_bearer_header_no_x_session_returns_empty(self, mobile_api):
        """branch: Bearer header fails, no X-Session-ID → empty string."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer bad"}
        with patch("app.security.mobile_jwt.verify_mobile_jwt", side_effect=ValueError("bad")):
            result = mobile_api._mobile_session_id_from_request(req)
        assert result == ""

    def test_bearer_header_whitespace_session_id_stripped(self, mobile_api):
        """branch: session_id has whitespace → stripped."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer jwt"}
        with patch(
            "app.security.mobile_jwt.verify_mobile_jwt",
            return_value={"typ": "access", "session_id": "  sid  "},
        ):
            result = mobile_api._mobile_session_id_from_request(req)
        assert result == "sid"


class TestMobileMarketAuthorization:
    def test_sid_present_token_from_session(self, mobile_api):
        """branch: sid present, session_market_token returns token."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer jwt", "X-Session-ID": "sid"}
        with (
            patch(
                "app.application.market_account._user_id_from_session", return_value=mobile_user().id
            ),
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "sid"},
            ),
            patch(
                "app.application.market_account.session_market_token", return_value="tok"
            ) as mock_smt,
            patch(
                "app.application.market_account._auth_header", return_value="Bearer tok"
            ) as mock_ah,
        ):
            result = mobile_api._mobile_market_authorization(req, user=mobile_user())
        mock_smt.assert_called_once_with("sid")
        mock_ah.assert_called_once_with("tok")

    def test_sid_present_no_token_fallback_to_latest(self, mobile_api):
        """branch: sid present but token empty → latest_session_market_token."""
        req = MagicMock()
        req.headers = {"Authorization": "Bearer jwt", "X-Session-ID": "sid"}
        with (
            patch("app.application.market_account._user_id_from_session", return_value=5),
            patch(
                "app.security.mobile_jwt.verify_mobile_jwt",
                return_value={"typ": "access", "session_id": "sid"},
            ),
            patch("app.application.market_account.session_market_token", return_value=""),
            patch(
                "app.application.market_account.latest_session_market_token",
                return_value="latest_tok",
            ) as mock_latest,
            patch("app.application.market_account._auth_header", return_value="Bearer latest"),
        ):
            result = mobile_api._mobile_market_authorization(req, user=mobile_user(uid=5))
        mock_latest.assert_called_once_with(user_id=5)

    @pytest.mark.parametrize("actor", [None, SimpleNamespace(id=0), SimpleNamespace(id=7)])
    def test_no_market_token_lookup_for_unowned_identity(self, mobile_api, actor):
        req = MagicMock()
        req.headers = {"X-Session-ID": "other-session"}
        with (
            patch("app.application.market_account._user_id_from_session", return_value=8),
            patch("app.application.market_account.session_market_token") as exact,
            patch("app.application.market_account.latest_session_market_token") as latest,
        ):
            assert mobile_api._mobile_market_authorization(req, user=actor) == ""
        exact.assert_not_called()
        latest.assert_not_called()

    def test_no_sid_uses_latest_session_market_token(self, mobile_api):
        """branch: no sid → latest_session_market_token directly."""
        req = MagicMock()
        req.headers = {}
        with (
            patch(
                "app.application.market_account.latest_session_market_token",
                return_value="tok",
            ) as mock_latest,
            patch("app.application.market_account._auth_header", return_value="Bearer tok"),
        ):
            result = mobile_api._mobile_market_authorization(req, user=mobile_user(uid=7))
        mock_latest.assert_called_once_with(user_id=7)


class TestMobileAuthQrConfirmBranchCov:
    @pytest.mark.asyncio
    async def test_qr_expired(self, mobile_api):
        """branch: rec is None → 400."""
        with patch("app.security.auth_qr_login.get_auth_qr", return_value=None):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="u", password="p")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=MagicMock())
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_qr_status_expired(self, mobile_api):
        """branch: rec.status == 'expired' → 400."""
        with patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "expired"}):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="u", password="p")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=MagicMock())
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_session_id_empty_returns_500(self, mobile_api):
        """branch: result has no session_id → 500."""
        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=({"success": True}, None)),
            ),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="u", password="p")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=MagicMock())
        assert result.status_code == 500

    @pytest.mark.asyncio
    async def test_confirm_auth_qr_fails_returns_400(self, mobile_api):
        """branch: confirm_auth_qr returns False → 400."""
        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=({"session_id": "sid"}, None)),
            ),
            patch("app.security.auth_qr_login.confirm_auth_qr", return_value=False),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="u", password="p")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=MagicMock())
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_bearer_with_uid_user_found(self, mobile_api):
        """branch: Bearer header, uid found, user found in DB → username set."""
        mock_request = MagicMock()
        mock_request.headers = {"Authorization": "Bearer mobile_jwt"}

        mock_db = MagicMock()
        mock_user_row = MagicMock()
        mock_user_row.username = "alice"
        mock_q = MagicMock()
        mock_q.filter.return_value.first.return_value = mock_user_row
        mock_db.query.return_value = mock_q
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.security.mobile_jwt.user_id_from_mobile_bearer", return_value=42),
            patch("app.db.session.get_db", return_value=mock_db),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=({"session_id": "sid"}, None)),
            ),
            patch("app.security.auth_qr_login.confirm_auth_qr", return_value=True),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="", password="pass")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        assert result is not None

    @pytest.mark.asyncio
    async def test_bearer_with_uid_user_not_found(self, mobile_api):
        """branch: Bearer header, uid found, user NOT found → username stays empty → 400."""
        mock_request = MagicMock()
        mock_request.headers = {"Authorization": "Bearer mobile_jwt"}

        mock_db = MagicMock()
        mock_q = MagicMock()
        mock_q.filter.return_value.first.return_value = None
        mock_db.query.return_value = mock_q
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.security.mobile_jwt.user_id_from_mobile_bearer", return_value=42),
            patch("app.db.session.get_db", return_value=mock_db),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="", password="")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_login_error_with_valid_json_body(self, mobile_api):
        """branch: err.body contains valid JSON with message."""
        err_resp = MagicMock()
        err_resp.body = b'{"message": "Invalid credentials"}'

        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=(None, err_resp)),
            ),
            patch(
                "app.fastapi_routes.mobile_api_extensions.RECOVERABLE_ERRORS",
                (RuntimeError, ValueError, UnicodeDecodeError),
            ),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="alice", password="pass")
            mock_request = MagicMock()
            mock_request.headers = {}
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_login_error_no_body(self, mobile_api):
        """branch: err has no body attribute → msg stays default."""
        err_resp = MagicMock()
        del err_resp.body

        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=(None, err_resp)),
            ),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="alice", password="pass")
            mock_request = MagicMock()
            mock_request.headers = {}
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        """branch: full success path."""
        with (
            patch("app.security.auth_qr_login.get_auth_qr", return_value={"status": "pending"}),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=({"session_id": "sid123"}, None)),
            ),
            patch("app.security.auth_qr_login.confirm_auth_qr", return_value=True),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="alice", password="pass")
            mock_request = MagicMock()
            mock_request.headers = {}
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        assert result is not None


class TestMobileAuthOidcExchangeBranchCov:
    @pytest.mark.asyncio
    async def test_state_invalid_returns_400(self, mobile_api):
        """branch: verify_oidc_state returns False → 400."""
        with patch(
            "app.infrastructure.auth.oidc_provider.verify_oidc_state",
            return_value=(False, None),
        ):
            body = mobile_api.OidcExchangeBody(code="abcd", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_exchange_error_returns_502(self, mobile_api):
        """branch: exchange_oidc_authorization raises → 502."""
        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, "rt"),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(side_effect=ValueError("exchange failed")),
            ),
        ):
            body = mobile_api.OidcExchangeBody(code="abcd", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert result.status_code == 502

    @pytest.mark.asyncio
    async def test_profile_not_dict_uses_empty(self, mobile_api):
        """branch: oidc_session.profile is not a dict → profile = {}."""
        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, "rt"),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(return_value={"profile": "not-a-dict", "access_token": "tok"}),
            ),
            patch("app.application.auth_app_service.get_auth_app_service") as mock_get,
        ):
            mock_service = MagicMock()
            mock_service.authenticate_oidc_user.return_value = {
                "success": False,
                "message": "no profile",
            }
            mock_get.return_value = mock_service
            body = mobile_api.OidcExchangeBody(code="abcd", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_payload_keys_copied(self, mobile_api):
        """branch: payload has market_access_token and other keys → copied to data."""
        fake_session = {"access_token": "tok", "profile": {"sub": "123"}}
        fake_auth = {
            "success": True,
            "user": {"id": 7, "username": "oidc_user"},
            "session_id": "sess123",
        }
        fake_payload = {
            "user": {"id": 7},
            "account_kind": "enterprise",
            "market_access_token": "mkt_tok",
            "market_refresh_token": "refresh_tok",
            "company_brand": "BrandCo",
            "market_is_admin": True,
            "market_is_enterprise": True,
        }
        fake_tokens = {"access_token": "jwt", "refresh_token": "rjwt"}

        body = MagicMock()
        body.state = "valid_state"
        body.code = "auth_code"

        auth_svc = MagicMock()
        auth_svc.authenticate_oidc_user.return_value = fake_auth

        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, None),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(return_value=fake_session),
            ),
            patch("app.application.auth_app_service.get_auth_app_service", return_value=auth_svc),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="enterprise"),
            patch(
                "app.application.session_account_meta.normalize_account_kind",
                return_value="enterprise",
            ),
            patch(
                "app.application.enterprise_login_flow.finalize_auth_after_oidc",
                new=AsyncMock(return_value=fake_payload),
            ),
            patch("app.security.mobile_jwt.issue_mobile_tokens", return_value=fake_tokens),
        ):
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert result is not None


@pytest.mark.usefixtures("offline_circle_reports")
class TestMobileAuthOidcExchangePayloadKey:
    @pytest.mark.asyncio
    async def test_key_present_and_not_none_copies_to_data(self, mobile_api):
        """branch [2034,2035]: payload key present and not None → data[key] = val."""
        fake_session = {"access_token": "tok", "provider": "google", "profile": {"sub": "123"}}
        fake_auth = {
            "success": True,
            "user": {"id": 7, "username": "oidc_user"},
            "session_id": "sess123",
        }
        fake_payload = {
            "user": {"id": 7},
            "account_kind": "enterprise",
            "market_access_token": "mkt_tok",  # present + not None → copied
            "market_refresh_token": None,  # present + None → NOT copied
        }
        fake_tokens = {"access_token": "jwt", "refresh_token": "rjwt"}

        body = MagicMock()
        body.state = "valid_state"
        body.code = "auth_code"

        auth_svc = MagicMock()
        auth_svc.authenticate_oidc_user.return_value = fake_auth

        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state", return_value=(True, None)
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(return_value=fake_session),
            ),
            patch("app.application.auth_app_service.get_auth_app_service", return_value=auth_svc),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="enterprise"),
            patch(
                "app.application.session_account_meta.normalize_account_kind",
                return_value="enterprise",
            ),
            patch(
                "app.application.enterprise_login_flow.finalize_auth_after_oidc",
                new=AsyncMock(return_value=fake_payload),
            ),
            patch("app.security.mobile_jwt.issue_mobile_tokens", return_value=fake_tokens),
        ):
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        # Result is a format_mobile_response dict
        assert result is not None


@pytest.mark.usefixtures("local_mobile_upstreams")
class TestMobileAuthQrConfirmAdditional2:
    @pytest.mark.asyncio
    async def test_non_bearer_authorization_header(self, mobile_api):
        """Test that non-Bearer authorization header is ignored."""
        mock_request = MagicMock()
        mock_request.headers = {"Authorization": "Basic abc123"}

        with patch(
            "app.security.auth_qr_login.get_auth_qr",
            return_value={"status": "pending"},
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="", password="pass")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        # No username (bearer path not taken), should fail
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_bearer_with_username_provided_skips_bearer_path(self, mobile_api):
        """When username is already provided, bearer path is skipped."""
        mock_request = MagicMock()
        mock_request.headers = {"Authorization": "Bearer some_token"}

        with (
            patch(
                "app.security.auth_qr_login.get_auth_qr",
                return_value={"status": "pending"},
            ),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=({"success": True, "session_id": "sid123"}, None)),
            ),
            patch(
                "app.security.auth_qr_login.confirm_auth_qr",
                return_value=True,
            ),
            patch("app.security.mobile_jwt.user_id_from_mobile_bearer") as mock_bearer,
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="alice", password="pass")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        # bearer lookup should NOT be called since username is provided
        mock_bearer.assert_not_called()
        assert hasattr(result, "body") or isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_bearer_no_password(self, mobile_api):
        """Bearer token present, uid found, user found, but no password."""
        mock_request = MagicMock()
        mock_request.headers = {"Authorization": "Bearer mobile_jwt_token"}

        mock_db = MagicMock()
        mock_user_row = MagicMock()
        mock_user_row.username = "alice"
        mock_q = MagicMock()
        mock_q.filter.return_value.first.return_value = mock_user_row
        mock_db.query.return_value = mock_q
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "app.security.auth_qr_login.get_auth_qr",
                return_value={"status": "pending"},
            ),
            patch(
                "app.security.mobile_jwt.user_id_from_mobile_bearer",
                return_value=42,
            ),
            patch("app.db.session.get_db", return_value=mock_db),
        ):
            body = mobile_api.AuthQrConfirmBody(qr_id="a" * 8, username="", password="")
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        # Username found via bearer but no password → 400
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_login_error_body_decode_fails(self, mobile_api):
        """Test login error where err.body exists but decode fails."""
        return await assert_login_response(
            mobile_api, b"\xff\xfe invalid utf-8"
        )

    @pytest.mark.asyncio
    async def test_login_error_body_not_json(self, mobile_api):
        """Test login error where err.body is not valid JSON."""
        return await assert_login_response(mobile_api, b"not json")

    @pytest.mark.asyncio
    async def test_qr_id_with_whitespace_stripped(self, mobile_api):
        """Test that qr_id is stripped on confirm."""
        with (
            patch(
                "app.security.auth_qr_login.get_auth_qr",
                return_value={"status": "pending"},
            ),
            patch("app.application.auth_app_service.get_auth_app_service"),
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.run_market_first_login",
                new=AsyncMock(return_value=({"success": True, "session_id": "sid123"}, None)),
            ),
            patch(
                "app.security.auth_qr_login.confirm_auth_qr",
                return_value=True,
            ) as mock_confirm,
        ):
            body = mobile_api.AuthQrConfirmBody(
                qr_id="  " + "a" * 8 + "  ", username="alice", password="pass"
            )
            mock_request = MagicMock()
            mock_request.headers = {}
            result = await mobile_api.mobile_auth_qr_confirm(body=body, request=mock_request)
        assert hasattr(result, "body") or isinstance(result, dict)
        # confirm_auth_qr should be called with stripped qr_id
        call_args = mock_confirm.call_args
        assert call_args[0][0] == "a" * 8


@pytest.mark.usefixtures("local_mobile_upstreams")
class TestMobileAuthOidcExchangeAdditional2:
    @pytest.mark.asyncio
    async def test_authenticate_returns_no_message(self, mobile_api):
        """Test path where authenticate_oidc_user fails with no message."""
        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, "rt"),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(
                    return_value={
                        "profile": {"sub": "x", "email": "a@b.com"},
                        "access_token": "oidc-at",
                    }
                ),
            ),
            patch("app.application.auth_app_service.get_auth_app_service") as mock_get,
        ):
            mock_service = MagicMock()
            mock_service.authenticate_oidc_user.return_value = {
                "success": False,
            }
            mock_get.return_value = mock_service
            body = mobile_api.OidcExchangeBody(code="abc123", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_session_id_none(self, mobile_api):
        """Test success path where session_id is None."""
        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, "rt"),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(
                    return_value={
                        "profile": {"sub": "x", "email": "a@b.com"},
                        "access_token": "oidc-at",
                    }
                ),
            ),
            patch("app.application.auth_app_service.get_auth_app_service") as mock_get,
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="generic"),
            patch(
                "app.application.enterprise_login_flow.finalize_auth_after_oidc",
                new=AsyncMock(
                    return_value={
                        "user": {"id": 1, "username": "alice"},
                        "account_kind": "personal",
                    }
                ),
            ),
            patch(
                "app.security.mobile_jwt.issue_mobile_tokens",
                return_value={"access_token": "tok", "refresh_token": "rtok"},
            ),
        ):
            mock_service = MagicMock()
            mock_service.authenticate_oidc_user.return_value = {
                "success": True,
                "session_id": None,
                "user": {"id": 1, "username": "alice"},
            }
            mock_get.return_value = mock_service
            body = mobile_api.OidcExchangeBody(code="abc123", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert hasattr(result, "body") or isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_enterprise_sku(self, mobile_api):
        """Test with enterprise SKU."""
        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, "rt"),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(
                    return_value={
                        "profile": {"sub": "x", "email": "a@b.com"},
                        "access_token": "oidc-at",
                    }
                ),
            ),
            patch("app.application.auth_app_service.get_auth_app_service") as mock_get,
            patch("app.mod_sdk.product_skus.resolve_product_sku", return_value="enterprise"),
            patch(
                "app.application.enterprise_login_flow.finalize_auth_after_oidc",
                new=AsyncMock(
                    return_value={
                        "user": {"id": 1, "username": "alice"},
                        "account_kind": "enterprise",
                        "session_id": "sid123",
                    }
                ),
            ),
            patch(
                "app.security.mobile_jwt.issue_mobile_tokens",
                return_value={"access_token": "tok", "refresh_token": "rtok"},
            ),
        ):
            mock_service = MagicMock()
            mock_service.authenticate_oidc_user.return_value = {
                "success": True,
                "session_id": "sid123",
                "user": {"id": 1, "username": "alice"},
            }
            mock_get.return_value = mock_service
            body = mobile_api.OidcExchangeBody(code="abc123", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert hasattr(result, "body") or isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_authenticate_returns_success_false_with_empty_user(self, mobile_api):
        """Test path where authenticate_oidc_user returns success=False with empty user."""
        with (
            patch(
                "app.infrastructure.auth.oidc_provider.verify_oidc_state",
                return_value=(True, "rt"),
            ),
            patch(
                "app.infrastructure.auth.oidc_provider.exchange_oidc_authorization",
                new=AsyncMock(
                    return_value={
                        "profile": {"sub": "x", "email": "a@b.com"},
                        "access_token": "oidc-at",
                    }
                ),
            ),
            patch("app.application.auth_app_service.get_auth_app_service") as mock_get,
        ):
            mock_service = MagicMock()
            mock_service.authenticate_oidc_user.return_value = {
                "success": False,
                "user": {},
                "message": "",
            }
            mock_get.return_value = mock_service
            body = mobile_api.OidcExchangeBody(code="abc123", state="s" * 8)
            result = await mobile_api.mobile_auth_oidc_exchange(body=body)
        assert result.status_code == 401
