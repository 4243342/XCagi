"""自动审批模式：只有用户明确开启后才按共享自治策略授权步骤。"""

from __future__ import annotations

import json
from pathlib import Path

from app.application.agent_orchestrator.run_models import AgentStep
from app.application.agent_orchestrator.run_repair import RunRepair
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def _step(tool_id: str = "employee", action: str = "execute", risk: str = "medium") -> AgentStep:
    return AgentStep(
        node_id="n1",
        tool_id=tool_id,
        action=action,
        risk=risk,
        idempotent=False,
    )


def test_medium_write_step_still_waits_without_auto_mode():
    assert RunRepair.can_auto_execute(_step()) is False
    assert RunRepair.can_auto_execute(_step(), {}) is False
    assert RunRepair.can_auto_execute(_step(), {"chat_approval_mode": "manual"}) is False


def test_auto_mode_uses_shared_autonomy_policy_for_registered_medium_action(tmp_path, monkeypatch):
    from app.domain.autonomy import autonomy_guard

    registry = json.loads(
        (Path(__file__).parents[2] / "config/risk_actions.registry.json").read_text()
    )
    registry["tools"]["employee"]["actions"]["execute"]["allow_auto_execute"] = True
    path = tmp_path / "risk-actions.json"
    path.write_text(json.dumps(registry))
    monkeypatch.setenv("XCAGI_RISK_REGISTRY_PATH", str(path))
    monkeypatch.setenv("XCAGI_AUTONOMY_MEDIUM_RISK_POLICY", "auto_approve")
    monkeypatch.setattr(autonomy_guard, "_GUARD", None)
    monkeypatch.setattr(autonomy_guard, "_GUARD_POLICY_ENV", "")
    decision = RunRepair.auto_execution_decision(_step(), {"chat_approval_mode": "auto"})
    assert decision is not None
    assert decision["decision"] == "auto_approved"
    assert decision["risk"] == "medium"


def test_auto_mode_preserves_registered_human_approval_requirement():
    assert RunRepair.auto_execution_decision(_step(), {"chat_approval_mode": "auto"}) is None


def test_full_mode_uses_shared_autonomy_policy_with_owner_authorization(
    tmp_path, monkeypatch, trusted_actor
):
    from app.domain.autonomy import autonomy_guard

    registry = json.loads(
        (Path(__file__).parents[2] / "config/risk_actions.registry.json").read_text()
    )
    registry["tools"]["employee"]["actions"]["execute"]["allow_auto_execute"] = True
    path = tmp_path / "risk-actions.json"
    path.write_text(json.dumps(registry))
    monkeypatch.setenv("XCAGI_RISK_REGISTRY_PATH", str(path))
    monkeypatch.setenv("XCAGI_AUTONOMY_MEDIUM_RISK_POLICY", "auto_approve")
    monkeypatch.setattr(autonomy_guard, "_GUARD", None)
    monkeypatch.setattr(autonomy_guard, "_GUARD_POLICY_ENV", "")
    from app.db.models import Tenant
    from app.db.models.user import Session as UserSession
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    owner = trusted_actor(user_id=31, tenant_id=8)
    member = trusted_actor(user_id=32, tenant_id=8)
    with owner.factory.begin() as db:
        db.add(Tenant(id=8, code="full-owner", owner_user_id=owner.user_id, is_active=True))

    def decide(context):
        return RunRepair.auto_execution_decision(_step(), {**context, "chat_approval_mode": "full"})

    assert decide({}) is None
    assert decide(member.context) is None
    assert decide({**owner.context, "tenant_id": "7"}) is None
    assert decide({**owner.context, "_credential_authorization": {}}) is None
    decision = decide(owner.context)
    assert decision is not None
    assert decision["decision"] == "auto_approved"
    assert decision["risk"] == "medium"
    assert "full" in decision["reason"]

    with owner.factory.begin() as db:
        db.get(Tenant, 8).is_active = False
    assert decide(owner.context) is None
    with owner.factory.begin() as db:
        db.get(Tenant, 8).is_active = True
        db.get(UserSession, owner.session_row_id).impersonating_market_user_id = 98
    impersonated = bind_agent_actor_scope(session_id=owner.session_id, user_id=str(owner.user_id))
    assert decide({**owner.context, "_actor_authorization": impersonated}) is None

    with owner.factory.begin() as db:
        db.get(UserSession, owner.session_row_id).impersonating_market_user_id = None
        db.get(Tenant, 8).owner_user_id = member.user_id
    assert decide(owner.context) is None
    assert decide(member.context)["decision"] == "auto_approved"
    with owner.factory.begin() as db:
        db.delete(db.get(UserSession, member.session_row_id))
    assert decide(member.context) is None


def test_full_mode_never_bypasses_hard_boundary():
    decision = RunRepair.auto_execution_decision(
        _step(tool_id="unknown_tool", action="unknown_action"),
        {"chat_approval_mode": "full"},
    )
    assert decision is None
    decision = RunRepair.auto_execution_decision(
        _step(tool_id="", action="db_migration"),
        {"chat_approval_mode": "full"},
    )
    assert decision is None


def test_auto_mode_never_bypasses_hard_boundary():
    # 未注册动作由自治策略 fail-closed，自动审批模式也不能放行。
    decision = RunRepair.auto_execution_decision(
        _step(tool_id="unknown_tool", action="unknown_action"),
        {"chat_approval_mode": "auto"},
    )
    assert decision is None
    decision = RunRepair.auto_execution_decision(
        _step(tool_id="", action="db_migration"),
        {"chat_approval_mode": "auto"},
    )
    assert decision is None


def test_primary_admin_policy_uses_live_host_designation_and_full_mode(monkeypatch, trusted_actor):
    from app.db.models.user import Session
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope, primary_admin

    actor = trusted_actor(tenant_id=7, role="user", tier="admin")
    with actor.factory.begin() as db:
        row = db.get(Session, actor.session_row_id)
        row.tenant_id, row.account_kind = 7, "admin"
        row.market_is_admin, row.market_user_id = True, 41
    binding = bind_agent_actor_scope(session_id=actor.session_id, user_id=str(actor.user_id))
    ctx = dict(actor.context, _actor_authorization=binding, chat_approval_mode="full")
    decide = RunRepair.auto_execution_decision
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:42")
    assert decide(_step(), ctx, preview=True) is None
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    assert primary_admin(ctx)
    assert decide(_step(), ctx, preview=True)["decision"] == "auto_approved"
    for changes in ({"tenant_id": "8"}, {"mod_id": "another"}, {"_credential_authorization": {}},
                    {"_actor_authorization": dict(binding, role="admin")}):
        assert not primary_admin({**ctx, **changes})
    for mode in ("auto", "manual"):
        assert decide(_step(), dict(ctx, chat_approval_mode=mode), preview=True) is None
    for step in (_step("unknown", "action"), _step("desktop_automation", "computer_execute", "high"),
                 _step("employee", "execute", "high")):
        assert decide(step, ctx, preview=True) is None
    with actor.factory.begin() as db:
        db.get(Session, actor.session_row_id).market_is_admin = False
    assert decide(_step(), ctx, preview=True) is None
