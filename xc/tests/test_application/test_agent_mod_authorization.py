from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from functools import partial
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.runtime_context import (
    RuntimeContextOwnershipError,
    merge_runtime_context,
)
from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
from app.db.db_base import Base
from app.db.models.tenant import Tenant
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.fastapi_routes.domains.agent import route_support
from app.infrastructure.auth.agent_mod_scope import (
    AgentModAuthorizationError,
    _bound_actor,
    agent_mod_execution_scope,
    bind_agent_actor_scope,
    bind_agent_mod_scope,
)
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal
from app.infrastructure.billing.saas_plans import PERMANENT_PLAN_ID
from app.request_active_mod_ctx import get_request_active_mod_id
from app.utils.time import utc_now_naive


@pytest.fixture
def mod_session(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'host.db'}")
    factory = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)
    monkeypatch.setattr("app.db.HostSessionLocal", factory)
    with factory.begin() as db:
        db.add(User(id=1, username="mod-owner", password="unused", is_active=True))
        db.flush()
        db.add(UserSession(
            session_id="secret-session", user_id=1, expires_at=utc_now_naive() + timedelta(hours=1),
            entitled_mod_ids_json='["test-private-mod"]',
        ))
    yield factory
    engine.dispose()


_MOD_LOGIN = {"session_id": "secret-session", "user_id": "1", "mod_id": "test-private-mod"}


def _mod_context(execution_tenant_id=None):
    binding = bind_agent_mod_scope(**_MOD_LOGIN)
    assert "secret-session" not in str(binding)
    actor = bind_agent_actor_scope(**_MOD_LOGIN, execution_tenant_id=execution_tenant_id)
    return {
        "_mod_authorization": binding,
        "_actor_authorization": actor,
        "user_id": "1",
        "actor_id": "1",
        "tenant_id": execution_tenant_id or "7",
        "mod_id": "test-private-mod",
    }


@pytest.fixture
def enterprise_context(mod_session):
    with mod_session.begin() as db:
        user = db.get(User, 1)
        user.tenant_id, user.tier, user.account_tier = 7, "enterprise", "normal"
        db.add(Tenant(id=7, code="account", plan_id=PERMANENT_PLAN_ID))
        db.add(Tenant(id=8, code="tutorial", plan_id=PERMANENT_PLAN_ID))
    # Tutorial execution changes the workspace, never the account's subscription.
    return _mod_context(execution_tenant_id="8")


def test_bound_actor_rechecks_account_plan_and_mod_in_one_select(mod_session, enterprise_context, request):
    with mod_session() as db:
        engine = db.get_bind()
    reads = 0

    @event.listens_for(engine, "before_cursor_execute")
    def count(_conn, _cursor, statement, _params, _context, _many):
        nonlocal reads
        if statement.lstrip().upper().startswith("SELECT"):
            reads += 1

    request.addfinalizer(lambda: event.remove(engine, "before_cursor_execute", count))

    def check(allowed):
        before = reads
        with nullcontext() if allowed else pytest.raises(AgentModAuthorizationError):
            assert _bound_actor(enterprise_context).tenant_id == 7
        assert reads - before == 1

    check(True)
    check(True)
    with mod_session.begin() as db:
        db.get(Tenant, 7).plan_id = "saas-trial-30"
    check(False)
    with pytest.raises(AgentModAuthorizationError):
        bind_agent_actor_scope(**_MOD_LOGIN)
    with mod_session.begin() as db:
        db.query(UserSession).one().verified_trial_expires_at = utc_now_naive() + timedelta(minutes=5)
    check(True)
    with mod_session.begin() as db:
        db.query(UserSession).one().verified_trial_expires_at = None
        db.get(User, 1).account_license_plan_id = PERMANENT_PLAN_ID
    check(True)
    _invalidate_session(mod_session, "revoked")
    check(False)


def test_bound_actor_does_not_shorten_callers_session(mod_session, enterprise_context):
    now = utc_now_naive()
    with mod_session.begin() as db:
        row = db.query(UserSession).one()
        original = row.expires_at
        row.verified_trial_expires_at = now + timedelta(minutes=20)
        row.user.account_license_plan_id = "saas-trial-30"
        row.user.account_license_expires_at = now + timedelta(minutes=10)
    with mod_session.begin() as db:
        assert _bound_actor(enterprise_context, session=db).id == 1
    with mod_session.begin() as db:
        assert db.query(UserSession).one().expires_at == original
        db.get(User, 1).account_license_expires_at = now
    with pytest.raises(AgentModAuthorizationError):
        _bound_actor(enterprise_context)


