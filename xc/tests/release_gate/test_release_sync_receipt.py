"""Exercise the component lock and receipt check without connecting to a DR host."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = [
    ROOT / "ops/dr/xcmax_release_sync.sh",
    ROOT / "xc/scripts/deploy/xcmax-release-sync.sh",
]


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("component", ["fhd", "modstore"])
@pytest.mark.parametrize("outcome", ["busy", "published", "different"])
def test_concurrent_sync_waits_for_the_matching_receipt(tmp_path, script, component, outcome):
    # Use the actual lock-to-receipt block. The mock owner can publish while we wait.
    source = script.read_text(encoding="utf-8")
    block = source[source.index('exec 9>"$LOCK"') : source.index('staging="$SPOOL/')]
    shell = """
set -euo pipefail
STATE="$1"
COMPONENT="$2"
OUTCOME="$3"
SHA=target
TRANSFER_WAIT_SECONDS=17
LOCK="$STATE/lock"
LOG="$STATE/log"
fail() { exit "$1"; }
flock() {
    [[ "$*" == "-w 17 9" ]] || return 1
    [[ "$OUTCOME" != busy ]] || return 1
    if [[ "$OUTCOME" == published ]]; then
        echo "$SHA" >"$STATE/release_sync_${COMPONENT}_sha"
    else
        echo other >"$STATE/release_sync_${COMPONENT}_sha"
    fi
}
"""
    result = subprocess.run(
        ["bash", "-c", shell + block + "\nexit 42\n", "sync", str(tmp_path), component, outcome],
        text=True,
        capture_output=True,
        timeout=5,
    )
    # 42 reaches the normal staging path. Only an identical receipt can return 0.
    assert result.returncode == {"busy": 75, "published": 0, "different": 42}[outcome], result.stderr
