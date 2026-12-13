"""Admit only signed, public-safe release summaries from the private evidence owner."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "security"))
from security_release_gate import REQUIRED_SCANNERS, evaluate
from verify_security_scan_pair import _scan_window


def unpack(envelope: str, key: str, sha: str, output: Path) -> None:
    if not key or not envelope:
        raise ValueError("signed clearance unavailable")
    signed = json.loads(envelope)
    data = base64.b64decode(signed["payload"], validate=True)
    signature = base64.b64decode(signed["signature"], validate=True)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "issuer.pem").write_text(key)
        (root / "signature").write_bytes(signature)
        subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", "issuer.pem", "-signature", "signature"],
            input=data,
            cwd=root,
            check=True,
            capture_output=True,
            timeout=10,
        )
    payload = json.loads(data)
    if (
        payload["repository"] != "xcagi/XCagi"
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or set(payload["reports"]) != set(REQUIRED_SCANNERS)
    ):
        raise ValueError("release identity mismatch")
    output.mkdir(mode=0o700)
    for name in REQUIRED_SCANNERS:
        report = payload["reports"][name]
        if report["release_sha"] != sha or report["source_sha"] != sha:
            raise ValueError("different source")
        # No names, paths, IDs, diagnostic text or raw reports in public artifacts.
        summary = {key: report[key] for key in ("release_sha", "source_sha", "available")}
        stamp = datetime.fromisoformat(report["scanned_at"])
        if stamp.tzinfo is None or not isinstance(report["findings"], list):
            raise ValueError("invalid report")
        summary["scanned_at"] = stamp.astimezone(UTC).isoformat()
        summary["findings"] = []
        for number, item in enumerate(report["findings"], 1):
            if not isinstance(item["id"], str) or not item["id"].strip():
                raise ValueError("invalid finding")
            finding = {k: item[k] for k in ("severity", "status", "secret", "applicable")}
            if finding["severity"] not in ("critical", "high", "medium", "low", "unknown"):
                raise ValueError("invalid severity")
            if finding["status"] not in ("open", "active", "closed"):
                raise ValueError("invalid status")
            summary["findings"].append(dict(finding, id=str(number)))
        (output / f"{name}.json").write_text(json.dumps(summary))
    _scan_window(output)
    if not evaluate(output, release_sha=sha)["passed"]:
        raise ValueError("clearance refused")


if __name__ == "__main__":
    try:
        unpack(
            os.environ.pop("SIGNED_REPORTS"),
            os.environ.pop("EVIDENCE_PUBLIC_KEY"),
            os.environ["GITHUB_SHA"],
            Path(os.environ["RUNNER_TEMP"]) / "clearance",
        )
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        subprocess.SubprocessError,
    ):
        raise SystemExit("Missing, invalid or blocked signed release reports") from None
