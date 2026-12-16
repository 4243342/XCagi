from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_intelligence_level_stays_with_authenticated_company(
    workspace_prefs_app, trusted_actor, monkeypatch
):
    from app.application.agent_runtime import configuration
    from app.application.ai_chat.compat.helpers import (
        _runtime_context_with_authenticated_actor,
    )
    from app.application.tenant_workspace_prefs import enterprise_model_for_actor
    from app.db.models.tenant import Tenant

    alice = trusted_actor(tenant_id=41)
    member = trusted_actor(tenant_id=41, tier="personal")
    bob = trusted_actor(tenant_id=42)
    with alice.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=41,
                    code="test-enterprise-a",
                    owner_user_id=alice.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=42,
                    code="test-enterprise-b",
                    owner_user_id=bob.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
    endpoint = "/api/workspace/intelligence"
    with TestClient(workspace_prefs_app) as client:
        a = client.get(endpoint, headers=alice.headers).json()
        b = client.get(endpoint, headers=bob.headers).json()
        update = {
            "level": 2,
            "expected_owner_id": a["owner_id"],
            "expected_revision": a["revision"],
        }
        assert client.put(endpoint, headers=member.headers, json=update).status_code == 403
        assert client.put(endpoint, headers=bob.headers, json=update).status_code == 409
        assert client.put(endpoint, headers=alice.headers, json=update).json()["level"] == 2
        assert client.put(endpoint, headers=alice.headers, json=update).status_code == 409
        assert client.get(endpoint, headers=bob.headers).json() == b
        assert client.get(endpoint, headers=member.headers).json()["level"] == 2
        assert client.get(endpoint, headers=member.headers).json()["editable"] is False
        update_b = {
            "level": 5,
            "expected_owner_id": b["owner_id"],
            "expected_revision": b["revision"],
        }
        assert client.put(endpoint, headers=bob.headers, json=update_b).json()["level"] == 5
        assert client.get(endpoint, headers=alice.headers).json()["level"] == 2

        monkeypatch.delenv("XCAGI_AGENT_RUNTIME_CONFIG", raising=False)
        model_url = "/api/workspace/model"
        choice = {key: update[key] for key in ("expected_owner_id", "expected_revision")}
        choice.update(expected_revision=1, provider="litellm", model="team-model")
        preflight = MagicMock(
            side_effect=configuration.RuntimeSetupError("unsupported", "模型不可用")
        )
        monkeypatch.setattr(configuration, "validate_account_model_choice", preflight)
        assert client.put(model_url, headers=member.headers, json=choice).status_code == 403
        assert client.put(model_url, headers=bob.headers, json=choice).status_code == 409
        assert client.put(model_url, headers=alice.headers, json=choice).status_code == 422
        assert client.get(model_url, headers=alice.headers).json()["model"] is None
        preflight.side_effect = None
        preflight.return_value = "platform"
        saved = client.put(model_url, headers=alice.headers, json=choice).json()
        preflight.assert_called_with(str(alice.user_id), ("litellm", "team-model"))
        assert client.get(model_url, headers=member.headers).json() == {**saved, "editable": False}
        assert enterprise_model_for_actor(str(member.user_id)) == (
            "litellm",
            "team-model",
            "platform",
        )
        assert enterprise_model_for_actor(str(bob.user_id)) is None
        assert (
            client.get(endpoint, headers=member.headers).json()["life_identity"]
            == a["life_identity"]
        )
        choice.update(expected_revision=saved["revision"], provider=None, model=None)
        assert client.put(model_url, headers=alice.headers, json=choice).status_code == 200
        assert enterprise_model_for_actor(str(member.user_id)) is None
        assert client.get(endpoint, headers=alice.headers).json()["life_identity"] == a[
            "life_identity"
        ]

    forged = {"tenant_id": 42, "execution_autonomy_level": 6}
    assert (
        _runtime_context_with_authenticated_actor(alice.request, forged)["execution_autonomy_level"]
        == 2
    )
    assert (
        _runtime_context_with_authenticated_actor(bob.request, {})["execution_autonomy_level"] == 5
    )


