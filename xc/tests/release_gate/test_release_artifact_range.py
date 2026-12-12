"""Exercise the publisher's range worker over loopback with synthetic archive bytes."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

XC = Path(__file__).resolve().parents[2]
WORKER = XC / "scripts/package/download_release_range.py"
WORKFLOW = XC.parent / ".github/workflows/publish-release.yml"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="macOS/Linux release relay")


@pytest.fixture
def origin():
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        info = tarfile.TarInfo("candidate.txt")
        info.size = 13
        archive.addfile(info, io.BytesIO(b"release bytes"))
        padding = tarfile.TarInfo("padding.bin")
        padding.size = 4 * 1024 * 1024
        archive.addfile(padding, io.BytesIO(bytes(padding.size)))
    content = raw.getvalue()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            mode = self.path.split("/")[1]
            if self.path.endswith("/zip"):
                self.send_response(302)
                self.send_header("Location", f"/{mode}/body")
                self.end_headers()
                return
            requests.append(self.headers.get("Range"))
            if mode == "retry" and len(requests) == 1:
                self.send_error(503)
                return
            start, end = map(int, requests[-1].removeprefix("bytes=").split("-"))
            body = content[start : end + 1]
            self.send_response(200 if mode in {"whole", "ignored"} else 206)
            if mode == "ignored":
                body = content
            elif mode != "whole":
                span = f"bytes {start}-{end}/{len(content)}"
                if mode == "wrong":
                    span = f"bytes {start + 1}-{end + 1}/{len(content)}"
                self.send_header("Content-Range", span)
                if mode == "duplicate":
                    self.send_header("Content-Range", span)
            if mode == "short":
                body = body[:-1]
            elif mode == "oversize":
                body += b"x" * 8192
            elif mode == "corrupt":
                body = bytes([body[0] ^ 1]) + body[1:]
            # Omitting length exercises the hard cap with an unknown HTTP body size.
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", content, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize(
    "mode", ["valid", "whole", "ignored", "wrong", "short", "oversize", "duplicate", "retry"]
)
def test_ranged_response_or_bounded_whole_archive(tmp_path, origin, mode):
    url, content, requests = origin
    end = len(content) - 1 if mode == "whole" else 511
    proc = subprocess.run(
        [sys.executable, str(WORKER), "0", str(end), "0"],
        capture_output=True,
        timeout=12,
        env={
            **os.environ,
            "RANGE_URL": f"{url}/{mode}/zip",
            "RANGE_TOKEN": "fixture",
            "RANGE_SIZE": str(len(content)),
            "RANGE_PARTS": str(tmp_path),
            "no_proxy": "127.0.0.1",
        },
    )
    assert requests == [f"bytes=0-{end}"] * (2 if mode == "retry" else 1)
    if mode in {"valid", "whole", "retry"}:
        assert proc.returncode == 0, proc.stderr
        assert (tmp_path / "part0000").read_bytes() == content[: end + 1]
    else:
        assert proc.returncode == 255
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["valid", "corrupt"])
def test_original_workflow_digest_precedes_extraction(tmp_path, origin, mode):
    url, content, requests = origin
    (tmp_path / "xc").symlink_to(XC, target_is_directory=True)
    (tmp_path / "build-artifacts.json").write_text(
        json.dumps(
            [
                {
                    "id": 17,
                    "size_in_bytes": len(content),
                    "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                }
            ]
        )
    )
    code = WORKFLOW.read_text().split("          fetch() {", 1)[1].split('          fetch "', 1)[0]
    # GitHub removes the YAML scalar indentation before bash sees the here-doc.
    function = textwrap.dedent("          fetch() {" + code)
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + function + "\nfetch 17 artifacts/test"],
        cwd=tmp_path,
        capture_output=True,
        timeout=12,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_API_URL": f"{url}/{mode}",
            "GITHUB_REPOSITORY": "test/example",
            "GH_TOKEN": "fixture",
            "no_proxy": "127.0.0.1",
        },
    )
    assert sorted(requests) == ["bytes=0-4194303", f"bytes=4194304-{len(content) - 1}"]
    unpacked = tmp_path / "artifacts/test/candidate.txt"
    if mode == "valid":
        assert result.returncode == 0, result.stderr
        assert unpacked.read_bytes() == b"release bytes"
    else:
        assert result.returncode != 0
        assert b"digest" in result.stdout and not unpacked.exists()
