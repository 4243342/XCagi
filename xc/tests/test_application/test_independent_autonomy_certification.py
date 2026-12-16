"""Independent receipt signing, exact deployment binding and host admission tests."""

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.application import tenant_workspace_prefs as prefs
from app.domain.identity import autonomy_facts
from app.domain.identity import certification as cert
from scripts.dev.autonomy_operating_gate import _issue_certificate
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

NOW = datetime(2026, 12, 5, 16, tzinfo=UTC)
BINDING = {
    "source_sha": "a" * 40,
    "release_artifact_sha256": "b" * 64,
    "deployment_receipt_sha256": "c" * 64,
}
SCOPE = {"tenant_id": 93, "life_id": "11111111-1111-4111-8111-111111111111"}
SCOPED_BINDING = {**BINDING, **SCOPE}


def _status(raw, private, now=NOW, *, state="good", **updates):
    """Synthetic auditor status only; never published to production."""
    key = serialization.load_pem_private_key(private.read_bytes(), password=None)
    payload = {
        "schema": cert.STATUS_SCHEMA,
        "certificate_sha256": hashlib.sha256(raw).hexdigest(),
        "status": state,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        **updates,
    }
    signature = base64.b64encode(key.sign(cert.canonical_payload(payload))).decode()
    return json.dumps({"payload": payload, "signature": signature}).encode()


def _verify(raw, public, private, *, binding=SCOPED_BINDING, now=NOW, status=None):
    return cert.verify_certificate(
        raw, binding=binding, public_keys=(public,), now=now,
        revocation_raw=_status(raw, private) if status is None else status,
    )


@pytest.fixture
def issued(tmp_path):
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "auditor.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    report = {
        "source_sha": BINDING["source_sha"],
        "highest_certifiable_level": "L4",
        "levels": {f"L{i}": "PASS" if i <= 4 else "BLOCKED" for i in range(1, 7)},
        "provenance": {
            **SCOPED_BINDING,
            "auditor_source_sha": "d" * 40,
            "manifest_sha256": "e" * 64,
            "ci_run_id": 12,
            "ci_run_attempt": 1,
        },
    }
    raw = _issue_certificate(report, private_key_path=private, now=NOW, valid_hours=24)
    return raw, public, private, report


def test_independent_issuer_and_host_verify_exact_same_receipt(issued):
    raw, public, private, _ = issued
    assert _verify(raw, public, private) == 4
    facts = autonomy_facts(
        membership=6, enterprise_active=True, execution_level=4, verified_level=4
    )
    assert facts["autonomy_activation"] == "eligible"
    assert facts["verified_autonomy_level"] == 4
    assert facts["autonomy_block_reason"] is None
    above = autonomy_facts(
        membership=6, enterprise_active=True, execution_level=6, verified_level=4
    )
    assert above["autonomy_activation"] == "blocked"
    assert above["autonomy_block_reason"] == "enterprise_authorization_required"
    expired = autonomy_facts(
        membership=6, enterprise_active=False, execution_level=4, verified_level=4
    )
    assert expired["autonomy_block_reason"] == "enterprise_license_inactive"


@pytest.mark.parametrize("field", tuple(SCOPED_BINDING))
def test_other_installation_or_life_cannot_reuse_receipt(issued, field):
    raw, public, private, _ = issued
    replacement = (
        94 if field == "tenant_id" else
        "22222222-2222-4222-8222-222222222222" if field == "life_id" else
        "f" * len(BINDING[field])
    )
    assert _verify(raw, public, private, binding={**SCOPED_BINDING, field: replacement}) is None


def test_expired_future_forged_or_untrusted_receipt_is_rejected(issued):
    raw, public, private, _ = issued
    assert _verify(raw, public, private, now=NOW + timedelta(hours=24)) is None
    assert _verify(raw, public, private, now=NOW - timedelta(seconds=1)) is None
    assert cert.verify_certificate(
        raw, binding=SCOPED_BINDING, public_keys=(), now=NOW,
        revocation_raw=_status(raw, private),
    ) is None
    other = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    assert _verify(raw, other, private) is None
    forged = json.loads(raw)
    forged["payload"]["level"] = 6
    forged_raw = json.dumps(forged).encode()
    assert _verify(forged_raw, public, private) is None