@pytest.mark.parametrize(
    "missing", ["life_id", "owner_user_id", "created_at", "identity_version", "tenant_id", "row"]
)
def test_existing_company_identity_cannot_be_reconstructed_from_partial_state(
    workspace_prefs_app, trusted_actor, missing
):
    import json

    from sqlalchemy import select

    from app.db.models import UserPreference
    from app.db.models.tenant import Tenant
    from app.domain.identity import LIFE_IDENTITY_KEY, LIFE_IDENTITY_OWNER_PREFIX

    owner = trusted_actor(tenant_id=83)
    member = trusted_actor(tenant_id=83, tier="personal")
    with owner.factory.begin() as db:
        db.add(Tenant(id=83, code="identity-restore", owner_user_id=owner.user_id))
    endpoint = "/api/workspace/prefs"
    lookup = select(UserPreference).where(
        UserPreference.user_id == f"{LIFE_IDENTITY_OWNER_PREFIX}{owner.user_id}",
        UserPreference.preference_key == LIFE_IDENTITY_KEY,
    )
    with TestClient(workspace_prefs_app) as client:
        original = client.get(endpoint, headers=owner.headers).json()["life_identity"]
        assert client.get(endpoint, headers=member.headers).json()["life_identity"] == original
        with owner.factory.begin() as db:
            row = db.scalars(lookup).one()
            if missing == "row":
                db.delete(row)
                damaged = None
            else:
                damaged = json.dumps(
                    {key: value for key, value in original.items() if key != missing}
                )
                row.preference_value = damaged
        for actor in (member, owner):
            response = client.get(endpoint, headers=actor.headers)
            assert response.status_code == 200
            assert response.json()["life_identity_status"] == "unverified"
            assert response.json()["life_identity"] is None
        with owner.factory() as db:
            stored = db.scalar(lookup)
            assert (stored.preference_value if stored else None) == damaged


def test_company_life_identity_and_level_facts_are_not_member_or_model_claims(
    workspace_prefs_app, trusted_actor
):
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession

    owner = trusted_actor(tenant_id=83)
    member = trusted_actor(tenant_id=83, tier="personal")
    other = trusted_actor(tenant_id=84)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=83,
                    code="life-a",
                    owner_user_id=owner.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=84,
                    code="life-b",
                    owner_user_id=other.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
        db.get(UserSession, owner.session_row_id).market_membership_tier = "free"
        db.get(UserSession, member.session_row_id).market_membership_tier = "l6"
    with TestClient(workspace_prefs_app) as desktop, TestClient(workspace_prefs_app) as mobile:
        first = desktop.get("/api/workspace/intelligence", headers=owner.headers).json()
        shared = mobile.get("/api/workspace/intelligence", headers=member.headers).json()
        assert first["life_identity"] == shared["life_identity"]
        assert first["life_identity"]["owner_user_id"] == owner.user_id
        assert first["life_identity"]["tenant_id"] == 83
        assert first["subscription_level"] is shared["subscription_level"] is None
        assert first["entitled_autonomy_level"] == 6
        assert first["verified_autonomy_level"] is None
        assert first["execution_autonomy_level"] is None
        changed = desktop.put(
            "/api/workspace/intelligence",
            headers=owner.headers,
            json={
                "level": 6,
                "expected_owner_id": first["owner_id"],
                "expected_revision": first["revision"],
            },
        )
        assert changed.status_code == 200
        saved = changed.json()
        assert saved["life_identity"] == first["life_identity"]
        assert saved["entitled_autonomy_level"] == saved["execution_autonomy_level"] == 6
        assert saved["verified_autonomy_level"] is None
        assert saved["autonomy_activation"] == "eligible"
        assert saved["autonomy_block_reason"] is None
        assert saved["authorized_autonomy_level"] == saved["effective_autonomy_level"] == 6
        denied = desktop.put(
            "/api/workspace/intelligence",
            headers=owner.headers,
            json={
                "level": 6,
                "expected_owner_id": first["owner_id"],
                "expected_revision": saved["revision"],
                "verified_autonomy_level": 6,
            },
        )
        assert denied.status_code == 422
        assert (
            mobile.get("/api/workspace/intelligence", headers=member.headers).json()[
                "life_identity"
            ]
            == first["life_identity"]
        )
        other_life = desktop.get("/api/workspace/intelligence", headers=other.headers).json()
        assert other_life["life_identity"]["life_id"] != first["life_identity"]["life_id"]