def test_background_mod_scope_revalidates_revocation_and_restores_thread(mod_session, monkeypatch):
    from app.db.models.permission import Permission, Role

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    with mod_session.begin() as db:
        user = db.get(User, 1)
        user.tenant_id = 7
        role = Role(name="user")
        role.permissions = [Permission(code="shipment.view", name="Query shipments")]
        db.add(role)
    context = _mod_context()
    seen = []

    def execute(tool, action, params):
        seen.append(get_request_active_mod_id())
        return {"success": True, "data": []}

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", execute
    )
    step = AgentStep(
        node_id="query", tool_id="shipment_records", action="query", params={"unit_name": "5003"}
    )

    def run():
        assert get_request_active_mod_id() == ""
        result = AgentToolExecutor().execute(step, runtime_context=context)
        assert get_request_active_mod_id() == ""
        return result

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(run).result(timeout=10)
        assert result["success"], result
        _invalidate_session(mod_session, "revoked")
        revoked = pool.submit(run).result(timeout=10)
        assert revoked["success"] is False
        assert revoked["error_code"] == "tool_identity_required"
    assert seen == ["test-private-mod"]


@pytest.mark.parametrize("user_id,mod_id", [("2", "test-private-mod"), ("1", "other-private-mod")])
def test_binding_rejects_wrong_owner_or_unentitled_mod(mod_session, user_id, mod_id):
    with pytest.raises(AgentModAuthorizationError):
        bind_agent_mod_scope(session_id="secret-session", user_id=user_id, mod_id=mod_id)


@pytest.mark.parametrize(
    "failure",
    ["revoked", "revoked_with_prior_effect", "handler_not_started", "handler_auth_error"],
)
def test_dispatch_effect_requires_host_admission_and_never_trusts_tool_refusal(
    mod_session, monkeypatch, failure
):
    from app.application.agent_orchestrator import task_dispatcher
    from app.application.agent_orchestrator.task_execution_models import dispatched_run_state
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )
    from app.application.agent_orchestrator.tool_executor import execute_with_tool_deadline

    monkeypatch.delenv("XCAGI_AGENT_TOOL_HARD_TIMEOUT_REQUIRED", raising=False)
    binding = bind_agent_mod_scope(**_MOD_LOGIN)
    run = AgentRun(user_id="1", message="inbound", status="queued")
    step = AgentStep(
        node_id="stock",
        tool_id="inventory",
        action="stock_in",
        idempotent=False,
        params={"model_number": "A100", "warehouse_name": "main", "quantity": 50},
    )
    queue = InMemoryTaskExecutionRepository()
    queue.enqueue(run)
    assert (claim := queue.claim("worker", lease_seconds=30)) is not None
    prior = ["other-write"] if failure == "revoked_with_prior_effect" else []
    for effect in prior:
        assert queue.mark_open_effect(
            run.run_id, effect, owner_id="worker", execution_count=claim.execution_count
        )
    if failure.startswith("revoked"):
        _invalidate_session(mod_session, "revoked")
        monkeypatch.setattr(
            "app.utils.resilience.rate_limiter.tool_execution_slot",
            lambda *a, **kw: pytest.fail("host refusal must not reserve a circuit probe"),
        )
    calls = []

    def handler(*args):
        calls.append(args)
        assert queue.lifecycle(run.run_id)["effects"] == [step.step_id]
        if failure == "handler_auth_error":
            raise AgentModAuthorizationError("handler failed after starting")
        # Tool-controlled status is not evidence that dispatch never happened.
        return {
            "success": False,
            "error_code": "mod_authorization_invalid",
            "execution_status": "not_started",
        }

    monkeypatch.setattr(
        "app.application.facades.tools_facade.execute_registered_workflow_tool", handler
    )
    token = task_dispatcher._open_effect.set((queue, run.run_id, "worker", claim.execution_count))
    try:
        result = execute_with_tool_deadline(
            SimpleNamespace(execute=AgentToolExecutor().execute),
            step,
            runtime_context={
                "run_id": run.run_id,
                "tenant_id": "1",
                "idempotency_key": f"agent:{run.run_id}:1:{step.step_id}",
                "_mod_authorization": binding,
            },
            timeout_seconds=10,
        )
    finally:
        task_dispatcher._open_effect.reset(token)
    assert get_request_active_mod_id() == ""
    assert result["success"] is False
    if failure.startswith("revoked"):
        assert calls == []
        assert result["execution_status"] == "not_started"
        assert result["error_code"] == "mod_authorization_invalid"
        assert queue.lifecycle(run.run_id)["effects"] == prior
    else:
        assert len(calls) == 1
        assert queue.lifecycle(run.run_id)["effects"] == [step.step_id]
    run.status = "blocked"
    step.status, step.output = "failed", result
    run.steps = [step]
    state, error_code = dispatched_run_state(run)
    stopped = queue.finish(
        run.run_id, "worker", state, error_code=error_code, execution_count=claim.execution_count
    )
    assert stopped.state == ("blocked" if failure == "revoked" else "unknown")
    assert queue.lifecycle(run.run_id)["effects"] == (
        prior if failure.startswith("revoked") else [step.step_id]
    )
    assert queue.claim("next-worker", lease_seconds=30) is None


