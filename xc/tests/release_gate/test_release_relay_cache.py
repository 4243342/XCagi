"""Run the publisher's artifact fetch step against local ZIP ranges."""

import hashlib
import json
import os
import re
import subprocess
import textwrap
import zipfile
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/publish-release.yml"


@pytest.mark.parametrize(
    "state",
    [
        "cold",
        "shadowed",
        "hit",
        "corrupt",
        "bad-download",
        "no-space",
        "bad-inventory",
        "low-cache",
        "compressed-hit",
    ],
)
def test_artifact_fetch_uses_verified_per_user_cache(tmp_path, state):
    source = tmp_path / "archive.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("installer.txt", "test artifact")
        if state == "compressed-hit":
            archive.writestr("large.exe", bytes(32768), compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr("win-unpacked/resources/archive.bin", "not shipped")
        archive.writestr("alternate.zip", "not shipped")
        for name in (
            "Setup.exe",
            "Setup.exe.blockmap",
            "latest.yml",
            "windows-signing-receipt.json",
        ):
            archive.writestr(name, "kept")
    content = source.read_bytes()
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    step = WORKFLOW.read_text().split("      - name: Download accepted artifacts in parallel\n", 1)[
        1
    ]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    ids = {}

    def artifact_id(match):
        return str(ids.setdefault(match.group(1), len(ids) + 101))

    script = re.sub(r"\$\{\{ steps\.identity\.outputs\.(\w+) \}\}", artifact_id, script)
    target = ids["windows"]
    (tmp_path / "build-artifacts.json").write_text(
        json.dumps(
            [{"id": key, "size_in_bytes": len(content), "digest": digest} for key in ids.values()]
        )
    )
    if state == "bad-inventory":
        (tmp_path / "build-artifacts.json").write_text('[{"id": null}]')
    home = tmp_path / "runner home"
    cache = home / ".xcagi-relay-cache"
    cache.mkdir(parents=True)
    for key in ids.values():
        if key != target or state in ("hit", "compressed-hit"):
            (cache / f"{key}.zip").write_bytes(content)
    if state == "corrupt":
        (cache / f"{target}.zip").write_bytes(b"invalid old cache")
    if state == "bad-download":
        source.write_bytes(bytes(len(content)))
    stale = cache / "19.zip"
    stale.write_bytes(b"stale")
    unrelated_zip = cache / "other.zip"
    unrelated_zip.write_bytes(b"unrelated")
    link = cache / "20.zip"
    link.symlink_to(unrelated_zip)
    outer = tmp_path / "unrelated cache"
    outer.mkdir()
    unrelated = outer / f"{target}.zip"
    unrelated.write_bytes(b"unrelated cached data")

    tools = tmp_path / "tools"
    tools.mkdir()
    curl = tools / "curl"
    curl.write_text("#!/bin/sh\nexit 1\n")  # No forward proxy or external network in this test.
    curl.chmod(0o755)
    tar = tools / "tar"
    # macOS tar accepts ZIP. Use the same ZIP extraction on GNU tar hosts.
    tar.write_text(
        textwrap.dedent("""\
            #!/usr/bin/env python3
            import fnmatch, sys, zipfile
            exclusions = [arg.split("=", 1)[1] for arg in sys.argv[5:]]
            with zipfile.ZipFile(sys.argv[2]) as archive:
                for name in archive.namelist():
                    if not any(fnmatch.fnmatch(part, rule) for part in name.split("/") for rule in exclusions):
                        archive.extract(name, sys.argv[4])
        """)
    )
    tar.chmod(0o755)
    helper = tmp_path / "xc/scripts/package/download_release_range.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        textwrap.dedent("""\
        import os, sys
        from pathlib import Path
        assert not (Path.home() / ".xcagi-relay-cache" / "19.zip").exists()
        start, end, index = map(int, sys.argv[1:])
        part = Path(os.environ["RANGE_PARTS"]) / f"part{index:04d}"
        part.write_bytes(Path("archive.zip").read_bytes()[start:end + 1])
        with open("requests", "a") as log:
            print(os.environ["RANGE_URL"].split("/")[-2], file=log)
    """)
    )
    env = {
        "PATH": f"{tools}:{os.environ['PATH']}",
        "HOME": str(home),
        "GITHUB_API_URL": "https://example.invalid",
        "GITHUB_REPOSITORY": "local/test",
        "GH_TOKEN": "unused",
        "RUNNER_TEMP": str(tmp_path),
    }
    if state == "shadowed":
        env["cache_dir"] = str(outer)
    if state == "compressed-hit":
        # The ZIP fits, but extracting the executable would consume the log reserve.
        free = 512 * 1024 * 1024 + len(content) + 1
        script = script.replace("free_bytes() {", f"free_bytes() {{ echo {free}; return 0;")
    if state in ("no-space", "low-cache"):
        free = 0 if state == "no-space" else 1024 * 1024 * 1024
        script = script.replace("free_bytes() {", f"free_bytes() {{ echo {free}; return 0;")
        # Exercise the low-disk eviction path with a small fixture.
        script = script.replace("size >= 128 * 1024 * 1024", "size >= 1")
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    requests = tmp_path / "requests"
    requested = requests.read_text().splitlines() if requests.exists() else []
    assert link.is_symlink() and unrelated_zip.read_bytes() == b"unrelated"
    if state == "compressed-hit":
        assert result.returncode != 0 and not requested
        assert "Insufficient relay space to extract" in result.stdout
        assert not (tmp_path / "artifacts/windows/large.exe").exists()
        assert (cache / f"{target}.zip").read_bytes() == content
        return
    if state in ("bad-inventory", "no-space"):
        assert result.returncode != 0 and not requested
        assert stale.exists() == (state == "bad-inventory")
        if state == "no-space":
            assert "Insufficient relay space" in result.stdout
        return
    assert requested == ([] if state == "hit" else [str(target)]), result.stderr
    assert unrelated.read_bytes() == b"unrelated cached data"
    accepted = cache / f"{target}.zip"
    installed = tmp_path / "artifacts/windows/installer.txt"
    if state == "bad-download":
        assert result.returncode != 0
        assert "does not match" in result.stdout
        assert not accepted.exists() and not installed.exists()
    else:
        assert result.returncode == 0, result.stderr
        if state == "low-cache":
            assert not accepted.exists()
        else:
            assert accepted.read_bytes() == content
        assert not (installed.parent / "win-unpacked").exists()
        assert not (installed.parent / "alternate.zip").exists()
        for name in (
            "Setup.exe",
            "Setup.exe.blockmap",
            "latest.yml",
            "windows-signing-receipt.json",
        ):
            assert (installed.parent / name).read_text() == "kept"
        assert (tmp_path / "artifacts/macos-x64/alternate.zip").exists()
        assert installed.read_text() == "test artifact"
        assert not stale.exists()