def test_member_reads_only_life_owners_current_membership_contract(
    workspace_prefs_app, trusted_actor, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from app.application import market_account
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.utils.time import utc_now_naive

    owner = trusted_actor(tenant_id=85)
    member = trusted_actor(tenant_id=85, tier="personal")
    with owner.factory.begin() as db:
        db.add(
            Tenant(
                id=85,
                code="membership-life",
                owner_user_id=owner.user_id,
                plan_id="saas-permanent-standard",
            )
        )
        for actor, market_id, token in ((owner, 901, "owner-token"), (member, 902, "member-token")):
            db.get(User, actor.user_id).market_user_id = market_id
            session = db.get(UserSession, actor.session_row_id)
            session.market_user_id, session.market_access_token = market_id, token
    now = datetime.now(UTC)
    proxy = AsyncMock(
        return_value={
            "membership": {
                "subscription_level": 3,
                "contract_version": "xcagi.membership.v1",
                "authorization_status": "active",
                "owner_user_id": 901,
                "source_order_id": "original-order",
                "valid_from": (now - timedelta(days=1)).isoformat(),
                "valid_until": (now + timedelta(days=29)).isoformat(),
            }
        }
    )
    monkeypatch.setattr(market_account, "_proxy_json", proxy)
    with TestClient(workspace_prefs_app) as client:
        url = "/api/workspace/intelligence"
        snapshot = client.get(url, headers=member.headers).json()
        assert snapshot["subscription_level"] == 3
        assert snapshot["entitled_autonomy_level"] == 6
        assert snapshot["verified_autonomy_level"] is None
        assert proxy.call_args.kwargs["authorization"] == "owner-token"
        with owner.factory.begin() as db:
            # Keep the caller live; an expired owner token must not be replaced
            # by the member's otherwise valid higher membership.
            db.get(UserSession, owner.session_row_id).expires_at = utc_now_naive() - timedelta(
                seconds=1
            )
        proxy.reset_mock()
        unavailable = client.get(url, headers=member.headers).json()
        assert unavailable["subscription_level"] is None
        assert unavailable["entitled_autonomy_level"] == 6
        assert unavailable["life_identity"] == snapshot["life_identity"]
        proxy.assert_not_called()


@pytest.mark.parametrize("tier", ["personal", "enterprise"])
def test_personal_level_selection_requires_owners_live_contract(
    workspace_prefs_app, trusted_actor, monkeypatch, tier
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from app.application import market_account
    from app.application.tenant_workspace_prefs import get_workspace_prefs
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User

    actor = trusted_actor(tenant_id=602, tier=tier)
    with actor.factory.begin() as db:
        user = db.get(User, actor.user_id)
        user.market_user_id = 601
        user.account_tier = "personal"
        db.add(Tenant(id=602, code="personal", owner_user_id=user.id, plan_id="saas-personal-free"))
        session = db.get(UserSession, actor.session_row_id)
        session.market_user_id = user.market_user_id
        session.market_access_token = "personal-token"
        session.market_membership_tier = "l6"
    proxy = AsyncMock(return_value={"membership": {}})
    monkeypatch.setattr(market_account, "_proxy_json", proxy)
    url = "/api/workspace/intelligence"
    owner = f"session:{actor.user_id}"
    with TestClient(workspace_prefs_app) as client:

        def read():
            response = client.get(url, headers=actor.headers)
            assert response.status_code == 200, response.text
            return response.json()

        def save(level, revision):
            return client.put(
                url,
                headers=actor.headers,
                json={
                    "level": level,
                    "expected_revision": revision,
                    "expected_owner_id": owner,
                },
            )

        free = read()
        assert free["owner_id"] == owner
        assert free["entitled_autonomy_level"] == free["level"] == 1
        assert save(2, free["revision"]).status_code == 403
        now = datetime.now(UTC)
        contract = {
            "subscription_level": 4,
            "authorization_status": "active",
            "contract_version": "xcagi.membership.v1",
            "owner_user_id": 601,
            "source_order_id": "original-order",
            "valid_from": (now - timedelta(days=1)).isoformat(),
            "valid_until": (now + timedelta(days=1)).isoformat(),
        }
        proxy.return_value = {"membership": contract}
        assert read()["entitled_autonomy_level"] == 4
        assert save(5, 0).status_code == 403
        saved = save(3, 0)
        assert saved.status_code == 200, saved.text
        assert saved.json()["level"] == 3
        assert saved.json()["verified_autonomy_level"] is None
        assert saved.json()["autonomy_activation"] == "blocked"
        assert save(4, 0).status_code == 409
        assert client.get("/api/workspace/model", headers=actor.headers).status_code == 403
        contract["owner_user_id"] = 999
        assert read()["entitled_autonomy_level"] == 1
        contract["owner_user_id"] = 601
        contract["valid_until"] = now.isoformat()
        expired = read()
        assert expired["entitled_autonomy_level"] == 1
        assert expired["autonomy_block_reason"] == "membership_level_insufficient"
        assert save(3, 1).status_code == 403
        assert save(1, 1).status_code == 200
        assert get_workspace_prefs("tenant:602") == {}


def test_personal_preference_write_rechecks_personal_scope(
    workspace_prefs_app, trusted_actor, monkeypatch
):
    from app.application.tenant_workspace_prefs import get_workspace_prefs
    from app.db.models.tenant import Tenant
    from app.db.models.user import User
    from app.fastapi_routes import workspace_prefs_routes as routes

    actor = trusted_actor(tenant_id=603, tier="personal")
    with actor.factory.begin() as db:
        db.add(Tenant(id=603, code="upgrade-race", owner_user_id=actor.user_id))
    owner = f"session:{actor.user_id}"
    original = routes.patch_workspace_prefs

    def upgrade_before_write(*args, **kwargs):
        with actor.factory.begin() as db:
            db.get(User, actor.user_id).tier = "enterprise"
        return original(*args, **kwargs)

    monkeypatch.setattr(routes, "patch_workspace_prefs", upgrade_before_write)
    with TestClient(workspace_prefs_app) as client:
        denied = client.put("/api/workspace/intelligence", headers=actor.headers, json={
            "level": 1, "expected_owner_id": owner, "expected_revision": 0,
        })
    assert denied.status_code == 409
    assert get_workspace_prefs(owner) == {}


@pytest.mark.parametrize("endpoint", ["intelligence", "model"])
@pytest.mark.parametrize("change", ["owner_transfer", "actor_moves", "actor_disabled"])
def test_enterprise_preference_write_rechecks_scope_inside_transaction(
    workspace_prefs_app, trusted_actor, monkeypatch, endpoint, change
):
    from app.application.tenant_workspace_prefs import get_workspace_prefs, patch_workspace_prefs
    from app.db.models.tenant import Tenant
    from app.db.models.user import User
    from app.fastapi_routes import workspace_prefs_routes as routes

    owner = trusted_actor(tenant_id=86)
    successor = trusted_actor(tenant_id=86)
    other = trusted_actor(tenant_id=87)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=86,
                    code="write-a",
                    owner_user_id=owner.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=87,
                    code="write-b",
                    owner_user_id=other.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
    stored = patch_workspace_prefs("tenant:86", {"enterprise_intelligence_level": 2})
    original_patch = routes.patch_workspace_prefs

    def change_after_route_check(*args, **kwargs):
        with owner.factory.begin() as db:
            if change == "actor_disabled":
                db.get(User, owner.user_id).is_active = False
            else:
                db.get(Tenant, 86).owner_user_id = successor.user_id
                if change == "actor_moves":
                    db.get(User, owner.user_id).tenant_id = 87
        return original_patch(*args, **kwargs)

    monkeypatch.setattr(routes, "patch_workspace_prefs", change_after_route_check)
    monkeypatch.delenv("XCAGI_AGENT_RUNTIME_CONFIG", raising=False)
    body = {"expected_owner_id": "tenant:86", "expected_revision": stored["_revision"]}
    body.update({"level": 6} if endpoint == "intelligence" else {"provider": None, "model": None})
    with TestClient(workspace_prefs_app) as client:
        denied = client.put(f"/api/workspace/{endpoint}", headers=owner.headers, json=body)
    assert denied.status_code == 409
    # The route's precheck succeeded, but the actual SQL transaction must not
    # write a value or increment its revision after ownership was revoked.
    assert get_workspace_prefs("tenant:86", strict=True) == stored
    assert get_workspace_prefs("tenant:87", strict=True) == {}


@pytest.mark.parametrize(
    "change", ["owner_transfer", "member_moves", "market_rebind", "owner_token_revoked"]
)
def test_membership_await_cannot_return_mixed_account_facts(
    workspace_prefs_app, trusted_actor, monkeypatch, change
):
    from app.application import market_account
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User

    owner = trusted_actor(tenant_id=88)
    member = trusted_actor(tenant_id=88, tier="personal")
    successor = trusted_actor(tenant_id=88)
    other = trusted_actor(tenant_id=89)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(
                    id=88,
                    code="await-a",
                    owner_user_id=owner.user_id,
                    plan_id="saas-permanent-standard",
                ),
                Tenant(
                    id=89,
                    code="await-b",
                    owner_user_id=other.user_id,
                    plan_id="saas-permanent-standard",
                ),
            ]
        )
        db.get(User, owner.user_id).market_user_id = 901
        session = db.get(UserSession, owner.session_row_id)
        session.market_user_id, session.market_access_token = 901, "owner-token"
    called = []

    async def upstream(token, market_owner_id):
        called.append((token, market_owner_id))
        with owner.factory.begin() as db:
            if change == "owner_transfer":
                db.get(Tenant, 88).owner_user_id = successor.user_id
            elif change == "member_moves":
                db.get(User, member.user_id).tenant_id = 89
            elif change == "market_rebind":
                db.get(User, owner.user_id).market_user_id = 902
                db.get(UserSession, owner.session_row_id).market_user_id = 902
            else:
                db.delete(db.get(UserSession, owner.session_row_id))
        return 3

    monkeypatch.setattr(market_account, "fetch_market_subscription_level", upstream)
    with TestClient(workspace_prefs_app) as client:
        response = client.get("/api/workspace/intelligence", headers=member.headers)
    assert called == [("owner-token", 901)]
    assert response.status_code == 409
    assert "subscription_level" not in response.json()


