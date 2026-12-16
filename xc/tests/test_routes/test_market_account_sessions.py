"""Market session grants, bearer tokens, refresh and account handoff."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application import market_account as ma
from tests.fixtures.market_account import clear_market_account_caches as clear_market_account_caches
from tests.fixtures.market_account import market_client as market_client


class TestAuthHeader:
    def test_strips_authorization_prefix(self):
        result = ma._auth_header("Authorization: mysecret")
        assert result == "Bearer mysecret"

    def test_adds_bearer_prefix_when_missing(self):
        result = ma._auth_header("rawtoken")
        assert result == "Bearer rawtoken"

    def test_passthrough_when_bearer_present(self):
        result = ma._auth_header("Bearer abc")
        assert result == "Bearer abc"

    def test_empty_string(self):
        result = ma._auth_header("")
        assert result == ""

    def test_none_string(self):
        result = ma._auth_header(None)
        assert result == ""


class TestSaveSessionMarketToken:
    def test_skips_empty_session_id(self):
        ma.save_session_market_token("", "tok")
        assert "tok" not in ma._MARKET_SESSION_TOKENS.values()

    def test_skips_empty_token(self):
        ma.save_session_market_token("sid", "")
        assert "sid" not in ma._MARKET_SESSION_TOKENS

    def test_saves_refresh_token(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("no db")):
            ma.save_session_market_token("s1", "t1", "r1")
        assert ma._MARKET_SESSION_TOKENS["s1"] == "t1"
        assert ma._MARKET_SESSION_REFRESH_TOKENS["s1"] == "r1"

    def test_saves_without_refresh_token(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("no db")):
            ma.save_session_market_token("s2", "t2")
        assert "s2" not in ma._MARKET_SESSION_REFRESH_TOKENS

    def test_db_row_updates_refresh_token(self):
        mock_row = MagicMock()
        mock_row.market_access_token = None
        mock_row.market_refresh_token = None
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            ma.save_session_market_token("s3", "t3", "r3")
        mock_db.commit.assert_called_once()

    def test_db_row_none_skips_commit(self):
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            ma.save_session_market_token("s4", "t4", "r4")
        mock_db.commit.assert_not_called()


class TestClearSessionMarketToken:
    def test_clears_in_memory(self):
        ma._MARKET_SESSION_TOKENS["sid5"] = "tok5"
        with patch("app.db.session.get_host_db", side_effect=OSError("no db")):
            ma.clear_session_market_token("sid5")
        assert "sid5" not in ma._MARKET_SESSION_TOKENS

    def test_skips_empty_sid(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("no db")):
            ma.clear_session_market_token("")
        # No crash

    def test_clears_db_row_fields(self):
        mock_row = MagicMock()
        mock_row.market_access_token = "tok"
        mock_row.market_refresh_token = "rt"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            ma.clear_session_market_token("sid6")
        mock_db.commit.assert_called_once()

    def test_clear_row_no_tokens_skips(self):
        mock_row = MagicMock()
        mock_row.market_access_token = None
        mock_row.market_refresh_token = None
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            ma.clear_session_market_token("sid7")


class TestTokenExtraction:
    def test_token_from_data_nested(self):
        payload = {"data": {"access_token": "tok_inner"}}
        assert ma._token_from_auth_response(payload) == "tok_inner"

    def test_token_from_data_tokens_nested(self):
        payload = {"data": {"tokens": {"access_token": "tok_nested"}}}
        assert ma._token_from_auth_response(payload) == "tok_nested"

    def test_token_from_data_accessToken(self):
        payload = {"data": {"tokens": {"accessToken": "AT123"}}}
        assert ma._token_from_auth_response(payload) == "AT123"

    def test_token_from_top_level(self):
        payload = {"token": "toplevel_tok"}
        assert ma._token_from_auth_response(payload) == "toplevel_tok"

    def test_token_from_tokens_top(self):
        payload = {"tokens": {"access_token": "tokens_top"}}
        assert ma._token_from_auth_response(payload) == "tokens_top"

    def test_token_non_dict(self):
        assert ma._token_from_auth_response("not a dict") == ""

    def test_refresh_from_data_nested(self):
        payload = {"data": {"refresh_token": "rt_inner"}}
        assert ma._refresh_token_from_auth_response(payload) == "rt_inner"

    def test_refresh_from_data_refreshToken(self):
        payload = {"data": {"refreshToken": "rt_camel"}}
        assert ma._refresh_token_from_auth_response(payload) == "rt_camel"

    def test_refresh_from_top_level_refreshToken(self):
        payload = {"refreshToken": "rt_top"}
        assert ma._refresh_token_from_auth_response(payload) == "rt_top"

    def test_refresh_from_tokens_top(self):
        payload = {"tokens": {"refresh_token": "rt_tokens"}}
        assert ma._refresh_token_from_auth_response(payload) == "rt_tokens"

    def test_refresh_from_data_tokens(self):
        payload = {"data": {"tokens": {"refresh_token": "rt_deep"}}}
        assert ma._refresh_token_from_auth_response(payload) == "rt_deep"

    def test_refresh_non_dict_returns_empty(self):
        assert ma._refresh_token_from_auth_response(None) == ""


class TestResolveValidMarketAccessToken:
    @pytest.mark.asyncio
    async def test_empty_session_returns_empty(self):
        result = await ma.resolve_valid_market_access_token("")
        assert result == ""

    @pytest.mark.asyncio
    async def test_demo_token_skips_me(self):
        with (
            patch.object(ma, "session_market_token", return_value="demo_token_123"),
            patch(
                "app.application.surface_audit_demo_account.is_local_demo_market_token",
                return_value=True,
            ),
        ):
            result = await ma.resolve_valid_market_access_token("demo_sid")
        assert result == "demo_token_123"

    @pytest.mark.asyncio
    async def test_401_triggers_refresh(self):
        with (
            patch.object(ma, "session_market_token", return_value="expired"),
            patch(
                "app.application.surface_audit_demo_account.is_local_demo_market_token",
                return_value=False,
            ),
        ):
            with patch.object(
                ma,
                "_proxy_json",
                new=AsyncMock(
                    return_value={"__proxy_error__": True, "status_code": 401, "payload": {}}
                ),
            ):
                with patch.object(
                    ma, "refresh_session_market_token", new=AsyncMock(return_value="newtoken")
                ):
                    result = await ma.resolve_valid_market_access_token("sid_e")
        assert result == "newtoken"

    @pytest.mark.asyncio
    async def test_other_proxy_error_returns_local_token(self):
        with (
            patch.object(ma, "session_market_token", return_value="local_tok"),
            patch(
                "app.application.surface_audit_demo_account.is_local_demo_market_token",
                return_value=False,
            ),
        ):
            with patch.object(
                ma,
                "_proxy_json",
                new=AsyncMock(
                    return_value={"__proxy_error__": True, "status_code": 502, "payload": {}}
                ),
            ):
                result = await ma.resolve_valid_market_access_token("sid_f")
        assert result == "local_tok"

    @pytest.mark.asyncio
    async def test_json_response_returns_local_token(self):
        jr = JSONResponse({"error": "network"}, status_code=503)
        with (
            patch.object(ma, "session_market_token", return_value="local_tok2"),
            patch(
                "app.application.surface_audit_demo_account.is_local_demo_market_token",
                return_value=False,
            ),
        ):
            with patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)):
                result = await ma.resolve_valid_market_access_token("sid_g")
        assert result == "local_tok2"


class TestNormalizeBearerToken:
    def test_strips_bearer_prefix(self):
        assert ma._normalize_bearer_token("Bearer abc123") == "abc123"

    def test_passthrough_without_bearer(self):
        assert ma._normalize_bearer_token("rawtoken") == "rawtoken"

    def test_empty_string(self):
        assert ma._normalize_bearer_token("") == ""


class TestSessionMarketToken:
    def test_empty_sid_returns_empty(self):
        assert ma.session_market_token("") == ""

    def test_each_read_uses_sql_authority_and_updates_local_compat_cache(self):
        mock_row = MagicMock()
        mock_row.market_access_token = "cached_tok"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        ma._MARKET_SESSION_TOKENS["memhit"] = "stale_tok"
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_token("memhit")
        assert result == "cached_tok"
        assert ma._MARKET_SESSION_TOKENS["memhit"] == "cached_tok"

    def test_db_lookup_returns_token(self):
        mock_row = MagicMock()
        mock_row.market_access_token = "db_tok"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_token("newdb_sid")
        assert result == "db_tok"
        assert ma._MARKET_SESSION_TOKENS["newdb_sid"] == "db_tok"

    def test_db_row_none_returns_empty(self):
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_token("nosuchsid")
        assert result == ""

    def test_db_row_empty_token_returns_empty(self):
        mock_row = MagicMock()
        mock_row.market_access_token = ""
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_token("emptytok_sid")
        assert result == ""

    def test_db_error_returns_empty(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("db error")):
            result = ma.session_market_token("err_sid")
        assert result == ""


class TestCrossWorkerMarketCredentialAuthority:
    @pytest.fixture
    def sql_tokens(self, tmp_path):
        from app.db.models.user import Base, User
        from app.db.models.user import Session as UserSession
        from app.infrastructure.market_bridge.session_tokens import SessionTokens, SQLSessionTokens

        engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'market-worker.sqlite3'}")
        Base.metadata.create_all(engine, tables=[User.__table__, UserSession.__table__])
        factory = sessionmaker(bind=engine, expire_on_commit=False)

        @contextmanager
        def database():
            db = factory()
            try:
                yield db
            finally:
                db.close()

        with database() as db:
            db.add(User(id=2255, username="worker-2255", password="unused"))
            db.add(
                UserSession(
                    session_id="shared-sid",
                    user_id=2255,
                    expires_at=datetime.now(UTC),
                    market_access_token="old-access",
                    market_refresh_token="old-refresh",
                )
            )
            db.commit()

        def worker():
            return SessionTokens(
                {},
                {},
                SQLSessionTokens(database, lambda: UserSession),
                Mock(),
            )

        yield worker
        engine.dispose()

    @pytest.mark.parametrize("operation", ["clear", "update"])
    def test_other_worker_reads_committed_clear_or_update(self, sql_tokens, operation):
        worker_a, worker_b = sql_tokens(), sql_tokens()
        assert worker_a.read("shared-sid", "access") == "old-access"
        assert worker_a.read("shared-sid", "refresh") == "old-refresh"

        if operation == "clear":
            worker_b.clear("shared-sid")
            expected_access = expected_refresh = ""
        else:
            worker_b.save("shared-sid", "new-access", "new-refresh")
            expected_access, expected_refresh = "new-access", "new-refresh"

        assert worker_a.read("shared-sid", "access") == expected_access
        assert worker_a.read("shared-sid", "refresh") == expected_refresh

    def test_database_failure_does_not_revoke_to_stale_hot_cache(self, sql_tokens):
        worker = sql_tokens()
        assert worker.read("shared-sid", "access") == "old-access"
        with patch.object(worker.repository, "read", side_effect=OSError("database unavailable")):
            assert worker.read("shared-sid", "access") == ""

    @pytest.mark.asyncio
    async def test_probe_read_failure_never_clears_sql_credentials(self, sql_tokens, monkeypatch):
        worker = sql_tokens()
        monkeypatch.setattr(ma, "_session_tokens", lambda: worker)
        remote = AsyncMock(return_value={"__proxy_error__": True, "status_code": 401})
        monkeypatch.setattr(ma, "_proxy_json", remote)
        with (
            patch.object(worker.repository, "read", side_effect=OSError("database unavailable")),
            patch.object(worker, "clear", wraps=worker.clear) as clear,
        ):
            await ma.resolve_valid_market_access_token_fast("shared-sid")
        clear.assert_not_called()
        remote.assert_not_awaited()
        assert worker.read("shared-sid", "access") == "old-access"
        assert worker.read("shared-sid", "refresh") == "old-refresh"

    @pytest.mark.asyncio
    async def test_probe_clear_cannot_delete_token_saved_after_final_identity_check(
        self, sql_tokens, monkeypatch
    ):
        worker_a, worker_b = sql_tokens(), sql_tokens()
        monkeypatch.setattr(ma, "_session_tokens", lambda: worker_a)
        remote = AsyncMock(return_value={"__proxy_error__": True, "status_code": 401})
        monkeypatch.setattr(ma, "_proxy_json", remote)
        original_clear = ma.clear_session_market_token

        def save_new_credentials_then_clear(*args, **kwargs):
            worker_b.save("shared-sid", "new-access", "new-refresh")
            return original_clear(*args, **kwargs)

        monkeypatch.setattr(ma, "clear_session_market_token", save_new_credentials_then_clear)
        result = await ma.resolve_valid_market_access_token_fast("shared-sid")

        assert result == "new-access"
        fresh_worker = sql_tokens()
        assert fresh_worker.read("shared-sid", "access") == "new-access"
        assert fresh_worker.read("shared-sid", "refresh") == "new-refresh"

    @pytest.mark.parametrize("operation", ["none", "clear", "update", "unavailable"])
    @pytest.mark.asyncio
    async def test_probe_refresh_cannot_overwrite_concurrent_credentials(
        self, sql_tokens, monkeypatch, operation
    ):
        worker_a, worker_b = sql_tokens(), sql_tokens()
        monkeypatch.setattr(ma, "_session_tokens", lambda: worker_a)
        ma.invalidate_fast_token_validation("shared-sid")
        remote = AsyncMock(
            side_effect=[
                {"__proxy_error__": True, "status_code": 401},
                {"access_token": "late-access", "refresh_token": "late-refresh"},
            ]
        )
        monkeypatch.setattr(ma, "_proxy_json", remote)
        original_save = worker_a.repository.save_if_matches

        def interleave_before_sql(*args, **kwargs):
            if operation == "clear":
                worker_b.clear("shared-sid")
            elif operation == "update":
                worker_b.save("shared-sid", "new-access", "new-refresh")
            elif operation == "unavailable":
                raise OSError("database unavailable")
            return original_save(*args, **kwargs)

        with patch.object(worker_a.repository, "save_if_matches", side_effect=interleave_before_sql):
            result = await ma.resolve_valid_market_access_token_fast("shared-sid")

        expected = {
            "none": ("late-access", "late-refresh"),
            "clear": ("", ""),
            "update": ("new-access", "new-refresh"),
            "unavailable": ("old-access", "old-refresh"),
        }[operation]
        fresh_worker = sql_tokens()
        assert result == expected[0]
        assert fresh_worker.read("shared-sid", "access") == expected[0]
        assert fresh_worker.read("shared-sid", "refresh") == expected[1]
        assert remote.await_count == 2

    def test_compare_and_clear_requires_access_refresh_and_owner(self, sql_tokens):
        worker = sql_tokens()
        assert not worker.clear_if_matches("shared-sid", "old-access", "wrong-refresh", 7)
        assert worker.read("shared-sid", "access") == "old-access"
        assert not worker.clear_if_matches("shared-sid", "old-access", "old-refresh", 2256)
        assert worker.read("shared-sid", "refresh") == "old-refresh"
        assert worker.clear_if_matches("shared-sid", "old-access", "old-refresh", 2255)
        assert worker.read("shared-sid", "access") == ""
        assert worker.read("shared-sid", "refresh") == ""


class TestSessionMarketRefreshToken:
    def test_empty_sid_returns_empty(self):
        assert ma.session_market_refresh_token("") == ""

    def test_each_refresh_read_uses_sql_authority(self):
        mock_row = MagicMock()
        mock_row.market_refresh_token = "rf_cached"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        ma._MARKET_SESSION_REFRESH_TOKENS["rfmemhit"] = "stale_rf"
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_refresh_token("rfmemhit")
        assert result == "rf_cached"
        assert ma._MARKET_SESSION_REFRESH_TOKENS["rfmemhit"] == "rf_cached"

    def test_db_lookup_returns_refresh_token(self):
        mock_row = MagicMock()
        mock_row.market_refresh_token = "db_refresh"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_refresh_token("rf_db_sid")
        assert result == "db_refresh"

    def test_db_row_none_returns_empty(self):
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_refresh_token("rf_none_sid")
        assert result == ""

    def test_db_error_returns_empty(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("fail")):
            result = ma.session_market_refresh_token("rf_err_sid")
        assert result == ""

    def test_db_row_empty_token_returns_empty(self):
        mock_row = MagicMock()
        mock_row.market_refresh_token = None
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = mock_row
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.session_market_refresh_token("rf_null_sid")
        assert result == ""


class TestLatestSessionMarketRefreshToken:
    def test_returns_token_from_db(self):
        mock_row = MagicMock()
        mock_row.market_refresh_token = "latest_rf"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [
            mock_row
        ]
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.latest_session_market_refresh_token()
        assert result == "latest_rf"

    def test_skips_empty_tokens_returns_first_nonempty(self):
        mock_row1 = MagicMock()
        mock_row1.market_refresh_token = ""
        mock_row2 = MagicMock()
        mock_row2.market_refresh_token = "second_rf"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [
            mock_row1,
            mock_row2,
        ]
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.latest_session_market_refresh_token()
        assert result == "second_rf"

    def test_empty_rows_returns_empty(self):
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.latest_session_market_refresh_token()
        assert result == ""

    def test_db_error_returns_empty(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("db fail")):
            result = ma.latest_session_market_refresh_token()
        assert result == ""


class TestLatestSessionMarketToken:
    def test_returns_token_from_db(self):
        mock_row = MagicMock()
        mock_row.market_access_token = "latest_tok"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [
            mock_row
        ]
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.latest_session_market_token()
        assert result == "latest_tok"

    def test_empty_rows_returns_empty(self):
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.latest_session_market_token()
        assert result == ""

    def test_skips_empty_returns_nonempty(self):
        mock_row1 = MagicMock()
        mock_row1.market_access_token = None
        mock_row2 = MagicMock()
        mock_row2.market_access_token = "second_tok"
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [
            mock_row1,
            mock_row2,
        ]
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        with patch("app.db.session.get_host_db", return_value=mock_ctx):
            result = ma.latest_session_market_token()
        assert result == "second_tok"

    def test_db_error_returns_empty(self):
        with patch("app.db.session.get_host_db", side_effect=OSError("fail")):
            result = ma.latest_session_market_token()
        assert result == ""


class TestMarketSessionHandoff:
    @pytest.fixture(autouse=True)
    def isolate_entitlements(self, monkeypatch):
        monkeypatch.setattr(
            "app.enterprise.mod_entitlements.sync_entitlements_for_session", AsyncMock()
        )

    @pytest.mark.parametrize(
        "user_id,session_owner,sid", [(None, 1, "sid"), (1, 2, "sid"), (1, None, "sid"), (1, 1, "")]
    )
    def test_unverified_session_never_exposes_any_token(self, market_client, user_id, session_owner, sid):
        user = MagicMock(id=user_id) if user_id is not None else None
        with (
            patch("app.infrastructure.auth.dependencies.resolve_session_user", return_value=user),
            patch.object(ma, "session_id_from_request", return_value=sid),
            patch.object(ma, "_user_id_from_session", return_value=session_owner),
            patch.object(
                ma, "latest_session_market_token", return_value="another-user-token"
            ) as latest,
        ):
            resp = market_client.get("/api/market/session-handoff")
        assert resp.status_code == 401
        assert "token" not in resp.text
        assert resp.headers["cache-control"] == "no-store"
        latest.assert_not_called()

    @pytest.mark.parametrize(
        "token,refresh,status",
        [("current", "current-refresh", 200), ("current", "", 200), ("", "", 404)],
    )
    def test_valid_session_returns_only_its_own_credentials(self, market_client, token, refresh, status):
        with (
            patch(
                "app.infrastructure.auth.dependencies.resolve_session_user",
                return_value=MagicMock(id=1),
            ),
            patch.object(ma, "session_id_from_request", return_value="sid"),
            patch.object(ma, "_user_id_from_session", return_value=1),
            patch.object(ma, "session_market_token", return_value=token),
            patch.object(ma, "session_market_refresh_token", return_value=refresh),
            patch.object(
                ma, "latest_session_market_token", return_value="another-user-token"
            ) as latest,
            patch.object(
                ma, "latest_session_market_refresh_token", return_value="another-refresh"
            ) as latest_refresh,
        ):
            resp = market_client.get("/api/market/session-handoff")
        assert resp.status_code == status
        assert resp.headers["cache-control"] == "no-store"
        assert "another" not in resp.text
        if token:
            assert resp.json()["data"]["market_access_token"] == token
            assert resp.json()["data"].get("market_refresh_token", "") == refresh
        latest.assert_not_called()
        latest_refresh.assert_not_called()

    def test_authentication_error_does_not_fall_back(self, market_client):
        with (
            patch(
                "app.infrastructure.auth.dependencies.resolve_session_user",
                side_effect=ConnectionError("sensitive-context"),
            ),
            patch.object(
                ma, "latest_session_market_token", return_value="another-user-token"
            ) as latest,
        ):
            resp = market_client.get("/api/market/session-handoff")
        assert resp.status_code == 502
        assert "token" not in resp.text
        assert "sensitive" not in resp.text
        assert resp.headers["cache-control"] == "no-store"
        latest.assert_not_called()


class TestAuthorizationFromRequest:
    def test_session_token_wins(self, owned_market_session):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with (
            patch.object(ma, "session_id_from_request", return_value="csid"),
            patch.object(ma, "session_market_token", return_value="session_tok"),
        ):
            result = ma._authorization_from_request(req, {})
        assert result == "Bearer session_tok"

    def test_latest_token_second_priority(self):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with (
            patch.object(ma, "session_id_from_request", return_value="verified-owner-session"),
            patch.object(ma, "session_market_token", return_value=""),
            patch(
                "app.infrastructure.auth.dependencies.resolve_session_user",
                return_value=Mock(id=71),
            ),
            patch.object(ma, "latest_session_market_token", return_value="latest_tok") as latest,
        ):
            result = ma._authorization_from_request(req, {})
        assert result == "Bearer latest_tok"
        latest.assert_called_once_with(user_id=71)

    def test_body_token_third_priority(self):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "session_id_from_request", return_value="no_sid"):
            with patch.object(ma, "session_market_token", return_value=""):
                with patch.object(ma, "latest_session_market_token", return_value=""):
                    result = ma._authorization_from_request(req, {"token": "body_tok"})
        assert result == "Bearer body_tok"

    def test_header_token_last_resort(self):
        from fastapi import Request as FR

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"authorization", b"Bearer hdr_tok")],
        }
        req = FR(scope)
        with patch.object(ma, "session_id_from_request", return_value="no_sid"):
            with patch.object(ma, "session_market_token", return_value=""):
                with patch.object(ma, "latest_session_market_token", return_value=""):
                    result = ma._authorization_from_request(req, {})
        assert "hdr_tok" in result

    def test_returns_empty_when_no_token(self):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "session_id_from_request", return_value="no_sid"):
            with patch.object(ma, "session_market_token", return_value=""):
                with patch.object(ma, "latest_session_market_token", return_value=""):
                    result = ma._authorization_from_request(req, {})
        assert result == ""


class TestAuthorizationFromRequestResolved:
    @pytest.mark.asyncio
    async def test_resolved_returns_auth_header(self, owned_market_session):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "session_market_token", return_value="sess_tok"):
            with patch.object(
                ma, "resolve_valid_market_access_token", new=AsyncMock(return_value="new_tok")
            ):
                with patch.object(ma, "session_id_from_request", return_value="some_sid"):
                    result = await ma._authorization_from_request_resolved(req, {})
        assert result == "Bearer new_tok"

    @pytest.mark.asyncio
    async def test_no_session_token_falls_back(self):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "session_market_token", return_value=""):
            with patch.object(ma, "latest_session_market_token", return_value=""):
                with patch.object(ma, "session_id_from_request", return_value="sid"):
                    with patch.object(ma, "_authorization_from_request", return_value=""):
                        result = await ma._authorization_from_request_resolved(req, {})
        assert result == ""

    @pytest.mark.asyncio
    async def test_resolved_empty_falls_through(self):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "session_market_token", return_value="sess_tok"):
            with patch.object(ma, "latest_session_market_token", return_value=""):
                with patch.object(
                    ma, "resolve_valid_market_access_token", new=AsyncMock(return_value="")
                ):
                    with patch.object(ma, "session_id_from_request", return_value="s"):
                        with patch.object(
                            ma, "_authorization_from_request", return_value="fallback_auth"
                        ):
                            result = await ma._authorization_from_request_resolved(req, {})
        assert result == "fallback_auth"


class TestRefreshSessionMarketToken:
    @pytest.mark.asyncio
    async def test_no_refresh_token_returns_empty(self):
        with patch.object(ma, "session_market_refresh_token", return_value=""):
            with patch.object(ma, "latest_session_market_refresh_token", return_value=""):
                result = await ma.refresh_session_market_token("no_rf_sid")
        assert result == ""

    @pytest.mark.asyncio
    async def test_json_response_returns_empty(self):
        jr = JSONResponse({"error": "network"}, status_code=503)
        with (
            patch.object(ma, "session_market_refresh_token", return_value="old_rf"),
            patch.object(ma, "_proxy_json", new=AsyncMock(return_value=jr)),
        ):
            result = await ma.refresh_session_market_token("rf_sid")
        assert result == ""

    @pytest.mark.asyncio
    async def test_proxy_error_returns_empty(self):
        with (
            patch.object(ma, "session_market_refresh_token", return_value="old_rf2"),
            patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"__proxy_error__": True})),
        ):
            result = await ma.refresh_session_market_token("rf_sid2")
        assert result == ""

    @pytest.mark.asyncio
    async def test_success_saves_and_returns_token(self):
        with (
            patch.object(ma, "session_market_refresh_token", return_value="old_rf3"),
            patch.object(
                ma,
                "_proxy_json",
                new=AsyncMock(return_value={"token": "new_tok", "refresh_token": "new_rf"}),
            ),
            patch.object(ma, "save_session_market_token") as mock_save,
        ):
            result = await ma.refresh_session_market_token("rf_sid3")
        assert result == "new_tok"
        mock_save.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_access_token_returns_empty(self):
        with (
            patch.object(ma, "session_market_refresh_token", return_value="rf4"),
            patch.object(ma, "_proxy_json", new=AsyncMock(return_value={"no_token": True})),
        ):
            result = await ma.refresh_session_market_token("rf_sid4")
        assert result == ""


class TestMarketAuthFromRequest:
    def test_session_token_returned(self, owned_market_session):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        req = FR(scope)
        with (
            patch.object(ma, "session_id_from_request", return_value="auth_sid"),
            patch.object(ma, "session_market_token", return_value="session_tok"),
        ):
            result = ma._market_auth_from_request(req)
        assert result == "session_tok"

    def test_header_returned_when_no_session_token(self):
        from fastapi import Request as FR

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"authorization", b"Bearer hdr_tok")],
        }
        req = FR(scope)
        with patch.object(ma, "session_id_from_request", return_value="no_match_sid"):
            with patch.object(ma, "session_market_token", return_value=""):
                result = ma._market_auth_from_request(req)
        assert "hdr_tok" in result


class TestBindMarketAuthToSession:
    def test_token_saves_to_session(self, owned_market_session):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "session_id_from_request", return_value="bind_sid"):
            with patch.object(ma, "save_session_market_token") as mock_save:
                token, refresh = ma.bind_market_auth_to_session(
                    req, {"token": "bind_tok", "refresh_token": "bind_rf"}
                )
        assert token == "bind_tok"
        assert refresh == "bind_rf"
        mock_save.assert_called_once()

    def test_empty_token_skips_save(self):
        from fastapi import Request as FR

        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        req = FR(scope)
        with patch.object(ma, "save_session_market_token") as mock_save:
            token, refresh = ma.bind_market_auth_to_session(req, {})
        assert token == ""
        mock_save.assert_not_called()
