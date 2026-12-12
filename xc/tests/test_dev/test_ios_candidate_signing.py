import datetime as dt
import hashlib
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.release.ios_candidate_signer import BUNDLE_ID, select_signer, verify_embedded_profile


NOW = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
CERT = b"synthetic signing identity"
IDENTITIES = f'1) {hashlib.sha1(CERT, usedforsecurity=False).hexdigest().upper()} "Apple Distribution: Example (TEAM)"'


def existing_profile():
    return {
        "UUID": "aadf90eb-8d24-42a7-8941-410decbe6ad6",
        "Name": "Existing offline distribution",
        "TeamIdentifier": ["TEAM"],
        "ApplicationIdentifierPrefix": ["PREFIX"],
        "Entitlements": {
            "application-identifier": f"PREFIX.{BUNDLE_ID}",
            "com.apple.developer.team-identifier": "TEAM",
            "get-task-allow": False,
        },
        "DeveloperCertificates": [CERT],
        "ExpirationDate": dt.datetime(2027, 1, 1),
    }


def test_existing_distribution_identity_matches_exact_profile():
    signer = select_signer(existing_profile(), IDENTITIES, "TEAM", NOW)
    assert signer["IOS_PROFILE_UUID"] == existing_profile()["UUID"].upper()
    assert signer["IOS_PROFILE_NAME"] == existing_profile()["Name"]
    assert signer["IOS_CERTIFICATE_NAME"] == "Apple Distribution: Example (TEAM)"


@pytest.mark.parametrize(
    "change",
    [
        {"IsXcodeManaged": True},
        {"Name": f"iOS Team Store Provisioning Profile: {BUNDLE_ID}"},
        {"ExpirationDate": NOW.replace(tzinfo=None)},
        {"TeamIdentifier": ["ANOTHER"]},
        {
            "Entitlements": {
                "com.apple.developer.team-identifier": "TEAM",
                "application-identifier": "PREFIX.other",
            }
        },
        {"DeveloperCertificates": [b"other certificate"]},
        {"ProvisionedDevices": ["example"]},
        {"ProvisionsAllDevices": True},
        {"Name": "invalid\nIOS_PROFILE_NAME=other"},
    ],
)
def test_incompatible_signing_asset_prevents_build(change):
    with pytest.raises(ValueError):
        select_signer({**existing_profile(), **change}, IDENTITIES, "TEAM", NOW)


def test_embedded_profile_respects_selected_mode_and_validates_both():
    profile = {**existing_profile(), "IsXcodeManaged": True}
    verify_embedded_profile(profile, "TEAM", NOW, "xcode-managed", None)
    with pytest.raises(ValueError, match="different Apple team"):
        verify_embedded_profile(profile, "OTHER", NOW, "xcode-managed", None)
    with pytest.raises(ValueError, match="differs"):
        verify_embedded_profile(existing_profile(), "TEAM", NOW, "offline", "OTHER")
    verify_embedded_profile(existing_profile(), "TEAM", NOW, "offline", profile["UUID"].upper())
    with pytest.raises(ValueError, match="unknown"):
        verify_embedded_profile(profile, "TEAM", NOW, "", None)


