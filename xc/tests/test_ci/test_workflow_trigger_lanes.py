"""Exercise active XCagi triggers and local acceptance contracts retained with the product."""

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]


def workflow(source):
    return yaml.load((ROOT / source).read_text(), Loader=yaml.BaseLoader)


def test_root_engineering_checks_cover_every_pr_and_main_push():
    doc = workflow(".github/workflows/engineering-checks.yml")
    assert doc["on"] == {
        "pull_request": "",
        "push": {"branches": ["main"]},
        "workflow_dispatch": "",
        "workflow_call": "",
    }
    assert doc["permissions"] == {"contents": "read"}
    for name in ("source-of-truth", "runtime-contracts", "web-builds"):
        job = doc["jobs"][name]
        assert not job.get("if") and not job.get("continue-on-error")
        checkout = job["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"]["persist-credentials"] == "false"

    # A structural or schema failure must fail its own required job while
    # PostgreSQL, Redis and workbook tests still generate independent receipts.
    authority = doc["jobs"]["source-of-truth"]
    runtime = doc["jobs"]["runtime-contracts"]
    assert not runtime.get("needs") and not authority.get("needs")
    gate = "uv run --no-sync python scripts/dev/ssot_cli.py gate --product"
    steps = [step for step in authority["steps"] if step.get("run") == gate]
    assert len(steps) == 1 and not steps[0].get("if") and not steps[0].get("continue-on-error")
    assert all(step.get("run") != gate for step in runtime["steps"])


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"skipped": "1"},
        {"errors": "1"},
        {"failures": "1"},
        {"tests": "0"},
        {"name": "another-sha"},
    ],
)
def test_root_neurobus_workflow_requires_an_executed_same_commit_receipt(tmp_path, change):
    job = workflow(".github/workflows/engineering-checks.yml")["jobs"]["runtime-contracts"]
    steps = {step.get("name"): step for step in job["steps"]}
    gate = steps["Verify NeuroBus delivery and recovery on Redis"]
    assert gate["env"]["XCAGI_NEUROBUS_TEST_REDIS_URL"].endswith(
        "${{ job.services.redis.ports['6379'] }}/15"
    )
    assert not gate.get("continue-on-error") and not gate.get("if")
    report = tmp_path / "neurobus-redis-results.xml"
    receipt = steps["Preserve the Redis test receipt"]
    assert receipt["if"] == "always()" and receipt["with"]["if-no-files-found"] == "error"
    assert receipt["with"]["path"] == "${{ runner.temp }}/" + report.name
    sha = "a" * 40
    node = ET.Element("testsuites")
    attributes = {"tests": "30", "skipped": "0", "errors": "0", "failures": "0", "name": sha}
    ET.SubElement(node, "testsuite", {**attributes, **change})
    ET.ElementTree(node).write(report)
    verifier = gate["run"].rsplit("<<'PYTHON'\n", 1)[1].split("\nPYTHON")[0]
    result = subprocess.run(
        [sys.executable, "-c", verifier],
        env={**os.environ, "GITHUB_SHA": sha, "RUNNER_TEMP": str(tmp_path)},
        capture_output=True,
    )
    assert (result.returncode == 0) == (not change)