@pytest.mark.parametrize(
    "invalid",
    [
        {"authorization_status": "legacy", "tier": "l6"},
        {"contract_version": "unapproved"},
        {"owner_user_id": 99},
        {"source_order_id": None},
        {"subscription_level": True},
        {"valid_from": "2999-01-01T00:00:00+00:00"},
        {"valid_until": "2000-01-01T00:00:00+00:00"},
        {"valid_until": None},
        {"valid_until": "2999-01-01T00:00:00"},
    ],
)
async def test_membership_evidence_cannot_be_replaced_by_tier_or_unbound_dates(invalid):
    import logging
    from unittest.mock import AsyncMock

    from app.application.market_bridge.membership import Membership

    contract = {
        "subscription_level": 6,
        "contract_version": "xcagi.membership.v1",
        "authorization_status": "active",
        "owner_user_id": 901,
        "source_order_id": "original-order",
        "valid_from": "2000-01-01T00:00:00+00:00",
        "valid_until": "2999-01-01T00:00:00+00:00",
    }
    contract.update(invalid)
    membership = Membership(
        AsyncMock(return_value={"membership": contract}), logging.getLogger(__name__)
    )
    assert await membership.subscription_level("owner-token", 901) is None


def test_unbound_cron_blocks_before_executor_but_manual_contract_survives(
    trusted_actor, monkeypatch
):
    from datetime import UTC, datetime

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.employee_runtime.scheduler import EmployeeCronJob
    from app.application.employee_runtime.scheduler_execution import _execute_job_task
    from app.application.tenant_workspace_prefs import (
        ENTERPRISE_LEVEL_KEY,
        enforce_autonomy_for_actor,
        patch_workspace_prefs,
    )
    from app.db.models.tenant import Tenant

    owner = trusted_actor(tenant_id=93, permissions=["employee.execute"])
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    repository = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=owner.factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
        lambda: queue,
    )
    with owner.factory.begin() as db:
        db.add(
            Tenant(
                id=93,
                code="autonomy-a",
                owner_user_id=owner.user_id,
                plan_id="saas-permanent-standard",
            )
        )
    patch_workspace_prefs("tenant:93", {ENTERPRISE_LEVEL_KEY: 6})
    execute = MagicMock(return_value={"success": True, "execution": {"outcome": "read_only"}})
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    now = datetime.now(UTC)
    job = EmployeeCronJob(
        job_id="original-job",
        employee_id="original-employee",
        task="read",
        schedule="daily",
        hour=now.hour,
        minute=now.minute,
        timezone="UTC",
        enabled=True,
        next_run_at=now,
    )
    forged = {
        "trigger": "manual",
        "cron_job_id": "forged",
        "verified_autonomy_level": 6,
        "user_id": owner.user_id,
    }
    args = {
        "task": None,
        "input_data": forged,
        "user_id": 0,
        "workspace_root": None,
        "session_id": owner.session_id,
    }
    ok, denied, _ = _execute_job_task(job, source="cron", **args)
    assert not ok and denied["error_code"] == "scheduled_actor_unavailable"
    assert "life_actor_unavailable" in denied["error"]
    assert denied["execution"] == {"outcome": "not_executed", "committed": False}
    assert denied["retryable"] is False
    execute.assert_not_called()
    # A legacy selection and caller-supplied fields cannot issue an owner grant.
    with pytest.raises(ValueError, match="enterprise_authorization_required"):
        enforce_autonomy_for_actor(owner.user_id)
    args["user_id"] = owner.user_id
    ok, admitted, _ = _execute_job_task(job, source="manual", runtime_context=owner.context, **args)
    assert not ok and admitted["run_id"], admitted
    stored = repository.get(admitted["run_id"])
    assert stored.user_id == str(owner.user_id)
    assert stored.status != "completed" and not stored.tool_calls
    assert stored.metadata["cron_occurrence"]["job_id"] == job.job_id
    assert not {"trigger", "cron_job_id", "user_id"} & stored.steps[0].params["input"].keys()
    execute.assert_not_called()


