#!/usr/bin/env python3
"""Verify the Flutter Android/iOS display names against mobile_app.yaml."""

from __future__ import annotations

import plistlib
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SSOT = REPO / "xc/config/mobile_app.yaml"


def ssot_name() -> str:
    match = re.search(r'display_name:\s*"([^"]+)"', SSOT.read_text(encoding="utf-8"))
    if not match:
        raise SystemExit(f"ERROR: cannot read display_name from {SSOT}")
    return match.group(1)


def android_name() -> str:
    path = REPO / "xc/mobile-flutter-poc/android/app/src/main/res/values/strings.xml"
    match = re.search(
        r'<string name="app_name">([^<]*)</string>',
        path.read_text(encoding="utf-8"),
    )
    return match.group(1) if match else "<missing>"


def ios_name() -> str:
    path = REPO / "xc/mobile-flutter-poc/ios/Runner/Info.plist"
    with path.open("rb") as handle:
        payload = plistlib.load(handle)
    return str(payload.get("CFBundleDisplayName") or "<missing>")


def _ohos_string(path: Path, key: str) -> str:
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    for item in payload.get("string") or []:
        if item.get("name") == key:
            return str(item.get("value") or "<missing>")
    return "<missing>"


def ohos_app_name() -> str:
    return _ohos_string(
        REPO / "xc/mobile-flutter-poc/ohos/AppScope/resources/base/element/string.json",
        "app_name",
    )


def ohos_ability_label() -> str:
    return _ohos_string(
        REPO / "xc/mobile-flutter-poc/ohos/entry/src/main/resources/base/element/string.json",
        "EntryAbility_label",
    )


def main() -> int:
    expected = ssot_name()
    checks = (
        ("Flutter Android", android_name()),
        ("Flutter iOS", ios_name()),
        ("Flutter HarmonyOS app_name", ohos_app_name()),
        ("Flutter HarmonyOS EntryAbility_label", ohos_ability_label()),
    )
    print(f"SSOT display_name = {expected!r}")
    failures = 0
    for label, actual in checks:
        ok = actual == expected
        print(f"  [{'OK ' if ok else 'BAD'}] {label}: {actual!r}")
        failures += 0 if ok else 1
    if failures:
        print(f"\n{failures} target(s) differ from {expected!r}")
        return 1
    print("\nFlutter Android/iOS/HarmonyOS display names match the SSOT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
