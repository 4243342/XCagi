"""Public founder status projection and configured publication destinations."""

from __future__ import annotations

import json

from app.application.founder_autonomy_status import (
    build_founder_autonomy_snapshot,
    build_public_founder_autonomy_projection,
    write_public_founder_autonomy_projection,
)
from tests.test_application.test_founder_autonomy_status import (
    NOW,
    _ready_customer_value,
    _surfaces,
)


def test_public_projection_is_sanitized_and_written_to_all_site_targets(
    tmp_path,
    monkeypatch,
) -> None:
    snapshot = build_founder_autonomy_snapshot(
        runtime={
            "ok": True,
            "latest_event_at": NOW.isoformat(),
            "active_gates": {"ok": False, "blocking_keys": ["secret-gate"]},
            "governance_gate": {"ok": False, "reason": "internal-reason"},
            "evidence": {"open_run_ids": ["private-run-id"]},
        },
        approvals={"local_pending": 1},
        customer_value=_ready_customer_value(verified_paid_amount_cents=999999),
        autonomy_audit={
            "source_authoritative": True,
            "append_only": True,
            "append_only_enforced": True,
            "total": 4,
            "allow_count": 4,
            "posthoc_conclusive_count": 2,
            "posthoc_eligible_allow_count": 2,
            "posthoc_eligible_conclusive_count": 1,
            "posthoc_pending_count": 1,
            "posthoc_pending_contracts": [
                {
                    "action": "self_maintenance_l1_merge",
                    "source": "self_maintenance_loop.remote_merge_request",
                    "count": 1,
                }
            ],
            "posthoc_maturity_minutes": 90,
            "posthoc_uncovered_count": 1,
            "posthoc_coverage_rate": 66.67,
            "prohibited_miss_evidence_status": "unknown",
            "posthoc_uncovered_contracts": [
                {
                    "action": "daily_digest",
                    "source": "daily_digest.cron",
                    "count": 1,
                }
            ],
        },
        surfaces=_surfaces(),
        generated_at=NOW,
    )
    public = build_public_founder_autonomy_projection(snapshot)
    body = str(public)

    assert public["schema"] == "xcagi.public_founder_autonomy/v1"
    assert len(public["dimensions"]) == 7
    assert public["proof"]["paid_value_verified"] is True
    assert public["proof"]["paid_delivery_verified"] is True
    assert public["proof"]["customer_acceptance_verified"] is True
    assert public["proof"]["runtime_provenance_ok"] is False
    assert public["proof"]["employee_workforce_ready"] is False
    assert public["proof"]["alignment_posthoc"] == {
        "status": "unknown",
        "coverage_rate": 66.67,
        "allow_count": 4,
        "conclusive_count": 2,
        "eligible_allow_count": 2,
        "eligible_conclusive_count": 1,
        "pending_count": 1,
        "pending_contracts": [
            {
                "action": "self_maintenance_l1_merge",
                "source": "self_maintenance_loop.remote_merge_request",
                "count": 1,
            }
        ],
        "maturity_minutes": 90,
        "uncovered_count": 1,
        "uncovered_contracts": [
            {
                "action": "daily_digest",
                "source": "daily_digest.cron",
                "count": 1,
            }
        ],
    }
    assert "private-run-id" not in body
    assert "secret-gate" not in body
    assert "999999" not in body

    company = tmp_path / "成都修茈科技有限公司"
    market = company / "MODstore_deploy" / "market" / "public"
    live = tmp_path / "live-site"
    company.mkdir(parents=True)
    market.mkdir(parents=True)
    live.mkdir()
    monkeypatch.setenv("XCMAX_PUBLIC_SITE_LIVE_ROOTS", str(live))
    result = write_public_founder_autonomy_projection(snapshot, repo_root=tmp_path)

    assert result["ok"] is True
    assert len(result["written"]) == 3
    assert (company / "download-founder-autonomy.json").is_file()
    assert (market / "download-founder-autonomy.json").is_file()
    assert (live / "download-founder-autonomy.json").is_file()


def test_runtime_publishes_only_to_live_roots_when_a_legacy_checkout_is_configured(
    tmp_path, monkeypatch
) -> None:
    checkout = tmp_path / "previous-checkout"
    old_company = checkout / "成都修茈科技有限公司"
    old_market = old_company / "MODstore_deploy" / "market" / "public"
    old_market.mkdir(parents=True)
    artifact = "download-founder-autonomy.json"
    (old_company / artifact).write_bytes(b"archived company snapshot")
    (old_market / artifact).write_bytes(b"archived market snapshot")
    live = tmp_path / "live-site"
    live.mkdir()
    monkeypatch.setenv("XCMAX_MONOREPO_ROOT", str(checkout))
    monkeypatch.setenv("XCMAX_PUBLIC_SITE_LIVE_ROOTS", str(live))

    receipt = write_public_founder_autonomy_projection({})

    assert receipt["ok"] is True
    assert receipt["written"] == [str(live / artifact)]
    assert json.loads((live / artifact).read_text(encoding="utf-8")) == receipt["payload"]
    assert (old_company / artifact).read_bytes() == b"archived company snapshot"
    assert (old_market / artifact).read_bytes() == b"archived market snapshot"