def test_legacy_unbound_company_keeps_preferences_without_inventing_life(
    workspace_prefs_app, trusted_actor
):
    from app.application.tenant_workspace_prefs import patch_workspace_prefs
    from app.db.models.tenant import Tenant

    legacy = trusted_actor(tenant_id=95)
    with legacy.factory.begin() as db:
        db.add(Tenant(id=95, code="unbound-legacy", owner_user_id=None))
    patch_workspace_prefs("tenant:95", {"product_flow_completed": True})
    with TestClient(workspace_prefs_app) as client:
        response = client.get("/api/workspace/prefs", headers=legacy.headers)
        assert response.status_code == 200
        assert response.json()["data"]["product_flow_completed"] is True
        assert response.json()["life_identity"] is None
        assert response.json()["life_identity_status"] == "unverified"


@pytest.mark.parametrize(
    "plan_id,session_status", [("saas-trial-30", 401), ("saas-personal-free", 200)]
)
def test_unentitled_software_preserves_identity_without_new_autonomy(
    workspace_prefs_app, trusted_actor, plan_id, session_status
):
    from datetime import timedelta

    from app.application.tenant_workspace_prefs import (
        ENTERPRISE_LEVEL_KEY,
        enforce_autonomy_for_actor,
        enterprise_autonomy_facts,
        get_workspace_prefs,
        patch_workspace_prefs,
        workspace_life_identity,
    )
    from app.db.models.tenant import Tenant
    from app.utils.time import utc_now_naive

    owner = trusted_actor(tenant_id=94)
    with owner.factory.begin() as db:
        db.add(
            Tenant(
                id=94,
                code="expired-life",
                owner_user_id=owner.user_id,
                plan_id=plan_id,
                trial_expires_at=utc_now_naive() - timedelta(days=1),
            )
        )
    patch_workspace_prefs("tenant:94", {ENTERPRISE_LEVEL_KEY: 6})
    original = workspace_life_identity(owner.user_id)
    prefs = get_workspace_prefs("tenant:94", strict=True)
    facts = enterprise_autonomy_facts(owner.user_id, prefs)
    assert facts["entitled_autonomy_level"] == 1
    assert facts["execution_autonomy_level"] == 6  # Saved choice is not an active grant.
    assert facts["autonomy_block_reason"] == "enterprise_license_inactive"
    with pytest.raises(ValueError, match="enterprise_license_inactive"):
        enforce_autonomy_for_actor(owner.user_id)
    with TestClient(workspace_prefs_app) as client:
        response = client.get("/api/workspace/intelligence", headers=owner.headers)
        # The original auth contract rejects expired trial sessions. It is not
        # bypassed to read preferences, and it does not delete the life identity.
        assert response.status_code == session_status
        denied = client.put(
            "/api/workspace/intelligence",
            headers=owner.headers,
            json={
                "level": 6,
                "expected_owner_id": "tenant:94",
                "expected_revision": prefs["_revision"],
            },
        )
        assert denied.status_code == (401 if session_status == 401 else 403)
    assert workspace_life_identity(owner.user_id) == original
    assert get_workspace_prefs("tenant:94", strict=True) == prefs


