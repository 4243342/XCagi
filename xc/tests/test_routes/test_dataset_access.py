from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.fastapi_routes import dataset_access as knowledge_access
from app.infrastructure.auth import dataset_access
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


class _PermissionService:
    @staticmethod
    def get_user_permissions(_user: object) -> set[str]:
        return set()


class _ReadOnlyPermissionService:
    @staticmethod
    def get_user_permissions(_user: object) -> set[str]:
        return {"dataset.read"}


def _request(headers: dict[str, str] | None = None, host: str = "testclient") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/knowledge/v1/datasets",
            "headers": [
                (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
            ],
            "client": (host, 12345),
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )


def test_regular_user_does_not_gain_unassigned_knowledge_permissions(monkeypatch) -> None:
    user = SimpleNamespace(id=7, tenant_id=23, role="user")
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: _PermissionService(),
    )

    context = dataset_access.dataset_access_context_from_request(_request())

    assert context is not None
    assert context.actor_id == "7"
    assert context.tenant_id == "23"
    assert context.permissions == frozenset()
    assert context.is_admin is False


def test_viewer_keeps_only_assigned_read_permission(monkeypatch) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="viewer")
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: _ReadOnlyPermissionService(),
    )

    context = dataset_access.dataset_access_context_from_request(_request())

    assert context is not None
    assert context.permissions == frozenset({"dataset.read"})


def test_tenant_admin_named_role_does_not_gain_global_dataset_admin(monkeypatch) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="admin", tier="admin")
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: _PermissionService(),
    )

    context = dataset_access.dataset_access_context_from_request(_request())

    assert context is not None
    assert context.is_admin is False
    assert context.permissions == frozenset()


def test_disabled_session_does_not_keep_dataset_permissions(monkeypatch) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="user", is_active=False)
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: _ReadOnlyPermissionService(),
    )

    context = dataset_access.dataset_access_context_from_request(_request())

    assert context is not None
    assert context.actor_id == ""
    assert context.permissions == frozenset()


def test_production_rejects_untrusted_dataset_permission_headers(monkeypatch) -> None:
    monkeypatch.setenv("FHD_ENV", "production")
    monkeypatch.delenv("XCAGI_TRUST_DATASET_ACCESS_HEADERS", raising=False)
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: None)

    context = dataset_access.dataset_access_context_from_request(
        _request(
            {
                "X-Dataset-Actor-ID": "attacker",
                "X-Dataset-Tenant-ID": "victim",
                "X-Dataset-Admin": "true",
            },
            host="203.0.113.10",
        )
    )

    assert context is not None
    assert context.permissions == frozenset()
    assert context.is_admin is False


def test_desktop_rejects_forged_admin_headers_even_with_opt_in(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_TRUST_DATASET_ACCESS_HEADERS", "1")
    monkeypatch.setattr(knowledge_access, "is_desktop_mode", lambda: True)
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: None)

    context = dataset_access.dataset_access_context_from_request(
        _request(
            {
                "X-Dataset-Actor-ID": "attacker",
                "X-Dataset-Tenant-ID": "victim",
                "X-Dataset-Admin": "true",
            },
            host="127.0.0.1",
        ),
        allow_local_default_read=True,
    )

    assert context is not None
    assert context.actor_id == ""
    assert context.tenant_id == ""
    assert context.permissions == frozenset()
    assert context.is_admin is False


@pytest.mark.parametrize("environment", ["production", "test"])
@pytest.mark.parametrize("opt_in", ["0", "1"])
def test_dataset_claims_and_local_read_flag_require_a_real_identity(
    monkeypatch, environment, opt_in
):
    monkeypatch.setenv("FHD_ENV", environment)
    monkeypatch.setenv("XCAGI_TRUST_DATASET_ACCESS_HEADERS", opt_in)
    monkeypatch.setattr(dataset_access, "resolve_session_user", lambda _request: None)
    monkeypatch.setattr(knowledge_access, "is_desktop_mode", lambda: False)
    request = _request(
        {
            "X-Dataset-Actor-ID": "example",
            "X-Dataset-Tenant-ID": "example-tenant",
            "X-Dataset-Permissions": "dataset.read,dataset.write,dataset.admin",
            "X-Dataset-Admin": "true",
            "X-User-ID": "example",
            "X-Tenant-ID": "example-tenant",
            "X-Permissions": "dataset.admin",
        }
    )
    access = dataset_access.dataset_access_context_from_request(
        request, allow_local_default_read=True
    )
    assert (access.actor_id, access.tenant_id, access.permissions, access.is_admin) == (
        "",
        "",
        frozenset(),
        False,
    )
    injected = dataset_access.inject_trusted_dataset_access(
        {"_dataset_access_context": {"is_admin": True}, "dataset_permissions": ["dataset.admin"]},
        request,
    )
    assert injected["_dataset_access_context"] == access.to_dict()
    assert "dataset_permissions" not in injected


@pytest.mark.parametrize("role,tier", [("user", "personal"), ("admin", "admin")])
def test_personal_and_platform_sessions_keep_their_formal_dataset_grants(trusted_actor, role, tier):
    from app.application.facades.session_facade import get_auth_service
    from app.infrastructure.auth.dependencies import resolve_session_user

    actor = trusted_actor(user_id=41, tenant_id=None, role=role, tier=tier)
    user = resolve_session_user(actor.request)
    access = dataset_access.dataset_access_context_from_request(actor.request)
    assert access.actor_id == str(user.id)
    assigned = set(get_auth_service().get_user_permissions(user))
    if tier == "admin":
        assert access.is_admin and access.tenant_id == "platform"
        assert {"dataset.read", "dataset.write", "dataset.admin"} <= access.permissions
        assert assigned <= access.permissions
    else:
        assert not access.is_admin
        assert access.permissions == assigned


@pytest.mark.parametrize("kind", ["stream", "multi"])
def test_unrelated_post_cannot_borrow_known_read_handler_name_or_suffix(
    trusted_actor,
    monkeypatch,
    kind,
):
    from fastapi import APIRouter, Depends, FastAPI
    from fastapi.testclient import TestClient

    from app.fastapi_routes import knowledge_v1

    monkeypatch.setattr(knowledge_access, "is_desktop_mode", lambda: True)
    monkeypatch.setattr(knowledge_access, "resolve_product_sku", lambda: "enterprise")
    viewer = trusted_actor(role="viewer", permissions=["dataset.read"])
    writer = trusted_actor(role="write-only-knowledge", permissions=["dataset.write"])
    denied = trusted_actor(role="no-knowledge-access", permissions=[])
    original = (
        knowledge_v1.stream_dataset_answer
        if kind == "stream"
        else knowledge_v1.multi_query_datasets
    )

    def different_handler():
        return {"entered": True}

    different_handler.__name__ = original.__name__
    route = "/datasets/example/query/stream" if kind == "stream" else "/datasets/multi-query"
    router = APIRouter(
        prefix="/unrelated",
        dependencies=[
            Depends(knowledge_access.require_desktop_knowledge_access),
        ],
    )
    router.add_api_route(route, different_handler, methods=["POST"])
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        path = "/unrelated" + route
        assert client.post(path, headers=viewer.headers).status_code == 403
        assert client.post(path, headers=denied.headers).status_code == 403
        assert client.post(path).status_code == 401
        response = client.post(path, headers=writer.headers)
        assert response.status_code == 200 and response.json() == {"entered": True}
