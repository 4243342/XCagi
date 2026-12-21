"""Check the active web builds and the retained frontend gate implementations."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "xc/.github/workflows/ci-cd.yml"
HYGIENE = ROOT / "xc/scripts/ci/check_repo_hygiene.sh"


@pytest.fixture
def pipeline():
    return yaml.safe_load(SOURCE.read_text())["jobs"]


def test_product_entry_gate_runs_the_registered_suites_once():
    frontend = ROOT / "xc/frontend"
    scripts = json.loads((frontend / "package.json").read_text())["scripts"]
    admin_check, vitest = scripts["test:product-entries"].split(" && ")
    assert shlex.split(admin_check) == [
        "node",
        "--test",
        "../admin-console/tests/vite-config.test.mjs",
    ]
    command = shlex.split(vitest)
    assert command[:3] == ["npm", "test", "--"]
    suites = command[3:]
    assert len(suites) == len(set(suites))
    assert all((frontend / suite).is_file() for suite in suites)
    assert {
        "tests/productEntrypoints.test.ts",
        "tests/siteMarketNavigation.test.ts",
        "tests/downloadPage.test.ts",
        "src/components/Sidebar.test.ts",
        "src/components/DutyRunPanel.admin-console.test.ts",
        "src/components/chat/EnterpriseIntelligencePicker.test.ts",
        "src/views/ChatTaskNavigation.mod.test.ts",
        "src/components/settings/MobilePairingQrCard.test.ts",
    } <= set(suites)


MARKET = "成都修茈科技有限公司/MODstore_deploy/market"
WEB_COMMANDS = [
    ["xc/frontend", "npm", "ci", "--no-audit", "--no-fund"],
    [
        "xc",
        "uv",
        "sync",
        "--locked",
        "--python",
        "3.12",
        "--extra",
        "server-api",
        "--extra",
        "dev",
        "--extra",
        "browser",
    ],
    [
        "xc",
        "uv",
        "run",
        "--no-sync",
        "python",
        "-m",
        "pytest",
        "-q",
        "-o",
        "addopts=",
        "--tb=short",
        "-o",
        "junit_suite_name=<source>",
        "--junitxml=<evidence>/results.xml",
        "tests/test_browser_mod_candidate_surfaces.py",
        "tests/test_browser_ecommerce_pending.py",
    ],
    [MARKET, "npm", "ci", "--no-audit", "--no-fund"],
    [MARKET, "node", "--test", "scripts/test-native-bindings.mjs"],
    [MARKET, "node", "--check", "../../contact-intake.js"],
    [
        MARKET,
        "npx",
        "--no-install",
        "vitest",
        "run",
        "src/components/EnterpriseSolutionOffers.test.ts",
        "src/coverage.contact-intake-bridge.test.ts",
        "src/router/index.test.ts",
        "src/router/guards.test.ts",
        "src/api/catalog.test.ts",
        "src/App.test.ts",
        "src/coverage.store-script-extra.test.ts",
        "src/views/AdminEmployeeAutonomyView.handoff.test.ts",
        "src/corp-butler/advisorProfileFromContext.test.ts",
        "src/api/employees.test.ts",
        "src/components/admin/AdminDutyEmployeeGraph.refresh.test.ts",
    ],
    [
        MARKET,
        "npx",
        "--no-install",
        "vitest",
        "run",
        "src/corp-butler/CorpButlerRoot.reception.test.ts",
        "src/corp-butler/corpReceptionSession.test.ts",
        "src/corp-butler/assistantAvatar.test.ts",
        "src/composables/agent/useCorpAgentEngine.test.ts",
        "src/utils/lightMarkdown.test.ts",
        "src/utils/butlerBubbleText.test.ts",
        "src/components/floating-agent/AgentMessageBubble.test.ts",
        "src/components/floating-agent/AgentChatHistory.test.ts",
    ],
    [MARKET, "npm", "run", "build:corp-butler"],
    [
        MARKET,
        "npx",
        "--no-install",
        "playwright",
        "test",
        "public-trust-pages.spec.ts",
        "public-trust-market.spec.ts",
        "--workers=1",
        "--reporter=list",
    ],
    [
        "xc/frontend",
        "npm",
        "test",
        "--",
        "tests/dataKeyAuditPage.test.js",
        "src/components/industry/IndustryHandover.test.ts",
        "src/components/industry/EcommerceFulfillmentReview.test.ts",
    ],
    ["xc/frontend", "npm", "run", "test:product-entries"],
    [
        "xc/frontend",
        "npm",
        "test",
        "--",
        "tests/macControlPanel.test.ts",
        "tests/macControlPanel.keepAlive.test.ts",
        "tests/macControlPanel.events.test.ts",
        "src/api/macControl.test.ts",
        "src/composables/useAppBoot.test.ts",
        "src/utils/sidebarNavigation.test.ts",
        "src/views/LoginView.functions.test.ts",
        "src/views/login-view/useLoginViewQr.test.ts",
        "src/views/login-view/loginIndustryBootstrap.test.ts",
        "src/api/auth.test.ts",
        "src/api/core.accountSwitch.test.ts",
        "src/api/xcmaxMarketProxy.admin-console.test.ts",
        "src/components/DutyRosterRefresh.admin-console.test.ts",
        "src/components/DutyFlowGraph.admin-console.test.ts",
        "tests/dutyRosterLayoutReadability.test.ts",
        "src/stores/kellai.test.ts",
        "src/components/im/KellaiCustomerInbox.test.ts",
        "src/views/KellaiModule.test.ts",
        "src/api/kellaiBinding.test.ts",
        "src/stores/agentTaskCenter.test.ts",
        "src/composables/useRoutedTaskWorkspace.test.ts",
        "src/composables/chatWorkflowPanel/usePhoneAgentPolling.test.ts",
        "src/components/task-center/NotificationInbox.test.ts",
        "--maxWorkers=2",
    ],
    [
        "xc/frontend",
        "npm",
        "test",
        "--",
        "src/composables/persyKnowledgeComposables.test.ts",
        "--maxWorkers=2",
    ],
    [
        "xc/frontend",
        "npm",
        "test",
        "--",
        "src/components/industry/FurnitureInstallationReceipt.test.js",
        "src/components/industry/FurnitureInstallationReceipt.lifecycle.test.js",
        "--maxWorkers=2",
    ],
    ["xc/admin-console", "npm", "run", "build"],
    [
        "xc",
        "uv",
        "sync",
        "--locked",
        "--python",
        "3.12",
        "--extra",
        "server-api",
        "--extra",
        "dev",
    ],
    [
        "xc",
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-q",
        "tests/release_gate/test_installed_admin_candidate.py",
    ],
    ["xc/frontend", "npm", "run", "tokens:check"],
    ["xc/frontend", "npm", "run", "build:strict"],
    ["xc/sunbird-console", "npm", "run", "build"],
]


@pytest.mark.parametrize("fail_index", [-1, *range(len(WEB_COMMANDS))])
def test_root_web_builds_run_product_scripts_and_propagate_failure(tmp_path, fail_index):
    _probe_web_builds(tmp_path, fail_index)


@pytest.mark.parametrize(
    "defect", ["missing_xml", "skipped", "wrong_source", "missing_receipt", "missing_ecommerce_receipt", "missing_png"]
)
def test_root_web_builds_reject_incomplete_native_browser_evidence(tmp_path, defect):
    _probe_web_builds(tmp_path, -1, defect)


def _probe_web_builds(tmp_path, fail_index, defect=""):

    workflow = yaml.safe_load((ROOT / ".github/workflows/engineering-checks.yml").read_text())
    job = workflow["jobs"]["web-builds"]
    assert not job.get("if") and not job.get("continue-on-error")
    steps = [step for step in job["steps"] if "run" in step]
    setup = next(
        step for step in job["steps"] if step.get("uses", "").startswith("actions/setup-node@")
    )
    assert setup["with"]["cache-dependency-path"] == "xc/frontend/package-lock.json"
    assert (ROOT / setup["with"]["cache-dependency-path"]).is_file()
    calls = tmp_path / "calls"
    # Keep every workflow command in the isolated probe, including dependency setup.
    # These are command-contract fixtures, not browser acceptance evidence. The
    # workflow's original inline checker still executes against each fixture.
    stub = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "calls = Path(os.environ['CALLS'])\n"
        "index = len(calls.read_text().splitlines()) if calls.exists() else 0\n"
        "entry = [str(Path.cwd().relative_to(os.environ['PROBE_ROOT'])), "
        "Path(sys.argv[0]).name, *sys.argv[1:]]\n"
        "entry = [arg.replace(os.environ['GITHUB_SHA'], '<source>').replace(os.environ['XCAGI_MOD_CANDIDATE_EVIDENCE_DIR'], '<evidence>') for arg in entry]\n"
        "with calls.open('a') as log: log.write(json.dumps(entry) + '\\n')\n"
        "if index == int(os.environ['FAIL_INDEX']): sys.exit(1)\n"
        "if Path(sys.argv[0]).name == 'uv' and 'tests/test_browser_mod_candidate_surfaces.py' in sys.argv:\n"
        "    root = Path(os.environ['XCAGI_MOD_CANDIDATE_EVIDENCE_DIR'])\n"
        "    defect = os.environ['EVIDENCE_DEFECT']\n"
        "    if defect != 'missing_xml':\n"
        "        skipped = '1' if defect == 'skipped' else '0'\n"
        "        xml = '<testsuites><testsuite name=\"' + os.environ['GITHUB_SHA'] + '\" failures=\"0\" errors=\"0\" skipped=\"' + skipped + '\">' + '<testcase/>' * 4 + '</testsuite></testsuites>'\n"
        "        (root / 'results.xml').write_text(xml)\n"
        "    for name in ('data-key-audit', 'coating', 'accessories-packaging', 'ecommerce-pending'):\n"
        "        if defect == 'missing_receipt' and name == 'coating': continue\n"
        "        if defect == 'missing_ecommerce_receipt' and name == 'ecommerce-pending': continue\n"
        "        (root / (name + '-native-browser-acceptance.json')).write_text(json.dumps({'source_sha': 'incorrect' if defect == 'wrong_source' else os.environ['GITHUB_SHA']}))\n"
        "    for n in range(7 if defect == 'missing_png' else 8): (root / (str(n) + '.png')).touch()\n"
    )
    for executable in ("npm", "node", "npx", "uv"):
        shim = tmp_path / executable
        shim.write_text(stub)
        shim.chmod(0o755)
    (tmp_path / "python").symlink_to(sys.executable)
    chrome = tmp_path / "google-chrome"
    chrome.write_text("#!/bin/sh\nexit 99\n")
    chrome.chmod(0o755)
    source_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    for step in steps:
        assert not step.get("if") and not step.get("continue-on-error")
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=ROOT / step["working-directory"],
            env={
                **os.environ,
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "CALLS": str(calls),
                "PROBE_ROOT": str(ROOT),
                "FAIL_INDEX": str(fail_index),
                "GITHUB_SHA": source_sha,
                "XCAGI_MOD_CANDIDATE_EVIDENCE_DIR": str(tmp_path / "evidence"),
                "EVIDENCE_DEFECT": defect,
            },
            capture_output=True,
        )
        if result.returncode:
            break
    got = [json.loads(line) for line in calls.read_text().splitlines()]
    if defect:
        assert result.returncode != 0
        assert got == WEB_COMMANDS[:3]
    elif fail_index >= 0:
        assert result.returncode != 0
        assert got == WEB_COMMANDS[: fail_index + 1]
    else:
        assert result.returncode == 0
        assert got == WEB_COMMANDS
    for folder, executable, *args in got:
        if executable == "npm" and args[0] == "run":
            assert args[1] in json.loads((ROOT / folder / "package.json").read_text())["scripts"]


@pytest.mark.parametrize("name", ["vitest", "frontend-smoke"])
@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", "", "unknown"])
def test_compatibility_contexts_follow_the_verified_gate(pipeline, name, result):
    job = pipeline[name]
    assert job["needs"] == "frontend-test"
    # Still run on upstream failure; a cancelled superseded workflow must release its slot.
    assert job["if"] == "${{ !cancelled() }}"
    assert job.get("name", name) == (
        "Vitest (173 文件 · jsdom)" if name == "vitest" else "frontend-smoke"
    )
    assert not job.get("continue-on-error", False)
    step = job["steps"][0]
    assert step["working-directory"] == "."
    assert step["env"]["FRONTEND_RESULT"] == "${{ needs.frontend-test.result }}"
    outcome = subprocess.run(
        ["bash", "-c", step["run"]],
        env={**os.environ, "FRONTEND_RESULT": result},
        capture_output=True,
    )
    assert (outcome.returncode == 0) == (result == "success")
    assert not any("npm" in item.get("run", "") for item in job["steps"])


def test_shared_quality_and_reports_preserve_unique_standalone_guards(pipeline):
    quality = pipeline["frontend-quality"]["steps"]
    assert any(step.get("run") == 'npx eslint src/ "tests/**/*.test.{js,ts}"' for step in quality)
    assert any(
        "count_frontend_coverage_stubs.py --check" in step.get("run", "") for step in quality
    )
    reports = [
        step
        for step in pipeline["frontend-test"]["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    junit = next(
        step for step in reports if step["with"]["name"] == "vitest-junit-${{ github.run_id }}"
    )
    assert junit["if"].startswith("always()")
    assert junit["with"]["path"] == "xc/frontend/test-results/junit.xml"
    shard_upload = pipeline["frontend-test-shard"]["steps"][-1]
    assert shard_upload["if"] == "always()"
    assert shard_upload["with"]["path"] == "xc/frontend/shard-evidence/"


def test_suite_and_mock_run_once_while_real_e2e_and_hygiene_remain(pipeline):
    assert not (ROOT / ".github/workflows/frontend-unit.yml").exists()
    smoke = yaml.safe_load((ROOT / "xc/.github/workflows/test.yml").read_text())["jobs"]
    assert "frontend-smoke" not in smoke
    assert "repo-hygiene" not in smoke
    smoke_steps = smoke["backend-smoke"]["steps"]
    assert (
        len([step for step in smoke_steps if step.get("uses", "").startswith("actions/checkout@")])
        == 1
    )
    hygiene_step = next(step for step in smoke_steps if "run" in step)
    assert hygiene_step["run"] == "bash scripts/ci/check_repo_hygiene.sh"
    assert smoke_steps[1] is hygiene_step
    assert "if" not in hygiene_step and not hygiene_step.get("continue-on-error", False)
    assert pipeline["frontend-smoke"]["steps"][-1]["run"] == hygiene_step["run"]
    owner = [
        step for step in pipeline["frontend-e2e"]["steps"] if "test:e2e:p0" in step.get("run", "")
    ]
    assert len(owner) == 1 and owner[0]["env"]["E2E_VITE_MOCK_API"] == "1"
    assert "npm run build:strict" in (ROOT / "xc/scripts/dev/e2e-full.sh").read_text()


@pytest.mark.parametrize(
    "filename",
    [
        "app/.env",
        "app/secret.yaml",
        "frontend/node_modules/pkg/index.js",
        "app/vector_data/cache.sqlite",
    ],
)
def test_shared_hygiene_still_rejects_tracked_private_or_generated_files(tmp_path, filename):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / filename
    path.parent.mkdir(parents=True)
    path.write_text("test fixture")
    subprocess.run(["git", "add", "--", filename], cwd=tmp_path, check=True)
    result = subprocess.run(["bash", str(HYGIENE)], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert f"Tracked path that must stay out of Git: {filename}" in result.stderr.splitlines()


def test_shared_hygiene_accepts_example_config_but_not_unknown_git_state(tmp_path):
    unknown = subprocess.run(["bash", str(HYGIENE)], cwd=tmp_path, capture_output=True)
    assert unknown.returncode != 0
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for filename in (
        ".env.example",
        "frontend/.env.example",
        "app/main.py",
    ):
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test fixture")
        subprocess.run(["git", "add", "--", filename], cwd=tmp_path, check=True)
    assert subprocess.run(["bash", str(HYGIENE)], cwd=tmp_path, capture_output=True).returncode == 0
