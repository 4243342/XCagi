"""Candidate signing must reach both notarization gates before publishing receipts."""

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
KEY = "APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64"
KEY_ID = "APP_STORE_CONNECT_API_KEY_ID"
ISSUER = "APP_STORE_CONNECT_API_ISSUER_ID"


@pytest.mark.parametrize("arch", ["arm64", "x64"])
def test_candidate_submits_both_artifacts_and_independently_verifies_the_stapled_dmg(
    arch, tmp_path
):
    workflow = yaml.safe_load(
        (ROOT.parent / ".github/workflows/build-all-packages.yml").read_text()
    )
    release = yaml.safe_load((ROOT / ".github/workflows/release-desktop.yml").read_text())
    jobs = workflow["jobs"]
    steps = jobs[f"desktop-macos-{arch}"]["steps"]
    build = next(step for step in steps if step.get("name") == "Build signed macOS installer")
    dmg = next(
        step
        for step in steps
        if step.get("name") == "Verify the notarized DMG and embedded application"
    )
    reference = next(
        job["env"]
        for job in release["jobs"].values()
        if any(
            step.get("name") == "Build macOS enterprise installer" for step in job.get("steps", [])
        )
    )
    for key in (KEY_ID, ISSUER, KEY):
        assert build["env"][key] == reference[key] == "${{ secrets." + key + " }}"
    assert [step for step in steps if KEY in step.get("env", {})] == [build]
    assert "build-installer.sh" in build["run"]
    assert 'verify-macos-release-dmg.sh "$dmg" "$v" "$GITHUB_SHA" "${CSC_NAME:?' in dmg["run"]
    assert "refresh-macos-dmg-blockmap.cjs" in dmg["run"]
    receipt = next(
        step for step in steps if step.get("name") == "Record the finalized macOS candidate"
    )
    upload = next(
        step for step in steps if step.get("with", {}).get("name") == f"xcagi-desktop-macos-{arch}"
    )
    assert steps.index(build) < steps.index(dmg) < steps.index(receipt) < steps.index(upload)
    # Public candidates remain success-gated; only sanitized state is uploaded always.
    assert upload.get("if", "success()") == "success()"
    state_upload = next(
        step for step in steps if step.get("name") == "Preserve original Apple submission state"
    )
    assert state_upload["if"] == "always()"
    assert state_upload["with"]["path"].endswith(f"/mac-{arch}-notarization.json")
    assert not build.get("continue-on-error") and not dmg.get("continue-on-error")
    # Missing configuration must fail before starting security, npm or a package build.
    for missing in (KEY_ID, ISSUER, KEY):
        env = {name: "synthetic" for name in (KEY_ID, ISSUER, KEY) if name != missing}
        run = subprocess.run(
            [shutil.which("bash"), "-c", build["run"]],
            cwd=tmp_path,
            env={**env, "PATH": ""},
            capture_output=True,
            text=True,
        )
        assert run.returncode and missing in run.stderr, run.stderr

    # A runner without the imported identity stops before the installer starts.
    # It must leave no signing credential behind for dependency subprocesses.
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    security = tools_dir / "security"
    security.write_text("#!/bin/sh\nexit 1\n")
    security.chmod(0o700)
    private_temp = tmp_path / "runner"
    private_temp.mkdir()
    env = {
        **os.environ,
        "RUNNER_TEMP": str(private_temp),
        "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
        KEY: base64.b64encode(b"synthetic-only").decode(),
        KEY_ID: "synthetic-id",
        ISSUER: "synthetic-issuer",
    }
    result = subprocess.run(
        ["bash", "-c", build["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert not list(private_temp.rglob("*.p8"))


def test_installer_preparation_does_not_inherit_the_apple_private_key(tmp_path):
    git = tmp_path / "git"
    observed = tmp_path / "presence"
    git.write_text(
        "#!/bin/sh\n"
        'printf "%s" "${APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64+present}" > "$OBSERVED"\n'
        "exit 43\n"
    )
    git.chmod(0o700)
    # Stop at the first repository check, before downloads, signing or filesystem changes.
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/package/build-installer.sh")],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "HOME": str(tmp_path),
            "OBSERVED": str(observed),
            KEY: "synthetic-private-key",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 43, result.stderr
    assert observed.read_text() == ""


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "missing"])
def test_app_hook_uses_private_ephemeral_key_and_propagates_result(tmp_path, outcome):
    hook = tmp_path / "notarize.cjs"
    shutil.copyfile(ROOT / "desktop/build/notarize.cjs", hook)
    shutil.copyfile(
        ROOT / "desktop/build/notary-submission.cjs", tmp_path / "notary-submission.cjs"
    )
    client = tmp_path / "node_modules/@electron/notarize"
    client.mkdir(parents=True)
    (client / "package.json").write_text('{"type":"module","exports":"./index.js"}')
    (client / "index.js").write_text("""
import assert from 'node:assert/strict'
import fs from 'node:fs'
export async function notarize(options) {
  assert.equal(options.appleApiKeyId, 'FIXTURE')
  assert.equal(options.appleApiIssuer, 'synthetic-issuer')
  assert.equal(options.appPath, '/synthetic/Fixture.app')
  assert.equal(fs.statSync(options.appleApiKey).mode & 0o777, 0o600)
  assert.equal(fs.readFileSync(options.appleApiKey, 'utf8'), 'synthetic-only')
  fs.writeFileSync(process.env.VISITED, options.appleApiKey)
  if (process.env.OUTCOME === 'rejected') throw Error('synthetic provider rejection')
}
""")
    visited = tmp_path / "visited"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "CI": "1",
        "OUTCOME": outcome,
        "VISITED": str(visited),
        "XCAGI_PRODUCT_VERSION": "1.0.1.4",
        "XCAGI_NOTARY_STATE_FILE": str(tmp_path / "notary.json"),
        KEY_ID: "FIXTURE",
        ISSUER: "synthetic-issuer",
    }
    if outcome != "missing":
        env[KEY] = base64.b64encode(b"synthetic-only").decode()
    run = subprocess.run(
        [
            "node",
            "-e",
            "require('./notarize.cjs').default({electronPlatformName:'darwin',"
            "appOutDir:'/synthetic',packager:{appInfo:{productFilename:'Fixture',version:'1.0.1'}}})",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert (run.returncode == 0) == (outcome == "accepted"), run.stderr
    assert visited.exists() == (outcome != "missing")
    if visited.exists():
        assert not Path(visited.read_text()).exists()
        receipt = json.loads((tmp_path / "notary.json").read_text())
        assert receipt["product_version"] == "1.0.1.4"
    assert not list(tmp_path.rglob("*.p8"))
    assert "synthetic-only" not in run.stdout + run.stderr
    if outcome == "missing":
        assert "CI build requires Apple notarization" in run.stderr
    if outcome == "rejected":
        assert "outcome unknown" in run.stderr
        assert "synthetic provider rejection" not in run.stderr


@pytest.mark.parametrize(
    "outcome",
    ["accepted", "invalid", "missing-key", "bad-encoding", "staple-failed", "validate-failed"],
)
def test_dmg_key_is_private_to_submission_and_ticket_is_required(tmp_path, outcome):
    import sys

    package = tmp_path / "src/scripts/package"
    package.mkdir(parents=True)
    for name in ("create-mac-dmg.sh", "staple-macos-dmg.py"):
        shutil.copyfile(ROOT / "scripts/package" / name, package / name)
    commands = tmp_path / "bin"
    commands.mkdir()
    tool = commands / "fixture-tool"
    tool.write_text(
        "#!"
        + sys.executable
        + "\n"
        + """
import json, os, pathlib, shutil, stat, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
assert "APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64" not in os.environ
root = pathlib.Path(os.environ["TEST_ROOT"])
dmg = root / "candidate.dmg"
outcome = os.environ["OUTCOME"]
with (root / "commands").open("a") as stream:
    print(name, *args[:2] if name == "xcrun" else args[:1], file=stream)
if name == "uname":
    print("Darwin")
elif name == "security":
    print('1) ABCD "Developer ID Application: Synthetic (TESTTEAM)"')
elif name == "ditto":
    shutil.copytree(args[-2], args[-1])
elif name == "hdiutil" and args[0] == "create":
    staging = pathlib.Path(args[args.index("-srcfolder") + 1])
    assert not list(staging.rglob("*.p8"))
    dmg.write_bytes(b"fixture DMG")
elif name == "xcrun":
    if args[:2] == ["notarytool", "submit"]:
        key = pathlib.Path(args[args.index("--key") + 1])
        assert pathlib.Path(args[2]) == dmg and dmg.read_bytes() == b"fixture DMG"
        assert key.read_bytes() == b"synthetic-only"
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
        assert args[args.index("--key-id") + 1] == "TESTKEY"
        assert args[args.index("--issuer") + 1] == "synthetic-issuer"
        assert "--wait" in args and args[args.index("--timeout") + 1] == "60m"
        print(json.dumps({"id":"fixture-job", "status":"Invalid" if outcome == "invalid" else "Accepted"}))
    elif args[:2] in (["stapler", "staple"], ["stapler", "validate"]):
        assert pathlib.Path(args[2]) == dmg
        if outcome == args[1] + "-failed":
            sys.exit(65)
    else:
        raise AssertionError("unexpected Apple tool operation")
"""
    )
    tool.chmod(0o700)
    for name in ("uname", "security", "ditto", "hdiutil", "xcrun", "xattr"):
        (commands / name).symlink_to(tool)
    (package / "codesign-retry-bin").mkdir()
    (package / "codesign-retry-bin/codesign").symlink_to(tool)
    app = tmp_path / "Fixture.app"
    app.mkdir()
    dmg = tmp_path / "candidate.dmg"
    env = {
        "PATH": str(commands) + os.pathsep + os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "TEST_ROOT": str(tmp_path),
        "OUTCOME": outcome,
        "CI": "1",
        KEY_ID: "TESTKEY",
        ISSUER: "synthetic-issuer",
    }
    if outcome != "missing-key":
        env[KEY] = (
            "invalid!"
            if outcome == "bad-encoding"
            else base64.b64encode(b"synthetic-only").decode()
        )
    proc = subprocess.run(
        ["bash", str(package / "create-mac-dmg.sh"), str(app), str(dmg)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert (proc.returncode == 0) == (outcome == "accepted"), proc.stderr
    calls = (tmp_path / "commands").read_text()
    assert calls.count("xcrun notarytool submit") == (
        outcome not in {"missing-key", "bad-encoding"}
    )
    assert ("xcrun stapler staple" in calls) == (
        outcome in {"accepted", "staple-failed", "validate-failed"}
    )
    assert ("hdiutil verify" in calls) == (outcome == "accepted")
    assert not list(tmp_path.rglob("*.p8"))
    assert "synthetic-only" not in proc.stdout + proc.stderr


@pytest.mark.parametrize("foreign", ["dmg", "app", "neither"])
def test_independent_verifier_requires_the_imported_signer_on_both_files(tmp_path, foreign):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "codesign": """
if [[ "$1" == "-dv" ]]; then
  signer=Expected
  file="${!#}"
  if [[ "$file" == *.app && "$FOREIGN" == app || "$file" == *.dmg && "$FOREIGN" == dmg ]]; then signer=Other; fi
  echo "Authority=Developer ID Application: ${signer} (FIXTURE)" >&2
fi
""",
        "hdiutil": """
if [[ "$1" == attach ]]; then
  mount="${!#}"
  while [[ "$1" != "-mountpoint" ]]; do shift; done
  mkdir -p "$2/XCAGI.app/Contents/Resources"
  cp "$TEST_ROOT/build-info.json" "$2/XCAGI.app/Contents/Resources/build-info.json"
  mkdir -p "$2/XCAGI.app/Contents/Resources/backend"
  printf '#!/bin/sh\\nexit 0\\n' > "$2/XCAGI.app/Contents/Resources/backend/xcagi-backend"
  chmod 700 "$2/XCAGI.app/Contents/Resources/backend/xcagi-backend"
elif [[ "$1" == detach ]]; then
  rm -rf "$2/XCAGI.app"
fi
""",
        "spctl": 'echo gatekeeper >> "$TEST_ROOT/validation"\n',
        "xcrun": 'test "$1 $2" = "stapler validate" && echo ticket >> "$TEST_ROOT/validation"\n',
    }.items():
        command = bindir / name
        command.write_text("#!/bin/bash\nset -eu\n" + body)
        command.chmod(0o700)
    dmg = tmp_path / "fixture.dmg"
    dmg.write_bytes(b"fixture-only")
    sha = "a" * 40
    (tmp_path / "build-info.json").write_text('{"version":"1.0.0.9","gitSha":"' + sha + '"}')
    run = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/package/verify-macos-release-dmg.sh"),
            str(dmg),
            "1.0.0.9",
            sha,
            "Expected (FIXTURE)",
        ],
        env={
            **os.environ,
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "FOREIGN": foreign,
            "TEST_ROOT": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert (run.returncode == 0) == (foreign == "neither"), run.stderr
    if foreign == "neither":
        assert (tmp_path / "validation").read_text().splitlines() == ["ticket", "gatekeeper"] * 2
    else:
        assert "Signing authority does not match" in run.stderr


def test_installer_exports_the_verified_product_version_before_notarization():
    script = (ROOT / "scripts/package/build-installer.sh").read_text()
    checked = script.index("installer version must match the checked-out VERSION.md")
    bound = script.index('export XCAGI_PRODUCT_VERSION="${VERSION}"')
    package = script.index("./node_modules/.bin/electron-builder")
    assert checked < bound < package