def test_missing_revoked_stale_forged_or_other_receipt_status_is_rejected(issued):
    raw, public, private, _ = issued
    assert cert.verify_certificate(raw, binding=SCOPED_BINDING, public_keys=(public,), now=NOW) is None
    assert _verify(raw, public, private, status=_status(raw, private, state="revoked")) is None
    assert _verify(raw, public, private, now=NOW + timedelta(minutes=5)) is None
    assert _verify(raw, public, private, status=_status(raw, private, now=NOW + timedelta(seconds=1))) is None
    assert _verify(raw, public, private, status=_status(b"other receipt", private)) is None
    forged = json.loads(_status(raw, private, state="revoked"))
    forged["payload"]["status"] = "good"
    assert _verify(raw, public, private, status=json.dumps(forged).encode()) is None
    assert _verify(raw, public, private, status=_status(
        raw, private, expires_at=(NOW + timedelta(minutes=6)).isoformat()
    )) is None


@pytest.mark.parametrize("field", tuple(SCOPE))
def test_legacy_unscoped_manifest_cannot_issue_host_certificate(issued, field):
    _, _, private, report = issued
    report["provenance"].pop(field)
    with pytest.raises(ValueError, match="scope"):
        _issue_certificate(report, private_key_path=private, now=NOW, valid_hours=24)


@pytest.mark.parametrize("field,value", [("tenant_id", True), ("tenant_id", "93"), ("life_id", "invalid")])
def test_invalid_scope_is_fail_closed(issued, field, value):
    raw, public, private, _ = issued
    assert _verify(raw, public, private, binding={**SCOPED_BINDING, field: value}) is None


def test_blocked_gate_cannot_issue_certificate(issued):
    _, _, private, report = issued
    report["levels"]["L3"] = "BLOCKED"
    with pytest.raises(ValueError, match="No independently certifiable level"):
        _issue_certificate(report, private_key_path=private, now=NOW, valid_hours=24)


def test_host_receipt_absence_and_removal_are_fail_closed(issued, tmp_path, monkeypatch):
    from app import build_identity

    _, public, private, report = issued
    path = tmp_path / "certificate.json"
    status = tmp_path / "certificate.json.status.json"
    # Sign with the real current clock for this host read, not a frozen test date.
    now = datetime.now(UTC)
    raw = _issue_certificate(report, private_key_path=private, now=now, valid_hours=24)
    monkeypatch.setenv("XCAGI_INDEPENDENT_AUTONOMY_CERTIFICATE_PATH", str(path))
    monkeypatch.setattr(cert, "TRUSTED_INDEPENDENT_AUDIT_KEYS_PEM", (public,))
    monkeypatch.setattr(build_identity, "verified_autonomy_deployment_binding", lambda: BINDING)
    assert prefs._host_verified_autonomy_level(SCOPE) is None
    path.write_bytes(raw)
    assert prefs._host_verified_autonomy_level(SCOPE) is None
    status.write_bytes(_status(raw, private, now=now))
    assert prefs._host_verified_autonomy_level(SCOPE) == 4
    assert prefs._host_verified_autonomy_level({**SCOPE, "tenant_id": 94}) is None
    status.write_bytes(_status(raw, private, now=now, state="revoked"))
    assert prefs._host_verified_autonomy_level(SCOPE) is None
    status.unlink()
    assert prefs._host_verified_autonomy_level(SCOPE) is None
    status.write_bytes(_status(raw, private, now=now))
    monkeypatch.setattr(cert, "TRUSTED_INDEPENDENT_AUDIT_KEYS_PEM", ())
    assert prefs._host_verified_autonomy_level(SCOPE) is None
    monkeypatch.setattr(cert, "TRUSTED_INDEPENDENT_AUDIT_KEYS_PEM", (public,))
    path.unlink()
    assert prefs._host_verified_autonomy_level(SCOPE) is None