def test_primary_life_self_profile_reads_live_owner_authorities(
    workspace_prefs_app, trusted_actor, tmp_path, monkeypatch
):
    from app.db.models.tenant import Tenant
    from app.infrastructure.billing.model_usage import set_model_wallet_balance

    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "models.json"))
    owner = trusted_actor(tenant_id=83, permissions=["customer.view"])
    member = trusted_actor(tenant_id=83)
    other = trusted_actor(tenant_id=84)
    with owner.factory.begin() as db:
        db.add_all(
            [
                Tenant(id=83, code="owner-a", owner_user_id=owner.user_id),
                Tenant(id=84, code="owner-b", owner_user_id=other.user_id),
            ]
        )
    admin = trusted_actor(tenant_id=83, role="admin")
    set_model_wallet_balance(str(owner.user_id), 41)
    url = "/api/workspace/prefs?include_self_profile=true"
    with TestClient(workspace_prefs_app) as client:
        assert client.get(url).status_code == 401
        legacy = client.get("/api/workspace/prefs", headers=owner.headers).json()
        assert "self_profile" not in legacy
        reply = client.get(url, headers=owner.headers)
        assert reply.status_code == 200 and "no-store" in reply.headers["cache-control"]
        profile = reply.json()["self_profile"]
        assert profile["identity"]["life_id"] == legacy["life_identity"]["life_id"]
        assert profile["identity"]["owner_user_id"] == owner.user_id
        assert "customers.query" in profile["capabilities"]["capability_ids"]
        assert "customers.create" not in profile["capabilities"]["capability_ids"]
        assert profile["growth"]["life_growth_history"]["status"] == "unknown"
        assert profile["resources"]["account_model_wallet"]["balance_units"] == 41
        assert profile["resources"]["task_budget"]["status"] == "unknown"
        assert profile["resources"]["compute_capacity"]["status"] == "unknown"
        observed_member = client.get(url, headers=member.headers).json()["self_profile"]
        assert observed_member["identity"] == profile["identity"]
        assert observed_member["resources"]["status"] == "unknown"
        assert observed_member["capabilities"]["status"] == "unknown"
        other_profile = client.get(
            url + f"&owner_user_id={owner.user_id}", headers=other.headers
        ).json()["self_profile"]
        assert other_profile["identity"]["life_id"] != profile["identity"]["life_id"]
        assert other_profile["resources"]["account_model_wallet"]["status"] == "unknown"
        admin_profile = client.get(url, headers=admin.headers).json()["self_profile"]
        assert admin_profile["identity"]["status"] == admin_profile["resources"]["status"] == "unknown"
        set_model_wallet_balance(str(owner.user_id), 13)
        assert (
            client.get(url, headers=owner.headers).json()["self_profile"]["resources"][
                "account_model_wallet"
            ]["balance_units"]
            == 13
        )
        monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "market")
        wallet = client.get(url, headers=owner.headers).json()["self_profile"]["resources"][
            "account_model_wallet"
        ]
        assert wallet["status"] == "unknown" and "balance_units" not in wallet
