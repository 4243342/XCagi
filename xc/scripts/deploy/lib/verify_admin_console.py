#!/usr/bin/env python3
"""Stamp and verify the immutable FHD admin-console release."""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

IDENTITY_NAME = ".release-identity.json"
SCHEMA = "xcmax.admin-console.release.v1"
_URL_VERIFY_BUDGET_SECONDS = 120

# A reverse proxy may serve the correct shell at /admin/ but stale HTML or
# a 404 when users reload a workbench deep link. Check the same SPA entry.
_ENTRY_ROUTES = (
    "", "login", "xcmax-admin", "duty-roster-graph", "founder-autonomy",
    "employee-autonomy", "employee-workbench", "im", "kellai",
)


def _unique_identity(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    identity = dict(pairs)
    if len(pairs) != len(identity):
        raise ValueError("ambiguous admin release identity")
    return identity


class _IndexParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.git_sha = ""
        self.assets: list[str] = []
        self.modules: set[str] = set()
        self.styles: set[str] = set()
        self.entry_links: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "meta" and values.get("name") == "xcmax-release-git-sha":
            self.git_sha = str(values.get("content") or "").strip()
        candidate = values.get("src") if tag == "script" else values.get("href")
        if candidate and tag == "script" and values.get("type") == "module":
            self.modules.add(candidate)
        if candidate and tag == "link":
            rel = set((values.get("rel") or "").split())
            if "stylesheet" in rel:
                self.styles.add(candidate)
            if rel & {"icon", "preload", "modulepreload"}:
                self.entry_links.add(candidate)
        if candidate and candidate.startswith("/admin/"):
            self.assets.append(candidate)


def _parse_index(text: str) -> _IndexParser:
    parser = _IndexParser()
    parser.feed(text)
    return parser


def tree_sha256(root: Path) -> str:
    """Hash relative names and bytes, excluding the self-referential identity file."""
    digest = hashlib.sha256()
    files = sorted(
        path for path in root.rglob("*") if path.is_file() and path.name != IDENTITY_NAME
    )
    if not files:
        raise ValueError("admin console contains no files")
    for path in files:
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        size = path.stat().st_size
        digest.update(size.to_bytes(8, "big"))
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _validate_identity(
    payload: Any,
    expected_git_sha: str,
    expected_sha256: str,
) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ValueError("admin identity is not an object")
    schema = str(payload.get("schema") or "")
    git_sha = str(payload.get("git_sha") or "")
    sha256 = str(payload.get("sha256") or "")
    if schema != SCHEMA:
        raise ValueError(f"admin identity schema mismatch: {schema or '<missing>'}")
    if not re.fullmatch(r"[0-9a-f]{40}", git_sha):
        raise ValueError("admin identity git_sha is not a full lowercase commit SHA")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("admin identity sha256 is invalid")
    if expected_git_sha and git_sha != expected_git_sha:
        raise ValueError(f"admin git SHA mismatch expected={expected_git_sha} actual={git_sha}")
    if expected_sha256 and sha256 != expected_sha256:
        raise ValueError(f"admin asset SHA256 mismatch expected={expected_sha256} actual={sha256}")
    return {"git_sha": git_sha, "sha256": sha256}


def _asset_path(url: str) -> Path:
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parts.path)
    if parts.scheme or parts.netloc or not path.startswith("/admin/"):
        raise ValueError(f"admin asset is outside its same-origin mount: {url}")
    relative = Path(path.removeprefix("/admin/"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid admin asset path: {url}")
    return relative


def verify_root(
    root: Path,
    expected_git_sha: str = "",
    expected_sha256: str = "",
) -> dict[str, str]:
    index = root / "index.html"
    identity_path = root / IDENTITY_NAME
    if not index.is_file() or not identity_path.is_file():
        raise ValueError("admin release is missing index.html or identity")
    parsed = _parse_index(index.read_text(encoding="utf-8"))
    identity = _validate_identity(
        json.loads(identity_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_identity),
        expected_git_sha,
        expected_sha256,
    )
    if parsed.git_sha != identity["git_sha"]:
        raise ValueError("admin index Git SHA does not match release identity")
    if not any(asset.endswith(".js") for asset in parsed.assets):
        raise ValueError("admin index references no JavaScript bundle")
    for asset in parsed.assets:
        relative = _asset_path(asset)
        if not (root / relative).is_file():
            raise ValueError(f"admin index references a missing asset: {asset}")
    actual = tree_sha256(root)
    if actual != identity["sha256"]:
        raise ValueError(f"admin asset tree mismatch expected={identity['sha256']} actual={actual}")
    return identity


def stamp_root(root: Path, git_sha: str) -> dict[str, str]:
    if not re.fullmatch(r"[0-9a-f]{40}", git_sha):
        raise ValueError("stamp requires a full lowercase Git commit SHA")
    index = root / "index.html"
    if not index.is_file():
        raise ValueError("admin release is missing index.html")
    parsed = _parse_index(index.read_text(encoding="utf-8"))
    if parsed.git_sha != git_sha:
        raise ValueError(
            "built admin index Git SHA mismatch "
            f"expected={git_sha} actual={parsed.git_sha or '<missing>'}"
        )
    sha256 = tree_sha256(root)
    payload = {"git_sha": git_sha, "schema": SCHEMA, "sha256": sha256}
    temporary = root / f"{IDENTITY_NAME}.tmp"
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(root / IDENTITY_NAME)
    return verify_root(root, git_sha, sha256)


def _release_asset_urls(root: Path, parsed: _IndexParser) -> set[str]:
    """Include Vite chunks not directly referenced by index.html."""
    urls = set(parsed.assets) | parsed.modules | parsed.styles | parsed.entry_links
    for path in (root / "assets").rglob("*"):
        if path.is_file() and path.suffix.lower() in (".js", ".mjs", ".css"):
            relative = path.relative_to(root).as_posix()
            urls.add("/admin/" + urllib.parse.quote(relative, safe="/"))
    return urls


def _fetch(url: str, media_types: tuple[str, ...] = (), *, timeout: float = 10) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "xcmax-release-verifier/1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise ValueError(f"HTTP {response.status} for {url}")
            if response.geturl() != url:
                raise ValueError(f"unexpected redirect for {url}")
            if media_types and response.headers.get_content_type() not in media_types:
                raise ValueError(f"unexpected admin content type for {url}")
            return response.read()
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ValueError(f"admin release URL is unavailable: {url}: {exc}") from exc


def verify_url(
    base_url: str,
    expected_git_sha: str,
    expected_sha256: str,
    root: Path,
) -> dict[str, str]:
    identity = verify_root(root, expected_git_sha, expected_sha256)
    base = base_url.rstrip("/") + "/"
    deadline = time.monotonic() + _URL_VERIFY_BUDGET_SECONDS

    def fetch(url: str, media_types: tuple[str, ...] = ()) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("admin release URL verification exceeded its time budget")
        content = _fetch(url, media_types, timeout=min(10, remaining))
        if time.monotonic() >= deadline:
            raise ValueError("admin release URL verification exceeded its time budget")
        return content

    entry = (root / "index.html").read_bytes()
    for route in _ENTRY_ROUTES:
        if fetch(urllib.parse.urljoin(base, route), ("text/html",)) != entry:
            raise ValueError(f"served admin entry differs from release at /admin/{route}")
    served = json.loads(
        fetch(urllib.parse.urljoin(base, IDENTITY_NAME)), object_pairs_hook=_unique_identity
    )
    _validate_identity(served, expected_git_sha, expected_sha256)
    parsed = _parse_index(entry.decode("utf-8"))
    for asset in sorted(_release_asset_urls(root, parsed)):
        relative = _asset_path(asset)
        expected = (root / relative).read_bytes()
        media_types = ()
        if relative.suffix.lower() in (".js", ".mjs"):
            media_types = ("text/javascript", "application/javascript", "application/ecmascript")
        elif relative.suffix.lower() == ".css":
            media_types = ("text/css",)
        url = urllib.parse.urljoin(base, asset.removeprefix("/admin/"))
        if not expected or fetch(url, media_types) != expected:
            raise ValueError(f"served admin asset differs from release: {asset}")
    return identity


def verify_mounted(root: Path) -> int:
    """Check the installed FastAPI mount against an already verified local release."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.fastapi_app.static_mounts import mount_admin_console_static

    entry = (root / "index.html").read_bytes()
    parsed = _parse_index(entry.decode("utf-8"))
    if not parsed.modules or not parsed.styles:
        raise ValueError("admin index lacks its Vite module or stylesheet")
    urls = _release_asset_urls(root, parsed) | {"/admin/" + IDENTITY_NAME}
    app = FastAPI()
    mount_admin_console_static(app)
    with TestClient(app, base_url="http://admin-candidate.invalid") as client:
        for route in _ENTRY_ROUTES:
            url = f"/admin/{route}"
            response = client.get(url, follow_redirects=False)
            if response.status_code != 200 or response.content != entry:
                raise ValueError(f"admin entry differs at {url}")
        for url in sorted(urls):
            relative = _asset_path(url)
            content = (root / relative).read_bytes()
            response = client.get(url, follow_redirects=False)
            if not content or response.status_code != 200 or response.content != content:
                raise ValueError(f"admin asset differs at {url}")
    return len(urls)


def _verify_url_command(base_url: str, git_sha: str, sha256: str, root: Path) -> None:
    try:
        receipt = verify_url(base_url, git_sha, sha256, root)
    except (OSError, UnicodeError, ValueError) as exc:
        raise SystemExit(f"[admin-release] {exc}") from exc
    print(json.dumps(receipt, sort_keys=True), flush=True)


def _verify_url_with_deadline(base_url: str, git_sha: str, sha256: str, root: Path) -> int:
    # Socket timeouts bound an individual read. Supervise the complete, read-only
    # HTTP command so a stalled resolver, response header or body cannot delay rollback.
    check = multiprocessing.get_context("spawn").Process(
        target=_verify_url_command, args=(base_url, git_sha, sha256, root)
    )
    deadline = time.monotonic() + _URL_VERIFY_BUDGET_SECONDS
    check.start()
    try:
        check.join(max(0.0, deadline - time.monotonic()))
        if check.exitcode is None:
            raise ValueError("admin release URL verification exceeded its time budget")
        return int(check.exitcode != 0)
    finally:
        if check.is_alive():
            check.kill()
        check.join()
        check.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    parser.add_argument("--base-url")
    parser.add_argument("--verify-mounted", action="store_true")
    parser.add_argument("--stamp-git-sha", default="")
    parser.add_argument("--expected-git-sha", default="")
    parser.add_argument("--expected-sha256", default="")
    args = parser.parse_args()
    if args.verify_mounted and (
        args.root is None
        or args.stamp_git_sha
        or args.base_url
        or not args.expected_git_sha
        or not args.expected_sha256
    ):
        parser.error("--verify-mounted requires --root, --expected-git-sha and --expected-sha256")
    result: dict[str, Any]
    try:
        if args.stamp_git_sha:
            if args.root is None:
                raise ValueError("--stamp-git-sha requires --root")
            result = stamp_root(args.root, args.stamp_git_sha)
        elif args.base_url:
            if args.root is None or not args.expected_git_sha or not args.expected_sha256:
                raise ValueError("URL verification requires candidate root, Git and asset SHA")
            return _verify_url_with_deadline(
                args.base_url, args.expected_git_sha, args.expected_sha256, args.root
            )
        elif args.root is not None:
            result = verify_root(
                args.root,
                args.expected_git_sha,
                args.expected_sha256,
            )
            if args.verify_mounted:
                result["verified_mounted_files"] = verify_mounted(args.root)
        else:
            raise ValueError("provide --root or --base-url")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"[admin-release] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