def test_actual_installed_stamps_and_original_deployment_receipt(tmp_path, monkeypatch):
    from app import build_identity

    monkeypatch.setattr(build_identity, "__file__", str(tmp_path / "app/build_identity.py"))
    monkeypatch.setattr(build_identity, "_local_git_sha", lambda root: "")
    monkeypatch.setattr(build_identity, "verified_source_sha", lambda: BINDING["source_sha"])
    monkeypatch.setattr(build_identity.sys, "frozen", False, raising=False)
    (tmp_path / ".deploy-git-sha").write_text(BINDING["source_sha"])
    (tmp_path / ".deploy-sha256").write_text(BINDING["release_artifact_sha256"])
    with pytest.raises(ValueError, match="deployment identity missing"):
        build_identity.verified_autonomy_deployment_binding()
    receipt = b'{"deployment":"original independent evidence"}'
    (tmp_path / ".deploy-receipt.json").write_bytes(receipt)
    assert build_identity.verified_autonomy_deployment_binding() == {
        **BINDING, "deployment_receipt_sha256": hashlib.sha256(receipt).hexdigest(),
    }
    (tmp_path / ".deploy-identity-pending").touch()
    with pytest.raises(ValueError, match="transaction pending"):
        build_identity.verified_autonomy_deployment_binding()
    (tmp_path / ".deploy-identity-pending").unlink()
    (tmp_path / ".deploy-git-sha").write_text("f" * 40)
    with pytest.raises(ValueError, match="source differs"):
        build_identity.verified_autonomy_deployment_binding()


def test_existing_autonomy_gate_consumes_host_verified_level(monkeypatch):
    monkeypatch.setattr(
        prefs, "workspace_life_identity", lambda actor: {"tenant_id": 93}
    )
    monkeypatch.setattr(prefs, "get_workspace_prefs", lambda *args, **kw: {"level": 6})
    monkeypatch.setattr(
        prefs, "enterprise_autonomy_facts",
        lambda *args: autonomy_facts(
            membership=6, enterprise_active=True, execution_level=6, verified_level=4
        ),
    )
    prefs.enforce_autonomy_for_actor(1, required_level=4)
    with pytest.raises(ValueError, match="enterprise_authorization_required"):
        prefs.enforce_autonomy_for_actor(1, required_level=5)


def test_signed_receipt_is_bound_to_real_host_life_and_rechecked_on_admission(
    issued, trusted_actor, tmp_path, monkeypatch
):
    from app import build_identity
    from app.application.workspace_self_profile import workspace_self_profile
    from app.db.models.tenant import Tenant

    owner = trusted_actor(tenant_id=93)
    other = trusted_actor(tenant_id=94)
    with owner.factory.begin() as db:
        db.add_all([
            Tenant(id=93, code="cert-a", owner_user_id=owner.user_id,
                   plan_id="saas-permanent-standard"),
            Tenant(id=94, code="cert-b", owner_user_id=other.user_id,
                   plan_id="saas-permanent-standard"),
        ])
    for tenant in (93, 94):
        prefs.patch_workspace_prefs(
            f"tenant:{tenant}", {prefs.ENTERPRISE_LEVEL_KEY: 6}
        )
    identity = prefs.workspace_life_identity(owner.user_id)
    _, public, private, report = issued
    report["provenance"].update(cert.validate_scope(identity))
    now = datetime.now(UTC)
    raw = _issue_certificate(report, private_key_path=private, now=now, valid_hours=24)
    path = tmp_path / "scoped.json"
    status = tmp_path / "scoped.json.status.json"
    path.write_bytes(raw)
    status.write_bytes(_status(raw, private, now=now))
    monkeypatch.setenv("XCAGI_INDEPENDENT_AUTONOMY_CERTIFICATE_PATH", str(path))
    monkeypatch.setattr(cert, "TRUSTED_INDEPENDENT_AUDIT_KEYS_PEM", (public,))
    monkeypatch.setattr(build_identity, "verified_autonomy_deployment_binding", lambda: BINDING)
    # Real host identity, preferences, subscription and admission; only the
    # independently supplied public key/deployment fact are isolated fixtures.
    profile = workspace_self_profile(owner.context, expected_identity=identity)
    assert profile["identity"]["life_id"] == identity["life_id"]
    assert profile["deployment"] == {"status": "observed", **BINDING}
    assert profile["growth"]["certified_autonomy"] == {"status": "observed", "level": 4}
    assert profile["growth"]["life_growth_history"]["status"] == "unknown"
    prefs.enforce_autonomy_for_actor(owner.user_id, required_level=4)
    with pytest.raises(ValueError, match="enterprise_authorization_required"):
        prefs.enforce_autonomy_for_actor(owner.user_id, required_level=5)
    with pytest.raises(ValueError, match="enterprise_authorization_required"):
        prefs.enforce_autonomy_for_actor(other.user_id, required_level=4)
    status.write_bytes(_status(raw, private, now=now, state="revoked"))
    profile = workspace_self_profile(owner.context, expected_identity=identity)
    assert profile["growth"]["certified_autonomy"]["status"] == "unknown"
    with pytest.raises(ValueError, match="enterprise_authorization_required"):
        prefs.enforce_autonomy_for_actor(owner.user_id, required_level=4)