def test_client_cannot_supply_or_replace_mod_authorization():
    forged = {"session_row_id": 5, "user_id": "other", "mod_id": "private"}
    assert "_mod_authorization" not in route_support.authenticated_runtime_context(
        {"_mod_authorization": forged}, AgentPrincipal(user_id="1")
    )
    run = AgentRun(user_id="1", message="protected")
    run.metadata["runtime_context"] = {"_mod_authorization": forged}
    with pytest.raises(RuntimeContextOwnershipError):
        merge_runtime_context(run, {"_mod_authorization": None})
    assert merge_runtime_context(run, {"source": "resume"})["_mod_authorization"] == forged


def _mod_request(token=None):
    login = (b"x-session-id", b"secret-session") if token is None else (
        b"authorization", f"Bearer {token}".encode()
    )
    return Request({"type": "http", "headers": [login, (b"x-xcagi-active-mod-id", b"test-private-mod")]})


def test_authenticated_request_binds_server_session_without_persisting_token(
    mod_session, monkeypatch
):
    # Authorization re-reads the persisted session owner, not the resolver stub.
    with mod_session.begin() as db:
        db.query(User).filter_by(id=1).one().tenant_id = 7
    monkeypatch.setattr(
        "app.infrastructure.auth.agent_principal.resolve_session_user",
        lambda request: SimpleNamespace(id=1, username="mod-owner", tenant_id=7),
    )
    request = _mod_request()
    principal = require_agent_principal(request)
    context = route_support.authenticated_runtime_context(
        {"_mod_authorization": {"forged": True}}, principal
    )
    assert context["tenant_id"] == "7"
    assert context["_mod_authorization"]["mod_id"] == "test-private-mod"
    assert context["_mod_authorization"]["user_id"] == "1"
    assert "secret-session" not in str(context)


def _invalidate_session(mod_session, invalidity):
    with mod_session.begin() as db:
        row = db.query(UserSession).filter_by(session_id="secret-session").one()
        if invalidity == "expired":
            row.expires_at = utc_now_naive() - timedelta(seconds=1)
        elif invalidity == "disabled":
            row.user.is_active = False
        elif invalidity == "personal-plan":
            row.user.account_tier = "personal"
        elif invalidity == "revoked":
            row.entitled_mod_ids_json = "[]"
        else:
            assert invalidity == "deleted"
            db.delete(row)


@pytest.mark.parametrize("invalidity", ["expired", "disabled", "deleted", "personal-plan"])
def test_background_mod_binding_rejects_invalidated_session(mod_session, invalidity):
    binding = bind_agent_mod_scope(**_MOD_LOGIN)
    _invalidate_session(mod_session, invalidity)
    with pytest.raises(AgentModAuthorizationError):
        with agent_mod_execution_scope(binding):
            pytest.fail("revoked scope entered")


@pytest.fixture
def mobile_login(monkeypatch):
    from app.security.mobile_jwt import issue_mobile_tokens

    monkeypatch.setenv("SECRET_KEY", "isolated-mobile-agent-test-secret-" * 2)
    monkeypatch.setattr(
        "app.infrastructure.auth.agent_principal.resolve_session_user", lambda request: None
    )
    return partial(issue_mobile_tokens, user_id=1, session_id="secret-session")