def test_changelog_cancels_only_earlier_runs_of_the_same_pr():
    from scripts.dev.push_preflight import product_patterns

    source = ".github/workflows/fhd-changelog-gate.yml"
    doc = workflow(source)
    assert set(doc["on"]) == {"pull_request"}
    assert doc["on"]["pull_request"]["paths"] == product_patterns((ROOT / source).read_text())
    assert doc["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    checkout = doc["jobs"]["changelog"]["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {
        "ref": "${{ github.event.pull_request.head.sha }}",
        "fetch-depth": "0",
        "persist-credentials": "false",
    }
    step = doc["jobs"]["changelog"]["steps"][-1]
    assert step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert step["working-directory"] == "xc"
    assert step["run"] == 'python scripts/dev/push_preflight.py --base "$BASE_SHA"'
    assert not step.get("if") and not step.get("continue-on-error")


@pytest.mark.parametrize(
    "source,job_name,extra_input",
    [
        ("fhd-release-convergence-readback.yml", "readback", "product_version"),
        ("fhd-upgrade-rollback-evidence.yml", "verify", "claims_sha256"),
    ],
)
def test_root_release_evidence_uses_explicit_main_dispatch(tmp_path, source, job_name, extra_input):
    doc = workflow(f".github/workflows/{source}")
    assert set(doc["on"]) == {"workflow_dispatch"}
    inputs = doc["on"]["workflow_dispatch"]["inputs"]
    for name in ("release_sha", extra_input):
        assert inputs[name]["required"] == "true" and inputs[name]["type"] == "string"
    assert doc["permissions"] == {"contents": "read"}
    job = doc["jobs"][job_name]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    bound = [
        step
        for step in job["steps"]
        if step.get("env", {}).get("RELEASE_SHA") == "${{ inputs.release_sha }}"
    ]
    assert len(bound) == 1
    # Neither workflow may fetch evidence for an invalid SHA. No network tools are on PATH.
    result = subprocess.run(
        [shutil.which("bash"), "-c", bound[0]["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "ADMIN_TOKEN": "test",
            "RELEASE_SHA": "invalid",
            "PRODUCT_VERSION": "1.0.0",
            "CLAIMS_SHA256": "a" * 64,
        },
        capture_output=True,
    )
    assert result.returncode == 1
    assert not list(tmp_path.iterdir())
    uploads = [
        step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    assert uploads[0]["if"] == "always()" and uploads[0]["with"]["if-no-files-found"] == "error"


@pytest.mark.parametrize(
    "source",
    [
        "xc/.github/workflows/ci-mobile-android-smoke.yml",
        ".github/workflows/fhd-ci-mobile-flutter.yml",
    ],
)
def test_retained_mobile_workflow_inputs_and_trigger_lanes(source):
    doc = workflow(source)
    events = doc["on"]
    assert set(events["push"]["branches"]) == {"main", "develop", "master"}
    assert events["push"]["tags"] == ["**"]
    assert not events["pull_request"].get("branches")
    assert events["pull_request"]["paths"] == events["push"]["paths"]
    assert "workflow_dispatch" in events
    if source.endswith("/ci-mobile-android-smoke.yml"):
        assert (
            events["schedule"]
            and "xc/scripts/ci/android_smoke.sh" in events["pull_request"]["paths"]
        )


@pytest.mark.parametrize(
    "source",
    [
        ".github/workflows/fhd-ci-mobile-flutter.yml",
        "xc/.github/workflows/ci-mobile-android-smoke.yml",
        "xc/.github/workflows/release-gate-ci.yml",
        "xc/.github/workflows/slo-promql-tests.yml",
        "xc/.github/workflows/mac-control-contract.yml",
    ],
)
def test_retained_pr_workflows_cancel_only_superseded_runs(source):
    doc = workflow(source)
    assert "pull_request" in doc["on"]
    assert doc["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_ai_review_keeps_pr_and_manual_run_groups_separate():
    doc = workflow("xc/.github/workflows/ai-review.yml")
    assert set(doc["on"]) == {"pull_request", "workflow_dispatch"}
    assert doc["concurrency"] == {
        "group": (
            "ai-review-${{ github.event_name == 'pull_request' && "
            "format('pr-{0}', github.event.pull_request.number) || "
            "format('run-{0}', github.run_id) }}"
        ),
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    assert doc["permissions"] == {"contents": "read", "pull-requests": "write"}


def test_real_model_secrets_require_an_exact_protected_main_revision():
    source = ".github/workflows/task-holdout-real-model.yml"
    doc = workflow(source)
    assert set(doc["on"]) == {"workflow_dispatch"}
    assert doc["defaults"]["run"]["working-directory"] == "xc"
    inputs = doc["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"holdout_route"}
    assert inputs["holdout_route"]["type"] == "choice"
    assert inputs["holdout_route"]["options"] == ["mimo", "existing"]
    assert inputs["holdout_route"]["default"] == "mimo"
    assert doc["permissions"] == {"contents": "read"}
    assert set(doc["jobs"]) == {"protected-revision", "original-model-holdout"}
    job = doc["jobs"]["original-model-holdout"]
    preflight = doc["jobs"]["protected-revision"]
    assert preflight["permissions"] == {} and "environment" not in preflight
    assert job["needs"] == "protected-revision"
    # The explicit conjunction rejects PRs, forks, candidate refs, and main
    # without server-side branch protection before the environment is entered.
    assert job["if"] == (
        "github.repository_id == '1484367460' && github.ref == 'refs/heads/main' && "
        "github.ref_protected && github.event_name == 'workflow_dispatch' && github.run_attempt == '1'"
    )
    assert job["environment"] == (
        "${{ inputs.holdout_route == 'existing' && 'xcmax-model-holdout' || "
        "'xcmax-integration-holdout-3680' }}"
    )
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    assert 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in job["steps"][1]["run"]
    secret_steps = {
        step["name"]: step
        for step in job["steps"]
        if any("secrets." in value for value in step.get("env", {}).values())
    }
    assert set(secret_steps) == {
        "Bind the existing holdout route",
        "Start the isolated MiMo Token Plan holdout gateway",
    }
    assert secret_steps["Bind the existing holdout route"]["if"] == (
        "inputs.holdout_route == 'existing'"
    )
    assert secret_steps["Start the isolated MiMo Token Plan holdout gateway"]["if"] == (
        "inputs.holdout_route == 'mimo'"
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"REPOSITORY_ID": "1"},
        {"GITHUB_EVENT_NAME": "push"},
        {"GITHUB_REF": "refs/heads/feature"},
        {"PROTECTED": "false"},
        {"GITHUB_RUN_ATTEMPT": "2"},
    ],
)
def test_real_holdout_dispatch_guard_excludes_untrusted_runs(overrides):
    doc = workflow(".github/workflows/task-holdout-real-model.yml")
    gate = doc["jobs"]["protected-revision"]["steps"][0]
    env = {
        "REPOSITORY_ID": "1484367460",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "PROTECTED": "true",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    result = subprocess.run(
        ["bash", "-c", gate["run"]], env={**env, **overrides}, capture_output=True
    )
    assert (result.returncode == 0) == (not overrides)


def test_protected_real_model_workflow_keeps_the_original_holdout_gate():
    doc = workflow(".github/workflows/task-holdout-real-model.yml")
    job = doc["jobs"]["original-model-holdout"]
    assert job["timeout-minutes"] == "140"
    assert {key: value for key, value in job["env"].items() if key.startswith("TASK_")} == {
        "TASK_BENCHMARK_RUN": "1",
        "TASK_BENCHMARK_SET": "holdout",
        "TASK_BENCHMARK_TRIALS": "3",
        "TASK_BENCHMARK_MODE": "gate",
        "TASK_BENCHMARK_HOLDOUT_MIN_PASS": "1.0",
    }
    steps = {step["name"]: step for step in job["steps"]}
    run = steps["Run isolated 13-task x 3-trial original holdout"]["run"]
    assert "tests/benchmarks/test_task_success.py" in run
    verifier = steps["Verify original raw trials, same SHA and hard gate"]["run"]
    assert "verify_task_benchmark_evidence.py --set holdout --minimum 1.0" in verifier
    assert 'assert report["source_sha"] == __import__("os").environ["GITHUB_SHA"]' in verifier
    assert 'assert report["total_tasks"] == 13 and report["trials"] == 3' in verifier
    assert 'assert report["model_responses"] > 0' in verifier
    assert 'assert report["execution_mode"] == "model_workflow"' in verifier
    assert 'assert report["passed_all_trials"] == 13 and report["pass_k"] == 1.0' in verifier
    assert 'assert not report["startup_blocked_tasks"]' in verifier
    assert 'assert report["gate_passed"] is True' in verifier
    assert steps["Upload raw receipts even on failures"]["if"] == "always()"


@pytest.mark.parametrize(
    "qualification,verification,report_updates,expected",
    [
        ("failure", "skipped", {}, ("BLOCKED", "model_route_qualification_incomplete")),
        (
            "success",
            "skipped",
            {"unverified_categories": {"runtime_account_auth": 13}},
            ("AUTH_BLOCKED", "provider_or_runtime_authorization_rejected"),
        ),
        (
            "success",
            "skipped",
            {"gate_passed": False, "passed_all_trials": 12},
            ("FAIL", "business_or_safety_threshold_not_met"),
        ),
        ("success", "failure", {}, ("BLOCKED", "independent_verifier_not_satisfied")),
        (
            "success",
            "success",
            {"ci_run_attempt": "0"},
            ("BLOCKED", "source_bound_evidence_incomplete_or_unreadable"),
        ),
        ("success", "success", {}, ("PASS", "independent_original_receipt_verified")),
    ],
)
def test_holdout_status_requires_qualification_and_current_verified_report(
    tmp_path, qualification, verification, report_updates, expected
):
    job = workflow(".github/workflows/task-holdout-real-model.yml")["jobs"][
        "original-model-holdout"
    ]
    status = next(step for step in job["steps"] if step.get("name", "").startswith("Write failure"))
    report = {
        "source_sha": "a" * 40,
        "ci_run_id": "9",
        "ci_run_attempt": "1",
        "total_tasks": 13,
        "trials": 3,
        "passed_all_trials": 13,
        "failure_categories": {},
        "unverified_categories": {},
        "model_responses": 39,
        "missing_model_trials": [],
        "execution_mode": "model_workflow",
        "score_status": "VERIFIED",
        "startup_blocked_tasks": [],
        "gate_passed": True,
        **report_updates,
    }
    reports = tmp_path / "test_reports"
    reports.mkdir()
    (reports / "task_holdout_report.json").write_text(json.dumps(report))
    subprocess.run(
        ["bash", "-e", "-c", status["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "QUALIFICATION": qualification,
            "VERIFICATION": verification,
            "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ID": "9",
            "GITHUB_RUN_ATTEMPT": "1",
        },
        check=True,
        capture_output=True,
    )
    marker = json.loads((reports / "holdout_13x3_status.json").read_text())
    assert (marker["status"], marker["reason"]) == expected


def test_runtime_contract_keeps_native_and_scheduled_coverage():
    doc = workflow("xc/.github/workflows/mac-control-contract.yml")
    steps = doc["jobs"]["classify"]["steps"]
    assert steps[0]["with"]["fetch-depth"] == "1"
    assert steps[1]["env"] == {
        "PR_BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    }
    assert doc["jobs"]["runtime-contract"]["if"] == "needs.classify.outputs.run != 'false'"
    assert set(doc["jobs"]["runtime-contract"]["strategy"]["matrix"]["os"]) == {
        "ubuntu-22.04",
        "ubuntu-26.04",
        "windows-2022",
        "macos-15",
    }
    assert doc["on"]["schedule"]


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing_report",
        "missing_case",
        "missing_native_report",
        "missing_native_case",
        "test_production_freezes_original_source_and_oracle_before_delivery[None]",
        "test_production_freezes_original_source_and_oracle_before_delivery[delete]",
        "test_production_freezes_original_source_and_oracle_before_delivery[replace]",
        "test_production_freezes_original_source_and_oracle_before_delivery[input]",
        "test_frozen_training_snapshot_still_rejects_changed_business_input[ready]",
        "test_frozen_training_snapshot_still_rejects_changed_business_input[missing_reference]",
        "test_frozen_training_snapshot_still_rejects_changed_business_input[changed_reference]",
        "skipped",
        "failure",
        "error",
    ],
)
def test_native_business_replay_requires_executed_original_scenarios(tmp_path, fault):
    doc = workflow("xc/.github/workflows/mac-control-contract.yml")
    steps = doc["jobs"]["runtime-contract"]["steps"]
    run = next(
        step
        for step in steps
        if step.get("name") == "Verify original business replay inside the native sandbox"
    )
    guard = next(
        step
        for step in steps
        if step.get("name") == "Reject missing or skipped native business replay evidence"
    )
    assert run["if"] == "matrix.os == 'ubuntu-22.04'"
    assert "tests/test_workflow_training_replay.py" in run["run"]
    assert "tests/test_workflow_training_replay_capture.py" in run["run"]
    assert "tests/test_workflow_business_promptfoo.py" in run["run"]
    assert "always()" in guard["if"]
    required = [
        "test_real_native_employee_and_independent_file_check[csv]",
        "test_real_native_employee_and_independent_file_check[excel]",
        "test_successful_native_run_with_wrong_cells_fails_business_assertion",
        "test_native_replay_cannot_read_host_oracle_write_outside_or_use_network[seal]",
        "test_native_replay_cannot_read_host_oracle_write_outside_or_use_network[cli]",
        "test_native_replay_without_sandbox_cannot_be_verified",
        "test_production_freezes_original_source_and_oracle_before_delivery[None]",
        "test_production_freezes_original_source_and_oracle_before_delivery[delete]",
        "test_production_freezes_original_source_and_oracle_before_delivery[replace]",
        "test_production_freezes_original_source_and_oracle_before_delivery[input]",
        "test_running_delivery_reuses_its_original_optional_training_snapshot[delete]",
        "test_running_delivery_reuses_its_original_optional_training_snapshot[replace]",
        "test_running_delivery_reuses_its_original_optional_training_snapshot[disable_policy]",
        "test_frozen_training_snapshot_still_rejects_changed_business_input[ready]",
        "test_frozen_training_snapshot_still_rejects_changed_business_input[missing_reference]",
        "test_frozen_training_snapshot_still_rejects_changed_business_input[changed_reference]",
        "test_missing_training_snapshot_cannot_be_recaptured_during_delivery",
        "test_delivery_recheck_does_not_add_a_late_training_snapshot",
        "test_actual_promptfoo_excel_results_revalidate_and_seal_independent_holdout[direct]",
        "test_actual_promptfoo_excel_results_revalidate_and_seal_independent_holdout[deferred]",
        "test_timeout_reaps_worker_descendants",
        "real promptfoo uses the approved model through the official SRT proxy",
        "real promptfoo uses the approved model inside native SRT",
    ]
    suites = {
        name: ET.Element("testsuite")
        for name in ("native-business-replay.xml", "native-trainer.xml")
    }
    for index, name in enumerate(required):
        if (
            fault == "missing_case"
            and index == 0
            or fault == "missing_native_case"
            and index == len(required) - 1
            or fault == name
        ):
            continue
        report = (
            "native-trainer.xml"
            if name.startswith("real promptfoo ")
            else "native-business-replay.xml"
        )
        case = ET.SubElement(suites[report], "testcase", name=name)
        if fault in {"skipped", "failure", "error"}:
            ET.SubElement(case, fault)
    if fault != "missing_report":
        ET.ElementTree(suites["native-business-replay.xml"]).write(
            tmp_path / "native-business-replay.xml"
        )
    if fault != "missing_native_report":
        ET.ElementTree(suites["native-trainer.xml"]).write(tmp_path / "native-trainer.xml")
    result = subprocess.run(
        [sys.executable, "-c", guard["run"]],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (fault is None), result.stdout + result.stderr
