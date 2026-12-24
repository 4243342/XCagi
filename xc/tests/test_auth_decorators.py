"""测试 auth_decorators 模块的登录、角色、权限装饰器。"""

from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeUser:
    def __init__(self, role="user", is_active=True):
        self.role = role
        self.is_active = is_active
        self.id = 1
        self.username = "testuser"


def _make_view_func(return_value="ok"):
    """创建一个简单的视图函数用于装饰器测试。"""

    def view_func(*args, **kwargs):
        return return_value

    return view_func


# ---------------------------------------------------------------------------
# get_current_user / get_current_session_id
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _extract_session_id
# ---------------------------------------------------------------------------


class TestExtractSessionId:
    @patch("app.http.request_context.get_current_http_request", return_value=None)
    def test_no_request_returns_none(self, _mock_req):
        from app.auth_decorators import _extract_session_id

        assert _extract_session_id() is None

    @patch("app.http.request_context.get_current_http_request")
    def test_bearer_token(self, mock_get_req):
        from app.auth_decorators import _extract_session_id

        req = MagicMock()
        req.headers = {"Authorization": "Bearer mytoken123"}
        req.cookies = {}
        mock_get_req.return_value = req
        assert _extract_session_id() == "mytoken123"

    @patch("app.http.request_context.get_current_http_request")
    def test_cookie_session(self, mock_get_req):
        from app.auth_decorators import _extract_session_id

        req = MagicMock()
        req.headers = {}
        req.cookies = {"session_id": "cookie_sid"}
        mock_get_req.return_value = req
        assert _extract_session_id() == "cookie_sid"

    @patch("app.http.request_context.get_current_http_request")
    def test_no_auth_header_no_cookie(self, mock_get_req):
        from app.auth_decorators import _extract_session_id

        req = MagicMock()
        req.headers = {}
        req.cookies = {}
        mock_get_req.return_value = req
        assert _extract_session_id() is None

    @patch("app.http.request_context.get_current_http_request")
    def test_non_bearer_auth_header(self, mock_get_req):
        from app.auth_decorators import _extract_session_id

        req = MagicMock()
        req.headers = {"Authorization": "Basic abc"}
        req.cookies = {}
        mock_get_req.return_value = req
        # Should fall through to cookie, which is empty
        assert _extract_session_id() is None


# ---------------------------------------------------------------------------
# login_required
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# role_required
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# permission_required
# ---------------------------------------------------------------------------