def _assert_denied(request, status):
    with pytest.raises(HTTPException) as error:
        require_agent_principal(request, x_user_id=None)
    assert error.value.status_code == status


@pytest.mark.parametrize("token_kind", ["access_token", "refresh_token"])
@pytest.mark.parametrize("personal_plan", [False, True])
def test_mobile_token_binds_only_verified_access_session(
    mod_session, mobile_login, token_kind, personal_plan
):
    if personal_plan:
        _invalidate_session(mod_session, "personal-plan")
    tokens = mobile_login(username="mod-owner")
    request = _mod_request(tokens[token_kind])
    if token_kind == "refresh_token":
        _assert_denied(request, 401)
    elif personal_plan:
        _assert_denied(request, 403)
    else:
        principal = require_agent_principal(request, x_user_id=None)
        assert principal.mod_authorization["user_id"] == "1"
        assert principal.mod_authorization["mod_id"] == "test-private-mod"
        assert tokens[token_kind] not in str(principal.mod_authorization)


@pytest.mark.parametrize(
    "invalidity,expected_status",
    [("wrong_owner", 401), ("signature", 401), ("expired_session", 401)],
)
def test_mobile_mod_scope_rejects_invalid_proof(
    mod_session, mobile_login, invalidity, expected_status
):
    token = mobile_login(user_id=2 if invalidity == "wrong_owner" else 1)["access_token"]
    if invalidity == "signature":
        parts = token.split(".")
        parts[2] = ("A" if parts[2][0] != "A" else "B") + parts[2][1:]
        token = ".".join(parts)
    if invalidity == "expired_session":
        _invalidate_session(mod_session, "expired")
    _assert_denied(_mod_request(token), expected_status)


def test_mobile_principal_uses_current_account_tenant_and_role(mod_session, mobile_login):
    token = mobile_login(account_kind="admin")["access_token"]
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
    with mod_session.begin() as db:
        user = db.get(User, 1)
        user.tenant_id = 7
        user.role = "user"
    principal = require_agent_principal(request, x_user_id=None)
    assert principal.tenant_id == "7"
    assert principal.is_admin is False
    _invalidate_session(mod_session, "disabled")
    _assert_denied(request, 401)


@pytest.mark.parametrize("invalidity", ["expired", "deleted"])
def test_mobile_host_task_also_requires_current_session(mod_session, mobile_login, invalidity):
    token = mobile_login()["access_token"]
    _invalidate_session(mod_session, invalidity)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
    _assert_denied(request, 401)


def test_web_token_and_refresh_bind_persisted_mod_session(mod_session, monkeypatch):
    from app.security.web_jwt import (
        issue_web_tokens,
        refresh_web_access_token,
        resolve_user_from_web_jwt,
    )

    monkeypatch.setenv("SECRET_KEY", "isolated-web-agent-test-secret-" * 2)
    monkeypatch.setenv("XCAGI_WEB_JWT_AUTH", "1")
    monkeypatch.setattr(
        "app.infrastructure.auth.agent_principal.resolve_session_user",
        lambda request: resolve_user_from_web_jwt(request.headers["authorization"][7:]),
    )
    tokens = issue_web_tokens(user_id=1, session_id="secret-session")
    refreshed = refresh_web_access_token(tokens["refresh_token"])
    assert refreshed is not None
    for token in (tokens["access_token"], refreshed["access_token"]):
        request = _mod_request(token)
        principal = require_agent_principal(request, x_user_id=None)
        assert principal.mod_authorization["mod_id"] == "test-private-mod"
        assert "secret-session" not in str(principal.mod_authorization)
    _invalidate_session(mod_session, "revoked")
    _assert_denied(request, 403)


@pytest.mark.parametrize("field,value", [("tenant_id", 7), ("role", "admin")])
def test_background_binding_rejects_account_scope_changes(mod_session, field, value):
    binding = bind_agent_mod_scope(**_MOD_LOGIN)
    with mod_session.begin() as db:
        setattr(db.get(User, 1), field, value)
    with pytest.raises(AgentModAuthorizationError):
        with agent_mod_execution_scope(binding):
            pytest.fail("changed account scope must not execute")


