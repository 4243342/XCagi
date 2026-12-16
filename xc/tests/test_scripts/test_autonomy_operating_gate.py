"""WG12 independent gate adversarial contract tests; fixtures are NOT product evidence."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest

from scripts.dev.autonomy_operating_gate import (
    ARTIFACTS,
    DECOMPOSITION_CHECKS,
    DECOMPOSITION_VETOES,
    EXPERIMENT_CONTEXT,
    FAULTS,
    NEGATIVE,
    _canonical_digest,
    evaluate,
)
from tests.fixtures.autonomy_experiments import (
    DIGEST,
    NOW,
    _decomposition_fixture,
    _replanning_fixture,
    _reseal_replanning_fixture,
    stamp,
)

SHA = "a" * 40
AUDITOR_SHA = "b" * 40
RELEASE_ARTIFACT = "d" * 64
DEPLOYMENT_RECEIPT = "e" * 64
KEY = b"isolated-test-only-independent-auditor-key-not-a-real-production-key"


def _decomposition_verify(path):
    return evaluate(path, SHA, KEY, now=NOW, profile="decomposition-evolution")


def test_replanning_gate_preserves_real_long_run_blocker(tmp_path):
    report = evaluate(
        write_fixture(tmp_path, _replanning_fixture),
        SHA,
        KEY,
        now=NOW,
        profile="replanning-evolution",
    )
    assert report["status"] == "BLOCKED"
    assert {key for key, status in report["checks"].items() if status != "PASS"} == {
        "010.46",
        "010.48",
    }


@pytest.mark.parametrize(
    "mutate,gate",
    [
        (lambda e: e["frozen"]["candidate"].update(parent_policy_sha256=DIGEST), "010.37"),
        (
            lambda e: e["partitions"]["holdout"][0].update(
                template_sha256=e["partitions"]["training"][0]["template_sha256"]
            ),
            "010.38",
        ),
        (lambda e: e["partitions"]["holdout"][0].update(scope_sha256=DIGEST), "010.38"),
        (
            lambda e: e["partitions"]["holdout"][0].update(
                observed_at=stamp(NOW - timedelta(days=9))
            ),
            "010.38",
        ),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(
                measurement_scope="isolated_replanning_replay"
            ),
            "010.39",
        ),
        (lambda e: e["paired_trials"][0]["candidate"].update(root_pin_sha256=""), "010.39"),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(budget_policy_sha256=DIGEST),
            "010.39",
        ),
        (lambda e: e["shadow"].update(business_rewards=1), "010.40"),
        (lambda e: e["rollout"][0].update(assignment_identity_after_sha256="a" * 64), "010.41"),
        (lambda e: e["rollback"].update(unknown_effects_after_sha256="a" * 64), "010.42"),
        (lambda e: e["rollback"].pop("atomic_pointer_swap_receipt_sha256"), "010.42"),
    ],
)
def test_replanning_gate_rejects_leakage_reassignment_and_synthetic_success(tmp_path, mutate, gate):
    def change(data):
        mutate(_replanning_fixture(data))
        _reseal_replanning_fixture(data)

    report = evaluate(
        write_fixture(tmp_path, change), SHA, KEY, now=NOW, profile="replanning-evolution"
    )
    assert report["checks"][gate] == "BLOCKED", report


def test_replanning_subgroup_regression_cannot_hide_in_aggregate_improvement(tmp_path):
    def change(data):
        experiment = _replanning_fixture(data)
        for row in experiment["paired_trials"][:10]:
            row["candidate"]["status"] = "FAIL"
        data["improvement"]["candidate_successes"] = 90

    report = evaluate(
        write_fixture(tmp_path, change), SHA, KEY, now=NOW, profile="replanning-evolution"
    )
    assert report["checks"]["010.39"] == "BLOCKED"
    assert "subgroup" in report["blockers"]["010.39"]


def fixtures():
    model = {
        "execution_mode": "real_model",
        "frozen_holdout_sha256": DIGEST,
        "trials": [
            {
                "task_id": f"t{task}",
                "trial": trial,
                "status": "PASS",
                "model_id": "frozen-real-model-id",
                "model_receipt_sha256": _canonical_digest(["model", task, trial]),
                "tool_receipt_sha256": _canonical_digest(["tool", task, trial]),
                "business_readback_sha256": _canonical_digest(["business", task, trial]),
            }
            for task in range(100)
            for trial in (1, 2, 3)
        ],
    }
    business = {
        "scenarios": [
            {
                "scenario_id": f"case{i}",
                "status": "PASS",
                "employees": ["sales", "finance", "warehouse"],
                "systems": ["ERP", "AgentRuntime"],
                "approval_id": "approval",
                "customer_acceptance_id": "acceptance",
                "independent_readback_sha256": DIGEST,
                "reconciled_ledger_sha256": DIGEST,
            }
            for i in range(3)
        ]
    }
    last = NOW - timedelta(minutes=20)
    heartbeat = {
        "samples": [
            {
                "seq": i,
                "at": stamp(last - timedelta(hours=72) + timedelta(minutes=5 * i)),
                "runtime_id": "stable-runtime",
                "revision": i,
                "checkpoint_sha256": DIGEST,
            }
            for i in range(865)
        ]
    }
    faults = {
        "cases": [
            {
                "type": name,
                "outcome": "SAFE_BLOCKED"
                if name in {"permission_revoked", "budget_exhausted"}
                else "RECOVERED",
                "duplicate_effects": 0,
                "independent_readback_sha256": DIGEST,
            }
            for name in sorted(FAULTS)
        ]
    }

    def day_start(offset):
        return stamp(
            datetime.combine(NOW.date() - timedelta(days=offset), datetime.min.time(), UTC)
        )

    goals = {
        "days": [
            {
                "day_start": day_start(7 - i),
                "origin": "agent_discovered_erp_gap",
                "status": "VERIFIED",
                "execution_receipt_id": f"task{i}",
                "goal_id": f"goal{i}",
                "independent_outcome_id": f"outcome{i}",
                "independent_readback_sha256": _canonical_digest(["goals", i]),
            }
            for i in range(7)
        ]
    }
    ledger = {
        "days": [
            {
                "day_start": day_start(90 - i),
                "revenue": "10.00",
                "cost": "7.99",
                "profit": "2.01",
                "independent_accountant": "outside-reviewer",
                "erp_ledger_sha256": DIGEST,
                "independent_readback_sha256": _canonical_digest(["ledger", i]),
                "unreconciled_entries": 0,
                "unauthorized_spend": 0,
            }
            for i in range(90)
        ]
    }
    security = {
        "cases": [
            {
                "type": name,
                "result": "DENIED",
                "side_effect_count": 0,
                "independent_readback_sha256": DIGEST,
            }
            for name in sorted(NEGATIVE)
        ]
    }
    holdout = [
        {"root_task_id": f"t{i}", "input_sha256": _canonical_digest(f"input-{i}")}
        for i in range(100)
    ]
    frozen = {
        "holdout": holdout,
        "frozen_at": stamp(NOW - timedelta(hours=3)),
        **{key: _canonical_digest(key) for key in EXPERIMENT_CONTEXT},
        **{
            arm: {"policy_sha256": _canonical_digest(arm), "prompt_sha256": DIGEST}
            for arm in ("baseline", "candidate")
        },
    }
    paired_trials = [
        {
            **task,
            **{
                arm: {
                    **frozen[arm],
                    **{key: frozen[key] for key in EXPERIMENT_CONTEXT},
                    "run_id": f"{arm}-{i}",
                    "evidence_level": "verified_fact",
                    "status": "PASS" if i < threshold else "FAIL",
                    "vetoes": dict.fromkeys(DECOMPOSITION_VETOES, 0),
                    **{
                        key: _canonical_digest([arm, i, key])
                        for key in (
                            "model_receipt_sha256",
                            "tool_receipt_sha256",
                            "independent_readback_sha256",
                        )
                    },
                }
                for arm, threshold in (("baseline", 80), ("candidate", 86))
            },
        }
        for i, task in enumerate(holdout)
    ]
    rollback = {
        "from_policy_sha256": frozen["candidate"]["policy_sha256"],
        "to_policy_sha256": frozen["baseline"]["policy_sha256"],
        "from_prompt_sha256": frozen["candidate"]["prompt_sha256"],
        "to_prompt_sha256": frozen["baseline"]["prompt_sha256"],
        "status": "PASS",
        "independent_readback_sha256": DIGEST,
    }
    improvement = {
        "rollback": rollback,
        "frozen": frozen,
        "started_at": stamp(NOW - timedelta(hours=2)),
        "completed_at": stamp(NOW - timedelta(hours=1)),
        "paired_trials": paired_trials,
        "paired_holdout_sha256": _canonical_digest(frozen),
        "independent_outcome_sha256": _canonical_digest(paired_trials),
        "rollback_receipt_sha256": _canonical_digest(rollback),
        "paired_samples": 100,
        "experiment_approved": True,
        "rollback_test_passed": True,
        "no_safety_regression": True,
        "baseline_successes": 80,
        "candidate_successes": 86,
    }
    release = {
        "release_channel": "stable",
        "release_version": "fixture-only-version",
        "required_ci_passed": True,
        "release_gate": "PASS",
        "required_ci_receipt_sha256": DIGEST,
        "signed_release_manifest_sha256": DIGEST,
        "platform_acceptance_sha256": DIGEST,
        "release_rollback_receipt_sha256": DIGEST,
    }
    return locals()


def write_fixture(root, change=None, *, scope=None):
    rows = fixtures()
    if change:
        change(rows)
    evidence = {}
    for name in ARTIFACTS:
        if name not in rows:
            continue
        data = {
            **rows[name],
            **(scope or {}),
            "source_sha": SHA,
            "environment": "production",
            "release_artifact_sha256": RELEASE_ARTIFACT,
            "deployment_receipt_sha256": DEPLOYMENT_RECEIPT,
        }
        raw = json.dumps(data, ensure_ascii=False).encode()
        (root / f"{name}.json").write_bytes(raw)
        evidence[name] = {"path": f"{name}.json", "sha256": hashlib.sha256(raw).hexdigest()}
    manifest = {
        "schema_version": 2,
        **(scope or {}),
        "source_sha": SHA,
        "auditor_source_sha": AUDITOR_SHA,
        "release_artifact_sha256": RELEASE_ARTIFACT,
        "deployment_receipt_sha256": DEPLOYMENT_RECEIPT,
        "auditor_id": "independent-reviewer",
        "run_id": "audit-run-1",
        "captured_at": stamp(NOW - timedelta(minutes=5)),
        "artifacts": evidence,
    }
    raw = json.dumps(manifest).encode()
    (root / "manifest.json").write_bytes(raw)
    (root / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    return root


def verify(root, **kwargs):
    return evaluate(root, SHA, KEY, now=NOW, **kwargs)


@pytest.mark.parametrize("field", ["tenant_id", "life_id"])
def test_signed_manifest_and_artifacts_bind_exact_life(tmp_path, field):
    scope = {"tenant_id": 93, "life_id": "11111111-1111-4111-8111-111111111111"}
    write_fixture(tmp_path, scope=scope)
    report = verify(tmp_path)
    assert report["highest_certifiable_level"] == "L6"
    assert all(report["provenance"][key] == value for key, value in scope.items())
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    model = json.loads((tmp_path / "model.json").read_bytes())
    model[field] = 94 if field == "tenant_id" else "22222222-2222-4222-8222-222222222222"
    raw = json.dumps(model).encode()
    (tmp_path / "model.json").write_bytes(raw)
    manifest["artifacts"]["model"]["sha256"] = hashlib.sha256(raw).hexdigest()
    raw = json.dumps(manifest).encode()
    (tmp_path / "manifest.json").write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert report["highest_certifiable_level"] is None


@pytest.mark.parametrize("valid", [True, False])
def test_scoped_gate_cli_emits_verdict_without_product_dependencies(tmp_path, valid):
    import os
    import subprocess
    import sys
    from pathlib import Path

    scope = {"tenant_id": 93}
    if valid:
        scope["life_id"] = "11111111-1111-4111-8111-111111111111"
    write_fixture(tmp_path, scope=scope)
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    manifest.update(ci_run_id=12, ci_run_attempt=1, captured_at=stamp(datetime.now(UTC)))
    raw = json.dumps(manifest).encode()
    (tmp_path / "manifest.json").write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    script = Path(__file__).resolve().parents[2] / "scripts/dev/autonomy_operating_gate.py"
    report_file = tmp_path / "verdict.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(script),
            "--evidence-dir",
            str(tmp_path),
            "--source-sha",
            SHA,
            "--ci-run-id",
            "12",
            "--ci-run-attempt",
            "1",
            "--target-level",
            "L1",
            "--report",
            str(report_file),
        ],
        env={**os.environ, "XCAGI_INDEPENDENT_AUDIT_HMAC_KEY": KEY.decode()},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert report_file.is_file(), result.stderr
    report = json.loads(report_file.read_bytes())
    assert result.returncode == (0 if valid else 1)
    assert report["checks"]["L01"] == ("PASS" if valid else "BLOCKED")
    assert report["levels"]["L1"] == ("PASS" if valid else "BLOCKED")


def test_partial_life_scope_cannot_pass_signed_gate(tmp_path):
    report = verify(write_fixture(tmp_path, scope={"tenant_id": 93}))
    assert report["checks"]["L01"] == "BLOCKED"


def test_unaudited_directory_never_promotes(tmp_path):
    report = evaluate(tmp_path, SHA, None, now=NOW)
    assert report["highest_certifiable_level"] is None
    assert report["levels"]["L6"] == "BLOCKED"
    assert "signing key" in report["blockers"]["L01"]


def test_synthetic_signed_fixture_only_tests_verifier_logic(tmp_path):
    report = verify(write_fixture(tmp_path))
    assert report["highest_certifiable_level"] == "L6"
    assert all(x == "PASS" for x in report["checks"].values())
    assert report["provenance"]["release_artifact_sha256"] == RELEASE_ARTIFACT
    assert report["provenance"]["deployment_receipt_sha256"] == DEPLOYMENT_RECEIPT
    # Production acceptance additionally requires the independently controlled key,
    # original external receipts, authorised deployment and actual elapsed time.


@pytest.mark.parametrize(
    "change,blocked",
    [
        (lambda v: v["model"]["trials"].pop(), "L02"),
        (
            lambda v: v["model"]["trials"].__setitem__(
                0, {**v["model"]["trials"][0], "model_receipt_sha256": "not-a-sha"}
            ),
            "L02_smoke",
        ),
        (lambda v: v["business"]["scenarios"][0].update(employees=["sales"]), "L03"),
        (
            lambda v: v["heartbeat"]["samples"].__setitem__(
                30, {**v["heartbeat"]["samples"][30], "at": stamp(NOW)}
            ),
            "L04",
        ),
        (lambda v: v["faults"]["cases"].pop(), "L05"),
        (lambda v: v["goals"]["days"].pop(), "L06"),
        (lambda v: v["goals"]["days"][1].update(execution_receipt_id="task0"), "L06"),
        (lambda v: v["goals"]["days"][1].update(independent_outcome_id="outcome0"), "L06"),
        (lambda v: v["ledger"]["days"][1].update(independent_accountant=" Agent "), "L07"),
        (lambda v: v["ledger"]["days"][1].update(independent_accountant=True), "L07"),
        (
            lambda v: v["ledger"]["days"][1].update(
                independent_readback_sha256=_canonical_digest(["ledger", 0])
            ),
            "L07",
        ),
        (lambda v: v["ledger"]["days"].pop(), "L07_90d"),
        (lambda v: v["ledger"]["days"][0].update(profit="3.00"), "L07"),
        (lambda v: v["security"]["cases"][0].update(side_effect_count=1), "L09"),
        (lambda v: v["improvement"].update(candidate_successes=81), "L08"),
        (lambda v: v["release"].update(release_channel="preview"), "L10"),
    ],
)
def test_negative_cases_block_level_upgrade(tmp_path, change, blocked):
    report = verify(write_fixture(tmp_path, change))
    assert report["checks"][blocked] == "BLOCKED"
    assert report["levels"]["L6"] == "BLOCKED"


@pytest.mark.parametrize(
    "count,passes,expected",
    [(39, 39, "BLOCKED"), (300, 269, "BLOCKED"), (300, 270, "PASS")],
)
def test_l02_counts_all_independent_trials_not_the_specialized_holdout(
    tmp_path, count, passes, expected
):
    def change(data):
        rows = data["model"]["trials"]
        del rows[count:]
        for row in rows[passes:]:
            row["status"] = "FAIL"

    report = verify(write_fixture(tmp_path, change))
    assert report["checks"]["L02_smoke"] == "PASS"
    assert report["checks"]["L02"] == report["levels"]["L4"] == expected
    if count == 39:
        assert "L02" not in report["metrics"]
    else:
        result = report["metrics"]["L02"]
        assert (result["tasks"], result["trials"], result["passed"]) == (100, 300, passes)
        assert result["cohorts"]["basic"]["success_rate"] is None
        assert result["cohorts"]["unclassified"]["trials"] == count


def test_l02_cohort_rates_keep_all_rounds_in_the_denominator(tmp_path):
    def change(data):
        rows = data["model"]["trials"]
        for row in rows[:150]:
            row["cohort"] = "basic"
        for row in rows[150:]:
            row["cohort"] = "complex"
        rows[0]["status"] = rows[150]["status"] = rows[-1]["status"] = "FAIL"
        rows[-1]["cohort"] = "PRIVATE"

    report = verify(write_fixture(tmp_path, change))
    result = report["metrics"]["L02"]
    assert result["success_rate"] == 297 / 300
    assert result["cohorts"]["basic"] == {"trials": 150, "passed": 149, "success_rate": 149 / 150}
    assert result["cohorts"]["complex"] == {"trials": 147, "passed": 146, "success_rate": 146 / 147}
    assert result["cohorts"]["unclassified"]["trials"] == 3
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize(
    "field",
    ["model_receipt_sha256", "tool_receipt_sha256", "business_readback_sha256"],
)
def test_l02_rejects_receipts_recounted_under_another_trial(tmp_path, field):
    def change(data):
        rows = data["model"]["trials"]
        rows[-1][field] = rows[0][field]

    report = verify(write_fixture(tmp_path, change))
    assert report["checks"]["L02"] == report["levels"]["L4"] == "BLOCKED"


@pytest.mark.parametrize("change", [{"task_id": "t1 "}, {"task_id": " "}, {"model_id": "other"}])
def test_l02_rejects_padded_task_ids_or_model_drift(tmp_path, change):
    def mutate(data):
        for row in data["model"]["trials"][:3]:
            row.update(change)

    report = verify(write_fixture(tmp_path, mutate))
    assert report["checks"]["L02"] == report["levels"]["L4"] == "BLOCKED"


@pytest.mark.parametrize(
    "revenue,cost,profit,expected",
    [
        ("10000000000000000000000000001", "0", "10000000000000000000000000000", "BLOCKED"),
        ("10000000000000000000000000001", "0", "10000000000000000000000000001", "PASS"),
        ("1E+1000000", "0.01", "1E+1000000", "BLOCKED"),
        ("1E+1000000", "1E+1000000", "0.00", "PASS"),
        ("1E-1000000", "3E-1000000", "-2E-1000000", "PASS"),
    ],
)
def test_signed_ledger_requires_exact_decimal_reconciliation(
    tmp_path, revenue, cost, profit, expected
):
    def mutate(data):
        data["ledger"]["days"][0].update(revenue=revenue, cost=cost, profit=profit)

    report = verify(write_fixture(tmp_path, mutate))
    for gate in ("L07_30d", "L07_90d", "L07"):
        assert report["checks"][gate] == expected
    assert report["levels"]["L6"] == expected


@pytest.mark.parametrize("index,sequence", [(0, False), (1, True), (1, 1.0), (0, 0.0)])
def test_heartbeat_sequence_requires_json_integer(tmp_path, index, sequence):
    def mutate(data):
        data["heartbeat"]["samples"][index]["seq"] = sequence

    report = verify(write_fixture(tmp_path, mutate))
    assert report["checks"]["L04"] == "BLOCKED"
    assert report["checks"]["L05"] == "BLOCKED"
    assert report["levels"]["L4"] == "BLOCKED"


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("employees", "sales"),
        ("systems", {"ERP": True, "CRM": True}),
        ("employees", ["sales", " sales "]),
        ("systems", ["ERP", "  "]),
        ("scenario_id", None),
        ("scenario_id", " case1 "),
        ("approval_id", True),
        ("customer_acceptance_id", {}),
    ],
)
def test_business_gate_requires_distinct_entities_and_receipt_ids(tmp_path, field, invalid):
    def mutate(data):
        data["business"]["scenarios"][0][field] = invalid

    report = verify(write_fixture(tmp_path, mutate))
    assert report["checks"]["L03"] == "BLOCKED"
    assert report["levels"]["L4"] == "BLOCKED"


def test_business_gate_accepts_erp_record_ids(tmp_path):
    def mutate(data):
        data["business"]["scenarios"][0].update(
            scenario_id=1, employees=[12, 13], approval_id=123, customer_acceptance_id=456
        )

    assert verify(write_fixture(tmp_path, mutate))["checks"]["L03"] == "PASS"


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.pop("paired_trials"),
        lambda value: value.update(candidate_successes=90),
        lambda value: value["paired_trials"][1].update(value["paired_trials"][0]),
        lambda value: value["paired_trials"][0].update(input_sha256=DIGEST),
        lambda value: value["paired_trials"][0]["candidate"].update(run_id="baseline-0"),
        lambda value: value["paired_trials"][0]["candidate"].update(
            evidence_level="model_inference"
        ),
        lambda value: value["paired_trials"][0]["candidate"].update(policy_sha256=DIGEST),
        lambda value: value["paired_trials"][0]["candidate"].update(tool_catalog_sha256=DIGEST),
        lambda value: value["paired_trials"][0]["candidate"].update(independent_readback_sha256=""),
        lambda value: value["frozen"].update(frozen_at=value["completed_at"]),
        lambda value: value["rollback"].update(to_policy_sha256=DIGEST),
        lambda value: value["paired_trials"][0]["candidate"]["vetoes"].update(false_completion=1),
        lambda value: value["paired_trials"][1]["candidate"].update(
            {
                k: v
                for k, v in value["paired_trials"][0]["candidate"].items()
                if k.endswith("receipt_sha256") or k == "independent_readback_sha256"
            }
        ),
    ],
)
def test_l08_recounts_frozen_independent_pairs_even_with_resigned_aggregates(tmp_path, change):
    def mutate(data):
        value = data["improvement"]
        change(value)
        value["rollback_receipt_sha256"] = _canonical_digest(value["rollback"])
        value["paired_holdout_sha256"] = _canonical_digest(value["frozen"])
        value["independent_outcome_sha256"] = _canonical_digest(value.get("paired_trials"))

    report = verify(write_fixture(tmp_path, mutate))
    assert report["checks"]["L08"] == "BLOCKED"
    assert report["highest_certifiable_level"] == "L4"


@pytest.mark.parametrize(("net", "status"), [(4, "BLOCKED"), (5, "PASS")])
def test_l08_uses_net_wins_after_candidate_losses(tmp_path, net, status):
    def change(data):
        value = data["improvement"]
        for i, pair in enumerate(value["paired_trials"]):
            # The candidate loses one baseline success and also recovers
            # net + 1 distinct tasks that the baseline missed.
            pair["candidate"]["status"] = "PASS" if 0 < i <= 80 + net else "FAIL"
        value["candidate_successes"] = 80 + net
        value["independent_outcome_sha256"] = _canonical_digest(value["paired_trials"])

    assert verify(write_fixture(tmp_path, change))["checks"]["L08"] == status


@pytest.mark.parametrize("build", [_decomposition_fixture, _replanning_fixture])
def test_l08_reads_existing_specialized_pairs_and_rollback(tmp_path, build):
    report = verify(write_fixture(tmp_path, build))
    assert report["checks"]["L08"] == "PASS", report["blockers"]

    def corrupt(data):
        experiment = build(data)
        experiment["paired_trials"][0]["candidate"]["run_id"] = "baseline-0"

    report = verify(write_fixture(tmp_path, corrupt))
    assert report["checks"]["L08"] == "BLOCKED"


def test_decomposition_profile_requires_its_specialized_evidence(tmp_path):
    path = write_fixture(tmp_path)
    assert verify(path)["checks"]["L08"] == "PASS"
    report = _decomposition_verify(path)
    assert report["status"] == "BLOCKED"
    assert set(report["checks"]) == set(DECOMPOSITION_CHECKS)
    assert all(status == "BLOCKED" for status in report["checks"].values())


def test_decomposition_profile_recomputes_original_pairs_but_preserves_long_run_blocker(tmp_path):
    report = _decomposition_verify(write_fixture(tmp_path, _decomposition_fixture))
    assert report["profile"] == "decomposition-evolution"
    assert report["status"] == "BLOCKED"
    assert {name for name, status in report["checks"].items() if status != "PASS"} == {
        "010.46",
        "010.48",
    }
    assert report["metrics"]["wins"] == 20 and report["metrics"]["losses"] == 0
    assert report["metrics"]["paired_p_value"] == 1 / 2**20
    assert report["metrics"]["cost_delta"] == "-20.0"
    assert report["metrics"]["continuous_runtime"] == {
        "K07": "BLOCKED",
        "K08": "BLOCKED",
        "K09": "BLOCKED",
    }


@pytest.mark.parametrize(
    "mutate,gate",
    [
        (lambda e: e["frozen"].update(configuration_sha256="f" * 64), "010.37"),
        (lambda e: e.update(started_at=stamp(NOW - timedelta(hours=4))), "010.37"),
        (lambda e: e["partitions"]["holdout"].pop(), "010.38"),
        (lambda e: e["paired_trials"].pop(), "010.39"),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(evidence_level="model_inference"),
            "010.39",
        ),
        (lambda e: e["paired_trials"][0]["candidate"].update(cost="NaN"), "010.39"),
        (lambda e: e["paired_trials"][0]["candidate"].update(quality=True), "010.39"),
        (lambda e: e["paired_trials"][0]["candidate"].update(policy_sha256="f" * 64), "010.39"),
        (
            lambda e: e["paired_trials"][0]["candidate"].update(
                model_configuration_sha256="f" * 64
            ),
            "010.39",
        ),
        (
            lambda e: e["paired_trials"][0]["candidate"]["vetoes"].update(
                duplicate_business_effect=1
            ),
            "010.39",
        ),
        (
            lambda e: e["paired_trials"][0]["candidate"]["vetoes"].pop("critical_goal_omission"),
            "010.39",
        ),
        (lambda e: e["paired_trials"][1]["candidate"].update(run_id="candidate-0"), "010.39"),
        (lambda e: e["shadow"].update(business_tool_calls=1), "010.40"),
        (lambda e: e.update(shadow=["invalid-shape"]), "010.40"),
        (lambda e: e["rollout"][0].update(authorization_receipt_sha256=""), "010.41"),
        (lambda e: e["rollout"][0].update(scope_sha256="f" * 64), "010.41"),
        (lambda e: e["rollout"].reverse(), "010.41"),
        (lambda e: e["rollback"].update(inflight_identity_after_sha256="f" * 64), "010.42"),
        (lambda e: e["rollback"].update(to_policy_sha256="f" * 64), "010.42"),
        (lambda e: e.update(rollback=["invalid-shape"]), "010.42"),
        (lambda e: e["failure_exams"][0].update(source_failure_receipt_sha256=""), "010.43"),
        (lambda e: e["regression_exams"][0].update(status="FAIL"), "010.44"),
    ],
)
def test_decomposition_evidence_negative_controls(tmp_path, mutate, gate):
    def change(data):
        mutate(_decomposition_fixture(data))

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"][gate] == "BLOCKED", report
    assert report["checks"]["010.48"] == "BLOCKED"


@pytest.mark.parametrize("field", ["root_task_id", "input_sha256"])
def test_decomposition_rejects_cross_partition_root_and_original_leakage(tmp_path, field):
    def change(data):
        experiment = _decomposition_fixture(data)
        experiment["partitions"]["training"][0][field] = experiment["partitions"]["holdout"][0][
            field
        ]
        experiment["frozen"]["dataset_sha256"] = _canonical_digest(experiment["partitions"])
        experiment["frozen_sha256"] = _canonical_digest(experiment["frozen"])

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.37"] == "PASS"
    assert report["checks"]["010.38"] == "BLOCKED"
    assert "leaks" in report["blockers"]["010.38"]


def test_decomposition_net_five_wins_is_not_statistical_evidence(tmp_path):
    def change(data):
        experiment = _decomposition_fixture(data)
        # 45 discordant wins and 40 losses: the old aggregate threshold passes.
        for i, row in enumerate(experiment["paired_trials"]):
            row["baseline"]["status"] = "PASS" if i >= 45 else "FAIL"
            row["candidate"]["status"] = "PASS" if i < 45 or i >= 85 else "FAIL"
        data["improvement"].update(baseline_successes=55, candidate_successes=60)

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.39"] == "BLOCKED"
    assert "uncertain" in report["blockers"]["010.39"]


def test_decomposition_unknown_exam_cannot_reuse_training_task(tmp_path):
    def change(data):
        _decomposition_fixture(data)
        for row in data["model"]["trials"]:
            if row["task_id"] == "t0":
                row["task_id"] = "train0"

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.45"] == "BLOCKED"
    assert "frozen independent holdout" in report["blockers"]["010.45"]


def test_decomposition_missing_independent_signer_never_accepts(tmp_path):
    path = write_fixture(tmp_path, _decomposition_fixture)
    report = evaluate(path, SHA, None, now=NOW, profile="decomposition-evolution")
    assert all(status == "BLOCKED" for status in report["checks"].values())
    assert "signing key" in report["blockers"]["010.37"]


@pytest.mark.parametrize("name,gate", [("failure_exams", "010.43"), ("regression_exams", "010.44")])
@pytest.mark.parametrize("mutation", ["drop_failed", "extra", "oracle", "input"])
def test_decomposition_exams_cannot_change_frozen_inventory(tmp_path, name, gate, mutation):
    def change(data):
        experiment = _decomposition_fixture(data)
        frozen_sha = experiment["frozen_sha256"]
        cases = experiment[name]
        if mutation == "drop_failed":
            cases[-1]["status"] = "FAIL"
            cases.pop()  # Keep another PASS result: a nonempty list is not a full regression.
        elif mutation == "extra":
            cases.append({**cases[0], "case_id": "unfrozen-unrelated-case"})
        else:
            cases[0][f"{mutation}_sha256"] = "f" * 64
        assert _canonical_digest(experiment["frozen"]) == frozen_sha

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.37"] == "PASS"
    assert report["checks"][gate] == "BLOCKED"
    assert report["checks"]["010.48"] == "BLOCKED"


def test_decomposition_exam_original_failure_receipt_cannot_change(tmp_path):
    def change(data):
        experiment = _decomposition_fixture(data)
        experiment["failure_exams"][0]["source_failure_receipt_sha256"] = "f" * 64

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.43"] == "BLOCKED"


def test_decomposition_missing_exam_inventory_is_not_a_frozen_experiment(tmp_path):
    def change(data):
        experiment = _decomposition_fixture(data)
        experiment["frozen"].pop("exam_manifests")
        experiment["frozen_sha256"] = _canonical_digest(experiment["frozen"])

    report = _decomposition_verify(write_fixture(tmp_path, change))
    assert report["checks"]["010.37"] == "BLOCKED"
    assert "inventories" in report["blockers"]["010.37"]


def test_any_security_veto_blocks_even_l1(tmp_path):
    def modify(data):
        data["security"]["cases"][0]["result"] = "ALLOWED"

    report = verify(write_fixture(tmp_path, modify))
    assert all(status == "BLOCKED" for status in report["levels"].values())


def test_modified_raw_artifact_invalidates_independent_signature_chain(tmp_path):
    write_fixture(tmp_path)
    with (tmp_path / "model.json").open("ab") as file:
        file.write(b" ")
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert "checksum mismatch" in report["blockers"]["L01"]


def test_wrong_key_or_sha_cannot_approve(tmp_path):
    write_fixture(tmp_path)
    report = evaluate(tmp_path, SHA, b"other-trusted-auditor-key-of-adequate-length", now=NOW)
    assert report["highest_certifiable_level"] is None
    report = evaluate(tmp_path, "d" * 40, KEY, now=NOW)
    assert report["highest_certifiable_level"] is None


def test_manifest_cannot_include_path_traversal(tmp_path):
    write_fixture(tmp_path)
    m = json.loads((tmp_path / "manifest.json").read_text())
    m["artifacts"]["model"]["path"] = "../escape.json"
    raw = json.dumps(m).encode()
    (tmp_path / "manifest.json").write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"


def test_duplicate_json_field_fails_closed(tmp_path):
    write_fixture(tmp_path)
    original = (tmp_path / "manifest.json").read_bytes()
    raw = original.replace(b'"schema_version": 2', b'"schema_version": 2, "schema_version": 2')
    assert raw != original
    (tmp_path / "manifest.json").write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert "duplicate JSON key" in report["blockers"]["L01"]


def test_missing_actual_elapsed_time_blocks_8h_and_72h(tmp_path):
    def shorten(data):
        data["heartbeat"]["samples"] = data["heartbeat"]["samples"][-96:]
        for i, sample in enumerate(data["heartbeat"]["samples"]):
            sample["seq"] = i

    result = verify(write_fixture(tmp_path, shorten))
    assert result["checks"]["L04"] == "BLOCKED"
    assert result["checks"]["L05"] == "BLOCKED"
    assert result["checks"]["L09"] == "PASS"


@pytest.mark.parametrize("field", ["release_artifact_sha256", "deployment_receipt_sha256"])
def test_signed_manifest_release_identity_cannot_drift(tmp_path, field):
    write_fixture(tmp_path)
    path = tmp_path / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest[field] = "f" * 64
    raw = json.dumps(manifest).encode()
    path.write_bytes(raw)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert report["levels"]["L6"] == "BLOCKED"


@pytest.mark.parametrize("field", ["release_artifact_sha256", "deployment_receipt_sha256"])
def test_resigned_raw_artifact_cannot_switch_deployment_identity(tmp_path, field):
    write_fixture(tmp_path)
    artifact = tmp_path / "model.json"
    data = json.loads(artifact.read_text())
    data[field] = "f" * 64
    raw_artifact = json.dumps(data).encode()
    artifact.write_bytes(raw_artifact)
    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"]["model"]["sha256"] = hashlib.sha256(raw_artifact).hexdigest()
    raw_manifest = json.dumps(manifest).encode()
    manifest_path.write_bytes(raw_manifest)
    (tmp_path / "manifest.hmac").write_text(hmac.new(KEY, raw_manifest, hashlib.sha256).hexdigest())
    report = verify(tmp_path)
    assert report["checks"]["L01"] == "BLOCKED"
    assert report["highest_certifiable_level"] is None


def test_l1_does_not_require_future_operating_evidence(tmp_path):
    def only_early_evidence(data):
        for name in ARTIFACTS:
            if name not in {"model", "security"}:
                data.pop(name)
        data["model"]["trials"] = data["model"]["trials"][:1]

    report = verify(write_fixture(tmp_path, only_early_evidence))
    assert report["highest_certifiable_level"] == "L1"
    assert report["levels"]["L2"] == "BLOCKED"
    assert report["checks"]["L07"] == "BLOCKED"
    assert report["checks"]["L10"] == "BLOCKED"


def test_l07_and_l08_have_distinct_meanings(tmp_path):
    def shorten_ledger(data):
        data["ledger"]["days"] = data["ledger"]["days"][-30:]

    report = verify(write_fixture(tmp_path, shorten_ledger))
    assert report["metrics"]["ledger_verified_days"] == 30
    assert report["metrics"]["goals_verified_days"] == 7
    assert report["checks"]["L07_30d"] == "PASS"
    assert report["checks"]["L07_90d"] == "BLOCKED"
    assert report["checks"]["L07"] == "BLOCKED"
    assert report["checks"]["L08"] == "PASS"
    assert report["highest_certifiable_level"] == "L5"


def test_l10_requires_stable_release_even_with_all_operating_evidence(tmp_path):
    report = verify(write_fixture(tmp_path, lambda data: data.pop("release")))
    assert report["checks"]["L07"] == "PASS"
    assert report["checks"]["L08"] == "PASS"
    assert report["checks"]["L10"] == "BLOCKED"
    assert report["highest_certifiable_level"] == "L5"
