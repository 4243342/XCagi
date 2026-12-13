"""Offline dispatch and signed-evidence contract tests using disposable fixtures."""

import base64
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from scripts.ci.import_release_clearance import REQUIRED_SCANNERS, unpack

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"


def test_ci_receipt_requires_all_three_suites(tmp_path):
    doc = yaml.load((WORKFLOWS / "fhd-ci-cd.yml").read_text(), Loader=yaml.BaseLoader)
    job = doc["jobs"]["receipt"]
    assert doc["run-name"] == "CI/CD ${{ github.sha }}"
    assert set(job["needs"]) == {"engineering", "store", "agent"}
    for name in job["needs"]:
        source = ROOT / doc["jobs"][name]["uses"]
        assert "workflow_call" in yaml.load(source.read_text(), Loader=yaml.BaseLoader)["on"]
    for status in ("skipped", "failure", "cancelled", "success"):
        results = {k: {"result": "success"} for k in job["needs"]}
        results["store"]["result"] = status
        result = subprocess.run(
            ["bash", "-c", job["steps"][0]["run"]],
            cwd=tmp_path,
            env=dict(
                os.environ,
                RESULTS=json.dumps(results),
                GITHUB_SHA="a" * 40,
                GITHUB_RUN_ATTEMPT="2",
                GITHUB_RUN_ID="91",
            ),
            check=False,
        )
        path = tmp_path / "business-contract-evidence.json"
        assert path.exists() == (result.returncode == 0) == (status == "success")
    assert json.loads(path.read_text())["run_attempt"] == "2"


def test_signed_private_reports_require_full_fresh_and_public_safe_data(tmp_path):
    issuer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = (
        issuer.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    sha = "a" * 40
    now = datetime.now(UTC)
    report = {
        "source_sha": sha,
        "release_sha": sha,
        "available": True,
        "scanned_at": now.isoformat(),
        "findings": [
            {
                "id": "private-name",
                "severity": "low",
                "status": "open",
                "secret": False,
                "applicable": True,
            }
        ],
    }
    reports = dict.fromkeys(REQUIRED_SCANNERS, report)

    def signed():
        raw = json.dumps({"repository": "xcagi/XCagi", "reports": reports}).encode()
        signature = issuer.sign(raw, padding.PKCS1v15(), hashes.SHA256())
        return json.dumps(
            {
                "payload": base64.b64encode(raw).decode(),
                "signature": base64.b64encode(signature).decode(),
            }
        )

    output = tmp_path / "public"
    unpack(signed(), pem, sha, output)
    assert len(list(output.iterdir())) == len(REQUIRED_SCANNERS)
    assert all("private-name" not in path.read_text() for path in output.iterdir())
    with pytest.raises(subprocess.CalledProcessError):
        unpack(json.dumps(dict(json.loads(signed()), payload="e30=")), pem, sha, tmp_path / "bad")
    with pytest.raises(ValueError):
        unpack(signed(), pem, "b" * 40, tmp_path / "wrong")
    report["findings"][0]["severity"] = "high"
    with pytest.raises(ValueError):
        unpack(signed(), pem, sha, tmp_path / "blocked")
    report["scanned_at"] = (now - timedelta(days=2)).isoformat()
    report["findings"][0]["severity"] = "low"
    with pytest.raises(ValueError):
        unpack(signed(), pem, sha, tmp_path / "old")
    reports.pop(REQUIRED_SCANNERS[0])
    with pytest.raises(ValueError):
        unpack(signed(), pem, sha, tmp_path / "partial")
