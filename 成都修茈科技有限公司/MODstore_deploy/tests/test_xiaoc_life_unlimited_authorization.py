"""Explicit administrator grants never turn absent budgets into implicit authority."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from modstore_server import xiaoc_life_api as api
from modstore_server import xiaoc_life_store as store
from modstore_server.api.deps import get_current_user
from modstore_server.db.xiaoc_life import XiaoCLifeState
from modstore_server.xiaoc_life_policy import (
    IDENTITY_ID,
    LifePolicy,
    LifePolicyError,
    LifeUpdate,
    authorized_deadline,
    parse_time,
)
from tests.test_xiaoc_life_state import configure
from tests.test_xiaoc_life_state import database as database
from tests.test_xiaoc_life_state import finish


def grant():
    return configure(
        daily_token_limit=0,
        daily_token_unlimited=True,
        authorization_expires_at=None,
        authorization_indefinite=True,
    )


def mutate(database, update):
    with database() as session:
        row = session.get(XiaoCLifeState, IDENTITY_ID)
        data = json.loads(row.state_json)
        update(data)
        row.state_json = json.dumps(data)
        session.commit()


def test_explicit_unlimited_grant_keeps_consumption_and_finite_execution_lease(database):
    state = grant()
    mutate(database, lambda d: d["budget"].update(used_tokens=2_000_000))
    now = store.utcnow()
    claim = store.claim_cycle(domain="enterprise", reserve_tokens=200)
    assert claim and claim["reserved_tokens"] == 200
    assert now < parse_time(claim["deadline"]) <= now + timedelta(seconds=301)
    finish(claim, actual_tokens=100)
    state = store.read_state()
    assert state["budget"]["used_tokens"] == 2_000_100
    assert state["budget"]["reserved_tokens"] == 0
    event = next(row for row in state["events"] if row["kind"] == "policy")
    assert event["details"]["budget_authorization"] == {
        "daily_token_limit": 0,
        "daily_token_unlimited": True,
        "authorization_expires_at": None,
        "authorization_indefinite": True,
    }


@pytest.mark.parametrize("barrier", ["paused", "stopped", "unknown_usage", "cycles"])
def test_unlimited_tokens_preserve_existing_stop_and_cycle_gates(database, barrier):
    grant()

    def block(data):
        if barrier == "cycles":
            data["budget"]["cycles"] = data["policy"]["daily_cycle_limit"]
        else:
            data[barrier] = True

    mutate(database, block)
    assert store.claim_cycle(domain="enterprise", reserve_tokens=100) is None
    assert not store.read_state().get("active_cycle")


def test_missing_modes_remain_unauthorized_and_explicit_grant_can_be_revoked(database):
    state = configure(daily_token_limit=0, authorization_expires_at=None)
    assert state["blockers"]
    assert store.claim_cycle(domain="enterprise", reserve_tokens=0) is None
    state = grant()
    revised = store.update_settings(
        LifeUpdate(
            expected_revision=state["revision"],
            policy={
                "daily_token_unlimited": False,
                "authorization_indefinite": False,
            },
        ),
        actor_user_id=7,
    )
    assert revised["blockers"]
    assert store.claim_cycle(domain="enterprise", reserve_tokens=100) is None


def test_unlimited_grant_still_requires_active_admin_and_original_revision(database):
    state = grant()
    body = LifeUpdate(expected_revision=state["revision"], policy={"daily_token_unlimited": True})
    with pytest.raises(LifePolicyError, match="管理员"):
        store.update_settings(body, actor_user_id=999)
    with pytest.raises(LifePolicyError, match="变动"):
        store.update_settings(
            LifeUpdate(
                expected_revision=state["revision"] - 1, policy={"daily_token_unlimited": True}
            ),
            actor_user_id=7,
        )
    assert store.read_state()["revision"] == state["revision"]


@pytest.mark.parametrize("field", ["daily_token_unlimited", "authorization_indefinite"])
def test_grant_flags_are_strict_booleans(field):
    with pytest.raises(ValidationError):
        LifePolicy.model_validate({field: "true"})


def test_indefinite_grant_never_extends_original_business_expiry(database):
    state = grant()
    original = store.utcnow() + timedelta(minutes=2)
    assert authorized_deadline(state["policy"], original) == original
    finite = LifePolicy(authorization_expires_at=original.isoformat()).model_dump()
    assert authorized_deadline(finite, original + timedelta(days=1)) == original
    with pytest.raises(ValidationError):
        LifePolicy(authorization_indefinite=True, authorization_expires_at=original.isoformat())
    with pytest.raises(LifePolicyError):
        store.claim_cycle(domain="enterprise", reserve_tokens=1_000_001)


def test_unlimited_grant_keeps_disabled_exploration_lane(database):
    configure(
        daily_token_limit=0,
        daily_token_unlimited=True,
        authorization_expires_at=None,
        authorization_indefinite=True,
        exploration_percent=0,
    )
    assert store.claim_cycle(domain="exploration", reserve_tokens=100) is None
    assert store.claim_cycle(domain="enterprise", reserve_tokens=100) is not None


def test_indefinite_remote_wait_keeps_original_remote_expiry(database, monkeypatch):
    from modstore_server import strategic_remote_life as remote

    state = grant()
    expiry = store.utcnow() + timedelta(minutes=2)
    monkeypatch.setattr(remote, "_registered", lambda data: {"expires_at": expiry.isoformat()})
    assert remote.waiting_deadline(state) == expiry


def test_legacy_policy_repair_is_explicit_and_revision_bound(database):
    configure(daily_cycle_limit=7, exploration_percent=15, wake_interval_seconds=1230)

    def seed(data):
        data.update(revision=9, level=3, paused=False)
        policy = data["policy"]
        policy.pop("daily_token_unlimited", None)
        policy.pop("authorization_indefinite", None)
        policy.update(daily_token_limit="invalid", authorization_expires_at="permanent")

    mutate(database, seed)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/agent/butler")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7, is_admin=True)
    path = "/api/agent/butler/life"
    with TestClient(app) as client:
        old = client.get(path).json()
        assert old["revision"] == 9 and old["level"] == 3
        assert any("策略状态无效" in b for b in old["blockers"])
        changes = dict(
            daily_token_limit=0,
            daily_token_unlimited=True,
            authorization_expires_at=None,
            authorization_indefinite=True,
        )
        assert client.put(path, json=dict(expected_revision=6, policy=changes)).status_code == 409
        assert (
            client.put(
                path, json=dict(expected_revision=9, policy={"daily_token_limit": 0})
            ).status_code
            == 422
        )
        assert client.get(path).json()["policy"] == old["policy"]
        body = dict(expected_revision=old["revision"], policy=changes)
        response = client.put(path, json=body)
        assert response.status_code == 200
        new = client.get(path).json()
        assert new["revision"] == 10
        assert new["policy"] == {**old["policy"], **changes}
        for field in ("level", "paused", "owner_user_id", "budget"):
            assert new[field] == old[field]
        assert client.put(path, json=body).status_code == 409
        assert client.get(path).json()["revision"] == 10


def test_l4_legacy_budget_explicit_finite_repair_reopens_one_cycle(database, monkeypatch):
    """The level selector alone cannot turn strings into a live budget grant."""
    configure(daily_cycle_limit=4, wake_interval_seconds=900)

    def legacy(data):
        data.update(revision=10, level=4)
        policy = data["policy"]
        policy.pop("daily_token_unlimited")
        policy.pop("authorization_indefinite")
        policy.update(daily_token_limit="unlimited", authorization_expires_at="permanent")

    mutate(database, legacy)
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None
    original = store.read_state()
    assert original["status"] == "blocked"
    deadline = store.utcnow() + timedelta(hours=24)
    update = LifeUpdate(
        expected_revision=original["revision"],
        policy={
            "daily_token_limit": 0,
            "daily_token_unlimited": True,
            "daily_cycle_limit": 4,
            "authorization_expires_at": deadline.isoformat(),
            "authorization_indefinite": False,
        },
    )
    restored = store.update_settings(update, actor_user_id=7)
    assert restored["revision"] == 11 and not restored["blockers"]
    assert restored["owner_user_id"] == original["owner_user_id"]
    assert restored["budget"] == original["budget"]
    assert restored["policy"] == {**original["policy"], **update.policy}
    with pytest.raises(LifePolicyError):
        store.update_settings(update, actor_user_id=7)
    claim = store.claim_cycle(domain="enterprise", reserve_tokens=32768)
    assert claim and claim["reserved_tokens"] == 32768
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None
    finish(claim)
    monkeypatch.setattr(store, "utcnow", lambda: deadline + timedelta(seconds=1))
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None
    assert "自主活动预算未授权或已到期" in store.read_state()["blockers"]


def _owner_l4():
    state = configure(daily_token_limit=0, daily_token_unlimited=True, daily_cycle_limit=4)
    return store.update_settings(
        LifeUpdate(expected_revision=state["revision"], level=4), actor_user_id=7
    )


def _set_management(state, value=True, *, actor=7, **changes):
    return store.update_settings(
        LifeUpdate(
            expected_revision=state["revision"],
            policy={"management_planning_unlimited": value, **changes},
        ),
        actor_user_id=actor,
    )


def test_management_planning_preserves_counts_and_original_expiry_beyond_daily_cap(database):
    original = _owner_l4()
    mutate(database, lambda d: d["budget"].update(cycles=96, used_tokens=2_000_001))
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None
    state = _set_management(original)
    assert not state["blockers"]
    assert state["policy"] == {**original["policy"], "management_planning_unlimited": True}
    assert state["events"][0]["details"]["budget_authorization"]["management_planning_unlimited"]
    claim = store.claim_cycle(domain="enterprise", reserve_tokens=32768)
    assert claim and store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None
    finish(claim, actual_tokens=101)
    current = store.read_state()
    assert current["budget"]["cycles"] == 97
    assert current["budget"]["used_tokens"] == 2_000_102
    assert current["budget"]["reserved_tokens"] == 0
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None  # cadence
    restored = _set_management(current, False)
    assert restored["policy"] == original["policy"]
    assert "今日自主活动次数已耗尽" in restored["blockers"]
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"daily_token_unlimited": False},
        {"authorization_indefinite": True, "authorization_expires_at": None},
        {"daily_token_limit": 1},
        {"authorization_expires_at": None},
        {"management_planning_unlimited": 1},
        {"management_planning_unlimited": "true"},
    ],
)
def test_management_grant_requires_explicit_compatible_policy(bad):
    with pytest.raises(ValidationError):
        LifePolicy.model_validate(
            {
                "management_planning_unlimited": True,
                "daily_token_unlimited": True,
                "authorization_expires_at": (store.utcnow() + timedelta(hours=1)).isoformat(),
                **bad,
            }
        )


def test_management_grant_does_not_transfer_or_extend_and_can_be_revoked_after_expiry(
    database, monkeypatch
):
    prior = _owner_l4()
    expiry = parse_time(prior["policy"]["authorization_expires_at"])
    with pytest.raises(LifePolicyError):
        _set_management(prior, actor=8)
    with pytest.raises(LifePolicyError):
        _set_management(prior, authorization_expires_at=(expiry + timedelta(seconds=1)).isoformat())
    saved = _set_management(prior)
    monkeypatch.setattr(store, "utcnow", lambda: expiry + timedelta(seconds=1))
    assert store.claim_cycle(domain="enterprise", reserve_tokens=1) is None
    off = _set_management(saved, False)
    assert off["policy"] == prior["policy"] and off["blockers"]


@pytest.mark.parametrize(
    "barrier", ["changed_level", "unknown_usage", "stopped", "paused", "missing_receipt", "cadence"]
)
def test_management_grant_requires_current_authority_and_matching_receipt(database, barrier):
    state = _set_management(_owner_l4())
    if barrier == "changed_level":
        changed = store.update_settings(
            LifeUpdate(expected_revision=state["revision"], level=5), actor_user_id=7
        )
        assert not changed["policy"]["management_planning_unlimited"]
        return
    if barrier == "missing_receipt":
        mutate(database, lambda data: data.pop("management_planning_grant_revision"))
    elif barrier == "cadence":
        mutate(database, lambda data: data["policy"].update(wake_interval_seconds=60))
    else:
        mutate(database, lambda data: data.update({barrier: True}))
    assert store.claim_cycle(domain="enterprise", reserve_tokens=10) is None


def test_ordinary_settings_cannot_reissue_missing_management_grant(database):
    state = _set_management(_owner_l4())
    with pytest.raises(LifePolicyError):
        store.update_settings(
            LifeUpdate(expected_revision=state["revision"], policy={"wake_interval_seconds": 60}),
            actor_user_id=7,
        )
    mutate(database, lambda data: data.pop("management_planning_grant_revision"))
    changed = store.update_settings(
        LifeUpdate(expected_revision=state["revision"], mission="继续核对原授权"), actor_user_id=7
    )
    assert changed["blockers"] and "management_planning_grant_revision" not in changed
    assert store.claim_cycle(domain="enterprise", reserve_tokens=32768) is None
    assert not _set_management(changed)["blockers"]


def test_goal_review_advances_cycle_revision_without_losing_management_grant(database):
    from modstore_server.xiaoc_goal_management import ORIGIN

    state = _set_management(_owner_l4())
    goal = {
        "id": "reviewable-1",
        "status": "proposed",
        "candidate_origin": ORIGIN,
        "candidate_owner_user_id": 7,
    }
    mutate(database, lambda data: data["goals"].append(goal))
    updated = store.manage_operating_goal(
        goal["id"],
        action="pause",
        actor_user_id=7,
        expected_revision=state["revision"],
        reason="review",
    )
    assert updated["revision"] == state["revision"] + 1
    assert not updated["blockers"]
    claim = store.claim_cycle(domain="enterprise", reserve_tokens=32768)
    with store.life_execution_scope(claim):
        store.record_cycle_phase(claim, "observe")
        store.record_cycle_phase(claim, "decide")
        grant = store.management_planning_grant(7)
        assert grant["policy_revision"] == updated["revision"]
        assert grant["grant_revision"] == state["revision"]


def test_management_grant_follows_single_live_decision_not_account_alone(database):
    state = _set_management(_owner_l4())
    assert store.management_planning_grant(7) is None
    claim = store.claim_cycle(domain="enterprise", reserve_tokens=32768)
    with store.life_execution_scope(claim):
        assert store.management_planning_grant(7) is None
        store.record_cycle_phase(claim, "observe")
        store.record_cycle_phase(claim, "decide")
        bound = store.management_planning_grant(7)
        assert bound["cycle_id"] == claim["cycle_id"] and "lease_token" not in bound
        assert store.management_planning_grant(8) is None
        store.mark_model_attempt(claim)
        store.record_life_reservation({"request_id": "original-request", "owner_user_id": 7})
        assert store.management_planning_grant(7) is None
        assert store.management_planning_grant(7, request_id="original-request") == bound
        assert store.management_planning_grant(7, request_id="other-request") is None
        with pytest.raises(LifePolicyError):
            store.record_life_reservation({"request_id": "other-request", "owner_user_id": 7})
        _set_management(state, False)
        assert store.management_planning_grant(7, request_id="original-request") is None
