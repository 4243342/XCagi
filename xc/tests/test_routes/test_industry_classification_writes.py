"""Exercise the normal write routes across a missing and restored industry authority."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application import market_account
from app.db.models.user import User
from app.fastapi_routes import workspace_prefs_routes as prefs
from app.fastapi_routes.domains.auth import auth_routes
from app.fastapi_routes.mobile_extensions.routes_workspace import WorkspaceRoutes
from app.mod_sdk import industry_baseline as baseline
from app.mod_sdk import product_skus
from tests.test_routes.test_xcmax_admin_component_boundaries import (
    profiles_client as profiles_client,
)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [(None, value) for value in (None, "[", "[]")]
    + [
        (field, value)
        for field in ("system_mod_ids", "legacy_only_industry_ids")
        for value in (None, [], "xcagi-pms", [None], [" "])
    ],
)
def test_classification_failure_and_recovery_across_writes(
    profiles_client, monkeypatch, tmp_path, field, invalid
):
    client, sessions = profiles_client
    authority = Path(baseline.resolve_fhd_config_dir()) / "industry_baseline.json"
    good = json.loads(authority.read_text())
    monkeypatch.setattr(baseline, "resolve_fhd_config_dir", lambda: tmp_path)
    path = tmp_path / authority.name
    path.write_text(json.dumps(good))
    assert baseline.is_new_industry_choice_allowed("制造业", None)

    # The previously valid document cannot authorize writes after it is lost.
    if field is None:
        if invalid is None:
            path.unlink()
        else:
            path.write_text(invalid)
    else:
        broken = dict(good)
        if invalid is None:
            del broken[field]
        else:
            broken[field] = invalid
        path.write_text(json.dumps(broken))

    for system_id in good["system_mod_ids"]:
        assert not baseline.is_new_industry_choice_allowed(system_id, None)
    user = SimpleNamespace(id=7, tenant_id=7, tier="enterprise", industry_id="考勤")
    select = Mock()
    market = AsyncMock()
    write = Mock()
    enqueue = Mock()
    monkeypatch.setattr(product_skus, "resolve_product_sku", lambda: "enterprise")
    monkeypatch.setattr(market_account, "register_market_user", market)
    monkeypatch.setattr(prefs, "get_logged_in_user", lambda request: user)
    monkeypatch.setattr(prefs, "resolve_workspace_owner_id", lambda *_: "tenant:7")
    monkeypatch.setattr(prefs, "patch_workspace_prefs", write)
    monkeypatch.setattr("app.application.xcmax_sync_app.record_change", enqueue)
    client.app.include_router(prefs.router)
    client.app.include_router(auth_routes.router)
    client.app.include_router(
        WorkspaceRoutes(SimpleNamespace(select_industry=select), lambda: user).router,
        prefix="/api/mobile/v1",
    )
    with sessions.begin() as db:
        db.add(
            User(
                username="original",
                password="unused",
                market_user_id=123,
                tier="enterprise",
                industry_id="考勤",
                entitled_industries=["考勤"],
            )
        )

    mid = "考勤" if field == "legacy_only_industry_ids" else "xcagi-pms"
    profile = {"username": "original", "tier": "enterprise", "industry_id": mid}
    writes = [
        ("PUT", "/api/xcmax/admin/users/123/profile", profile),
        ("POST", "/api/xcmax/admin/market/users/123/entitlements/push",
         {"user": {"username": "original"}, "profile": profile, "mod_ids": ["xcagi-pms"]}),
        ("PATCH", "/api/workspace/prefs", {"selected_industry_id": mid}),
        ("POST", "/api/mobile/v1/onboarding/select-industry", {"industry_id": mid}),
        ("POST", "/api/auth/register",
         {"username": "new-enterprise", "password": "sample-pass", "industry_id": mid}),
    ]
    for method, url, payload in writes:
        response = client.request(method, url, json=payload)
        assert response.status_code == 422, response.text
        assert "行业分类配置不可用" in response.text
    for effect in (market, select, write, enqueue):
        effect.assert_not_called()
    with sessions() as db:
        row = db.query(User).one()
        assert (row.username, row.industry_id, row.entitled_industries) == (
            "original",
            "考勤",
            ["考勤"],
        )

    for tier, fixed in (("personal", "通用"), ("admin", "管理端")):
        assert baseline.is_new_industry_choice_allowed(fixed, {"tier": tier})
        assert (
            client.put(
                f"/api/xcmax/admin/users/{456 if tier == 'personal' else 789}/profile",
                json={"username": tier, "tier": tier, "industry_id": fixed},
            ).status_code
            == 200
        )
    path.write_text(json.dumps(good))
    assert all(
        not baseline.is_new_industry_choice_allowed(mid, user) for mid in good["system_mod_ids"]
    )
    assert not baseline.is_new_industry_choice_allowed("考勤", None)
    assert baseline.is_new_industry_choice_allowed("考勤", user)
    response = client.put(
        "/api/xcmax/admin/users/123/profile", json={**profile, "industry_id": "制造业"}
    )
    assert response.status_code == 200
    with sessions() as db:
        assert db.query(User).filter_by(market_user_id=123).one().industry_id == "制造业"