def test_status_from_another_even_trusted_auditor_cannot_validate_receipt(issued, tmp_path):
    raw, public, _, _ = issued
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "other.pem"
    private.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    other = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    assert cert.verify_certificate(
        raw, binding=SCOPED_BINDING, public_keys=(public, other), now=NOW,
        revocation_raw=_status(raw, private),
    ) is None


def test_certificate_expiry_and_v1_schema_rejected_even_with_independent_signature(issued):
    raw, public, private, _ = issued
    payload = json.loads(raw)["payload"]
    with pytest.raises(ValueError, match="not currently valid"):
        cert.validate_payload(payload, binding=SCOPED_BINDING, now=NOW + timedelta(hours=24))
    payload["schema"] = "xcagi.independent-autonomy/v1"
    for field in SCOPE:
        payload.pop(field)
    key = serialization.load_pem_private_key(private.read_bytes(), password=None)
    signature = base64.b64encode(key.sign(cert.canonical_payload(payload))).decode()
    old_raw = json.dumps({"payload": payload, "signature": signature}).encode()
    assert _verify(old_raw, public, private) is None


@pytest.mark.parametrize("entry", ["chat", "goal"])
def test_personal_runtime_rechecks_current_contract_and_certification(
    trusted_actor, monkeypatch, issued, tmp_path, entry
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from app import build_identity
    from app.application import market_account
    from app.application.agent_runtime.goal_admission import trusted_runtime_context
    from app.application.ai_chat.compat.helpers import (
        _runtime_context_with_authenticated_actor,
    )
    from app.db.models.tenant import Tenant
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.fastapi_routes.workspace_prefs_routes import router
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    actor = trusted_actor(tenant_id=606, tier="personal")
    with actor.factory.begin() as db:
        db.add(Tenant(id=606, code="personal-runtime", owner_user_id=actor.user_id))
        user = db.get(User, actor.user_id)
        user.market_user_id = 606
        session = db.get(UserSession, actor.session_row_id)
        session.market_user_id = 606
        session.market_access_token = "actor-market-token"
    # Resolve a fresh live binding after attaching the market identity.
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    def admitted():
        if entry == "chat":
            return _runtime_context_with_authenticated_actor(
                actor.request, {"execution_autonomy_level": 6}
            )
        return trusted_runtime_context(
            request_runtime_context(actor.request, {"turn_id": "personal-runtime"})
        )[0]

    def denied():
        error = HTTPException if entry == "chat" else XiaoxBindingError
        with pytest.raises(error) as exc:
            admitted()
        if entry == "chat":
            assert exc.value.status_code == 403
            assert exc.value.detail["error_code"] == "autonomy_level_denied"
        else:
            assert exc.value.code == "autonomy_level_denied"

    now = datetime.now(UTC)
    contract = {
        "subscription_level": 4,
        "authorization_status": "active",
        "contract_version": "xcagi.membership.v1",
        "owner_user_id": 606,
        "source_order_id": "runtime-order",
        "valid_from": (now - timedelta(days=1)).isoformat(),
        "valid_until": (now + timedelta(days=1)).isoformat(),
    }
    upstream = AsyncMock(return_value={"membership": contract})
    monkeypatch.setattr(market_account, "_proxy_json", upstream)
    assert admitted()["execution_autonomy_level"] == 1
    application = FastAPI()
    application.include_router(router)
    owner = f"session:{actor.user_id}"
    with TestClient(application) as client:
        changed = client.put(
            "/api/workspace/intelligence",
            headers=actor.headers,
            json={
                "expected_owner_id": owner,
                "expected_revision": 0,
                "level": 3,
            },
        )
        assert changed.status_code == 200, changed.text
    identity = changed.json()["life_identity"]
    denied()  # The distributed build has no trusted independent receipt.
    _, public, private, report = issued
    report["provenance"].update(cert.validate_scope(identity))
    raw = _issue_certificate(report, private_key_path=private, now=now, valid_hours=1)
    path = tmp_path / "personal-certificate.json"
    status = path.with_name(path.name + ".status.json")
    path.write_bytes(raw)
    status.write_bytes(_status(raw, private, now=now))
    monkeypatch.setenv("XCAGI_INDEPENDENT_AUTONOMY_CERTIFICATE_PATH", str(path))
    monkeypatch.setattr(cert, "TRUSTED_INDEPENDENT_AUDIT_KEYS_PEM", (public,))
    monkeypatch.setattr(build_identity, "verified_autonomy_deployment_binding", lambda: BINDING)
    assert admitted()["execution_autonomy_level"] == 3
    from app.application.tenant_workspace_prefs import workspace_execution_level

    context = request_runtime_context(actor.request, {})
    context["execution_autonomy_level"] = 1
    assert workspace_execution_level(context) == 1
    upstream.reset_mock()
    with pytest.raises(XiaoxBindingError, match="个人账号无企业业务写入权益"):
        workspace_execution_level(context, business_write=True)
    upstream.assert_not_called()
    prefs.patch_workspace_prefs(owner, {prefs.PERSONAL_LEVEL_KEY: 4})
    for prior in range(1, 7):
        old_task = {
            **context,
            "execution_autonomy_level": prior,
            "turn_id": "original-limited-task",
        }
        assert trusted_runtime_context(old_task)[0]["execution_autonomy_level"] == min(prior, 4)
    prefs.patch_workspace_prefs(owner, {prefs.PERSONAL_LEVEL_KEY: 3})
    upstream.side_effect = ConnectionError("isolated market unavailable")
    denied()
    upstream.side_effect = None
    contract["subscription_level"] = 2
    denied()
    contract.update(subscription_level=4, authorization_status="revoked")
    denied()
    contract.update(authorization_status="active", owner_user_id=607)
    denied()
    contract.update(owner_user_id=606, valid_until=now.isoformat())
    denied()
    contract["valid_until"] = (now + timedelta(days=1)).isoformat()
    status.write_bytes(_status(raw, private, now=now, state="revoked"))
    denied()
    status.write_bytes(_status(raw, private, now=now))

    async def revoke_while_reading(*args, **kwargs):
        from app.utils.time import utc_now_naive

        with actor.factory.begin() as db:
            db.get(UserSession, actor.session_row_id).expires_at = utc_now_naive() - timedelta(
                seconds=2
            )
        return {"membership": contract}

    upstream.side_effect = revoke_while_reading
    denied()
    assert prefs.get_workspace_prefs(owner)[prefs.PERSONAL_LEVEL_KEY] == 3


def test_unattached_personal_runtime_uses_own_preference_without_inventing_a_tenant(trusted_actor):
    from fastapi import HTTPException

    from app.application.agent_runtime.goal_admission import trusted_runtime_context
    from app.application.ai_chat.compat.helpers import (
        _runtime_context_with_authenticated_actor,
    )
    from app.application.tenant_workspace_prefs import PERSONAL_LEVEL_KEY, patch_workspace_prefs
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    actor = trusted_actor(tenant_id=None, tier="personal")
    chat = _runtime_context_with_authenticated_actor(actor.request, {"tenant_id": 123})
    assert chat["execution_autonomy_level"] == 1
    assert not chat.get("tenant_id")
    assert (
        trusted_runtime_context({**actor.context, "turn_id": "personal"})[0][
            "execution_autonomy_level"
        ]
        == 1
    )
    patch_workspace_prefs(f"session:{actor.user_id}", {PERSONAL_LEVEL_KEY: 2})
    with pytest.raises(HTTPException) as denied:
        _runtime_context_with_authenticated_actor(actor.request, {})
    assert denied.value.status_code == 403
    with pytest.raises(XiaoxBindingError) as denied_goal:
        trusted_runtime_context({**actor.context, "turn_id": "personal"})
    assert denied_goal.value.code == "autonomy_level_denied"