def test_owned_run_without_mod_binding_stays_visible_to_its_owner():
    """M9/M10 回归：legacy/compat 路径创建的 run 未写入 _mod_authorization，
    当请求头注入 active-mod（前端 window.fetch 补丁总会注入）时，
    用户仍必须能读到**自己创建的** run，而不是 403。"""
    run = AgentRun(user_id="1", message="统计客户与产品")
    run.metadata["runtime_context"] = {"tenant_id": "1", "source": "compat_chat_stream_agent_tool"}
    orchestrator = SimpleNamespace(get_run=lambda run_id: run)
    principal = AgentPrincipal(
        user_id="1", tenant_id="1", mod_authorization={"mod_id": "attendance-industry"}
    )

    got, error = route_support.owned_run(orchestrator, run.run_id, principal)

    assert error is None
    assert got is run


def test_owned_run_still_enforces_mod_user_and_tenant_boundaries():
    """负向：本次改动**不得**放宽 Mod / 用户 / 租户边界。"""
    bound = AgentRun(user_id="1", message="bound")
    bound.metadata["runtime_context"] = {
        "tenant_id": "1",
        "_mod_authorization": {"mod_id": "mod-a"},
    }
    orchestrator = SimpleNamespace(get_run=lambda run_id: bound)

    cross_mod = AgentPrincipal(user_id="1", tenant_id="1", mod_authorization={"mod_id": "mod-b"})
    cross_user = AgentPrincipal(user_id="2", tenant_id="1", mod_authorization={"mod_id": "mod-a"})
    cross_tenant = AgentPrincipal(user_id="1", tenant_id="2", mod_authorization={"mod_id": "mod-a"})

    for principal in (cross_mod, cross_user, cross_tenant):
        _, error = route_support.owned_run(orchestrator, bound.run_id, principal)
        assert error is not None
        assert error.status_code == 403


def test_legacy_task_without_runs_is_not_hidden_by_active_mod_header():
    """M10 回归：无执行记录的 legacy 任务已通过用户/租户归属校验后，
    不应仅因请求携带 active-mod 而对该用户隐藏。"""
    task = SimpleNamespace(user_id="1", tenant_id="1", task_id="t1")
    orchestrator = SimpleNamespace(list_task_runs=lambda **kwargs: [])
    owner = AgentPrincipal(
        user_id="1", tenant_id="1", mod_authorization={"mod_id": "attendance-industry"}
    )

    assert route_support.task_scope_matches(orchestrator, task, owner) is True
    other_user = AgentPrincipal(user_id="2", tenant_id="1")
    other_tenant = AgentPrincipal(user_id="1", tenant_id="9")
    assert route_support.task_scope_matches(orchestrator, task, other_user) is False
    assert route_support.task_scope_matches(orchestrator, task, other_tenant) is False


def test_desktop_actor_binding_key_survives_independent_processes(tmp_path):
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env.pop("SECRET_KEY", None)
    env.pop("XCAGI_AGENT_ACTOR_BINDING_KEY", None)
    env.update(XCAGI_DESKTOP_MODE="1", XCAGI_DATA_DIR=str(tmp_path))
    code = 'from app.infrastructure.auth.agent_mod_scope import _actor_proof; print(_actor_proof({"user_id": "41", "tenant_id": "7"}))'
    first = subprocess.run(
        [sys.executable, "-c", code], env=env, check=True, capture_output=True, text=True
    ).stdout.strip()
    second = subprocess.run(
        [sys.executable, "-c", code], env=env, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert first and first == second
    key_file = tmp_path / "data" / ".agent-actor-binding-key"
    assert key_file.is_file()
    if os.name != "nt":
        assert key_file.stat().st_mode & 0o077 == 0


def test_im_uses_the_original_live_mobile_identity_and_observes_its_revocation(
    mod_session, monkeypatch
):
    from app.fastapi_routes.im_routes import _uid_for_request
    from app.infrastructure.auth.dependencies import CurrentUser
    from app.security.mobile_jwt import issue_mobile_tokens

    monkeypatch.setenv("SECRET_KEY", "isolated-mobile-im-test-secret-" * 2)
    token = issue_mobile_tokens(user_id=1, session_id="secret-session", username="owner")[
        "access_token"
    ]
    request = Request(
        {"type": "http", "headers": [(b"authorization", ("Bearer " + token).encode())]}
    )
    desktop = CurrentUser(user_id=9)
    assert _uid_for_request(request, desktop) == 1
    _invalidate_session(mod_session, "deleted")
    with pytest.raises(HTTPException) as rejected:
        _uid_for_request(request, desktop)
    assert rejected.value.status_code == 401