def test_ios_candidate_reuses_runner_only_signing_and_checks_real_ipa():
    root = Path(__file__).resolve().parents[3]
    workflow = (root / ".github/workflows/build-all-packages.yml").read_text()
    ios = workflow.split("\n  mobile-ios:", 1)[1].split("\n  mobile-ohos:", 1)[0]
    assert "PROVISIONING_PROFILE_SPECIFIER=" not in ios
    assert "CODE_SIGN_STYLE=Manual" not in ios
    wf = yaml.safe_load(workflow)
    mode = wf[True]["workflow_dispatch"]["inputs"]["ios_signing_mode"]
    assert mode["default"] == "offline" and mode["options"] == ["offline", "xcode-managed"]
    steps = {step["name"]: step for step in wf["jobs"]["mobile-ios"]["steps"] if "name" in step}
    managed = steps["Build authorized Xcode-managed IPA"]
    assert managed["if"] == "inputs.ios_signing_mode == 'xcode-managed'"
    assert managed["run"].count("-allowProvisioningUpdates") == 2
    assert "<key>destination</key><string>export</string>" in managed["run"]
    assert steps["Build offline IPA"]["if"] == "inputs.ios_signing_mode == 'offline'"
    assert "if" not in steps["Verify signed IPA"]
    assert "--verify-embedded" in steps["Verify signed IPA"]["run"]
    assert 'test "$signing_team" = "$IOS_TEAM_ID"' in steps["Verify signed IPA"]["run"]
    assert "fastlane ios distribute" not in ios
    for step in steps.values():
        if step is not managed:
            assert "-allowProvisioningUpdates" not in step.get("run", "")
            assert "APP_STORE_CONNECT_API_PRIVATE_KEY_BASE64" not in step.get("env", {})
    assert "IOS_PROVISION_PROFILE_ENTERPRISE_BASE64:-" in ios
    assert "bundle exec fastlane ios build_installed_ipa" in ios
    assert 'codesign --verify --deep --strict "$app"' in ios
    assert "github.ref == 'refs/heads/main'" in ios
    job_steps = wf["jobs"]["mobile-ios"]["steps"]
    uploads = [step for step in job_steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    receipt, original = uploads
    verified = steps["Verify signed IPA"]
    for mode_step in (managed, steps["Build offline IPA"]):
        assert job_steps.index(mode_step) < job_steps.index(verified)
    assert job_steps.index(verified) < job_steps.index(receipt) < job_steps.index(original)
    assert receipt["with"]["name"] == "xcagi-ios-signing-receipt-${{ github.sha }}"
    assert receipt["with"]["path"].splitlines() == [
        "${{ runner.temp }}/ios-candidate.sha256",
        "${{ runner.temp }}/ios-candidate.txt",
    ]
    assert original["with"]["name"] == "xcagi-ios-ipa"
    assert original["with"]["path"] == "xc/mobile-flutter-poc/build/ios/ipa/XCAGI.ipa"
    assert all(not step.get("if") and step["with"]["if-no-files-found"] == "error" for step in uploads)
    assert all(not step.get("continue-on-error") for step in (verified, receipt, original))
    fastfile = (root / "xc/mobile-flutter-poc/ios/fastlane/Fastfile").read_text()
    installed = fastfile.split("lane :build_installed_ipa do", 1)[1].split("private_lane", 1)[0]
    assert "build_local_distribution(" in installed and "match(" not in installed
    signing = fastfile.split("private_lane :build_local_distribution", 1)[1].split("  desc ", 1)[0]
    assert 'targets: ["Runner"]' in signing and 'build_configurations: ["Release"]' in signing
    assert "upload_to_app_store" not in signing


@pytest.mark.parametrize(
    ("marketing", "build", "accepted"),
    [
        ("1.0.0", "10", True),
        ("1.0.0", "0010", True),
        ("2.13.4", "0317", True),
        ("1.0.0", "0", False),
        ("1.0.0", "000", False),
        ("1.0.0.8", "10", False),
        ("1.0.0", "", False),
        ("", "10", False),
        ("1.0.0", "10.1", False),
    ],
)
def test_ios_store_tuple_is_explicit_and_consumed_by_build_and_readback(marketing, build, accepted, tmp_path):
    root = Path(__file__).resolve().parents[3]
    wf = yaml.safe_load((root / ".github/workflows/build-all-packages.yml").read_text())
    job = wf["jobs"]["mobile-ios"]
    steps = {s["name"]: s["run"] for s in job["steps"] if "name" in s and "run" in s}
    env = {**os.environ, "IOS_MARKETING_VERSION": marketing, "IOS_BUILD_NUMBER": build}
    output = tmp_path / "env"
    env.update(PRODUCT_VERSION="1.0.0.9", SOURCE_SHA="c"*40, APPROVED_IOS_VERSIONS="", GITHUB_ENV=str(output))
    checked = subprocess.run(["bash", "-c", steps["Verify iOS store version inputs"]], env=env, cwd=root / "xc")
    assert (checked.returncode == 0) == accepted
    if accepted:
        assert sorted(output.read_text().splitlines()) == [
            f"IOS_BUILD_NUMBER={int(build)}",
            f"IOS_MARKETING_VERSION={marketing}",
        ]
    else:
        assert not output.exists() or not output.read_text()
    unsigned = steps["Prepare Flutter release"]
    verify = steps["Verify signed IPA"]
    assert '--build-name "$IOS_MARKETING_VERSION" --build-number "$IOS_BUILD_NUMBER"' in unsigned
    for field, key in (
        ("CFBundleShortVersionString", "IOS_MARKETING_VERSION"),
        ("CFBundleVersion", "IOS_BUILD_NUMBER"),
    ):
        assert f"Print :{field}" in verify
        assert f'= "${key}"' in verify
    assert '"$PRODUCT_VERSION" "$IOS_MARKETING_VERSION" "$IOS_BUILD_NUMBER"' in verify
    fastfile = (root / "xc/mobile-flutter-poc/ios/fastlane/Fastfile").read_text()
    common = fastfile.split("private_lane :build_local_distribution do", 1)[1].split("  desc ", 1)[
        0
    ]
    assert "FLUTTER_BUILD_NAME=" in common and "IOS_MARKETING_VERSION" in common
    assert "FLUTTER_BUILD_NUMBER=" in common and "IOS_BUILD_NUMBER" in common


@pytest.mark.parametrize(
    ("scenario", "attempts", "exit_code"),
    [
        ("healthy", 1, 0),
        ("dns", 2, 0),
        ("persistent", 3, 1),
        ("mixed", 1, 1),
        ("partial", 1, 1),
        ("compile", 1, 1),
        ("cancel", 1, 130),
        ("pub", 0, 1),
        ("changed", 2, 1),
    ],
)
def test_unsigned_ios_build_retries_only_cocoapods_dns(tmp_path, scenario, attempts, exit_code):
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github/workflows/build-all-packages.yml").read_text())
    steps = workflow["jobs"]["mobile-ios"]["steps"]
    prepare = next(step for step in steps if step.get("name") == "Prepare Flutter release")
    work = tmp_path / "mobile-flutter-poc"
    work.mkdir()
    (tmp_path / "scripts").symlink_to(root / "xc/scripts", target_is_directory=True)
    flutter = tmp_path / "flutter"
    flutter.write_text(
        """#!/usr/bin/env bash
echo "$*" >> calls
if [[ "$1" == pub ]]; then
  [[ "$SCENARIO" != pub ]]
  exit $?
fi
case "$SCENARIO:$(wc -l < calls | tr -d ' ')" in
  healthy:*|dns:3) exit 0 ;;
  compile:*|changed:3) echo "Xcode build failed"; exit 1 ;;
esac
echo "      CDN: trunk URL couldn't be downloaded: https://cdn.jsdelivr.net/one Response: Couldn't resolve host name, retries: 1"
echo "    [!] CDN: trunk Repo update failed - 2 error(s):"
echo "    CDN: trunk URL couldn't be downloaded: https://cdn.jsdelivr.net/one Response: Couldn't resolve host name"
if [[ "$SCENARIO" == mixed ]]; then
  echo "    CDN: trunk URL couldn't be downloaded: https://cdn.jsdelivr.net/two Response: HTTP 403"
elif [[ "$SCENARIO" != partial ]]; then
  echo "    CDN: trunk URL couldn't be downloaded: https://cdn.jsdelivr.net/two Response: Couldn't resolve host name" >&2
fi
echo "Error running pod install"
[[ "$SCENARIO" == cancel ]] && exit 130
exit 1
"""
    )
    flutter.chmod(0o755)
    sleeper = tmp_path / "sleep"
    sleeper.write_text("#!/bin/sh\nexit 0\n")
    sleeper.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", prepare["run"]],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "SCENARIO": scenario,
            "IOS_MARKETING_VERSION": "1.0.1",
            "IOS_BUILD_NUMBER": "53",
        },
        cwd=work,
        timeout=10,
        check=False,
    )
    assert result.returncode == exit_code
    command = "build ios --release --no-codesign --build-name 1.0.1 --build-number 53"
    assert (work / "calls").read_text().splitlines() == ["pub get"] + [command] * attempts
