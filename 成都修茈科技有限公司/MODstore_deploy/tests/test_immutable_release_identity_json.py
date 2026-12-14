from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "scripts/immutable_release_runtime.sh"
HEALTH = {
    "ok": True,
    "deploy_tier": "production",
    "git_sha": "a",
    "release_id": "xcagi-1-a",
    "artifact_sha256": "digest",
}
PAYMENT = {"git-sha": "a", "release-id": "a", "artifact-sha256": "digest"}


def duplicate_first(data, key):
    return "{" + json.dumps(key) + ':"conflict",' + json.dumps(data)[1:]


@pytest.mark.parametrize(
    "kind,payload,accepted",
    [("health", json.dumps(HEALTH), True), ("payment", json.dumps({"xcmax": PAYMENT}), True)]
    + [("health", duplicate_first(HEALTH, key), False) for key in HEALTH]
    + [
        ("payment", '{"xcmax":{},"xcmax":' + json.dumps(PAYMENT) + "}", False),
        *[
            ("payment", '{"xcmax":' + duplicate_first(PAYMENT, key) + "}", False)
            for key in PAYMENT
        ],
    ]
    + [
        (kind, payload, False)
        for kind in ("health", "payment")
        for payload in ("[]", "null", "{")
    ]
    + [
        ("health", json.dumps({**HEALTH, "git_sha": "wrong"}), False),
        ("payment", json.dumps({"xcmax": {**PAYMENT, "git-sha": "wrong"}}), False),
    ],
)
def test_release_identity_rejects_ambiguous_json(kind, payload, accepted):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/actuator/info"
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    """source "$1"
PRODUCT_VERSION=1
PUBLIC_HEALTH_URL="$2"
curl() {
    local -a args=("$@")
    if [[ "${args[-1]}" == http://127.0.0.1:8080/actuator/info ]]; then
        args[-1]="$IDENTITY_TEST_URL"
    fi
    command curl "${args[@]}"
}
if [[ "$3" == health ]]; then
    verify_health_identity "$2" a digest
else
    verify_payment_identity a digest
fi""",
                    "identity-test",
                    str(RUNTIME),
                    url,
                    kind,
                ],
                env={**os.environ, "IDENTITY_TEST_URL": url},
                capture_output=True,
                text=True,
                timeout=15,
            )
        finally:
            server.shutdown()
            worker.join(timeout=5)
    assert (result.returncode == 0) is accepted, result.stderr
    assert requests == ["/actuator/info"]
