#!/usr/bin/env python3
"""复用根级 CI 的路径范围，检查更新日志和净删除基线。"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

FHD_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = FHD_ROOT.parent
GATE_WORKFLOW = (
    REPO_ROOT / ".github" / "workflows" / "fhd-changelog-gate.yml"
)  # CI 实际运行的根仓副本
CHANGELOG = "xc/CHANGELOG.md"
BASELINE = "xc/metrics/line_baseline.json"


def _git(*args: str) -> str:
    proc = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True)
    if proc.returncode != 0:
        raise SystemExit(
            f"[preflight] git {' '.join(args)} 失败：{proc.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return proc.stdout.decode("utf-8")


def product_patterns(workflow_text: str) -> list[str]:
    """fhd-changelog-gate.yml 的 pull_request.paths，与 CI 同口径。"""
    return re.findall(r'^\s+-\s+"(xc/[^"]+)"\s*$', workflow_text, re.M)


def unreleased_range(changelog_text: str) -> tuple[int, int] | None:
    """「## Unreleased」节的 1 起始行号区间（含首尾）；没有该节返回 None。"""
    # Git counts LF only, including when a line contains Unicode separators or bare CR.
    lines = changelog_text.removesuffix("\n").split("\n")
    start = next((i for i, ln in enumerate(lines, 1) if ln.startswith("## Unreleased")), None)
    if start is None:
        return None
    end = next(
        (i - 1 for i, ln in enumerate(lines, 1) if i > start and ln.startswith("## ")), len(lines)
    )
    return start, end


def added_line_numbers(diff_u0: str) -> list[int]:
    """从 `git diff -U0` 输出取新增的非空行在新文件中的行号。"""
    numbers: list[int] = []
    current: int | None = None
    remaining = 0
    for ln in diff_u0.split("\n"):
        hunk = re.match(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", ln)
        if hunk:
            current = int(hunk.group(1))
            remaining = int(hunk.group(2)) if hunk.group(2) is not None else 1
        elif ln.startswith("diff --git "):
            current, remaining = None, 0
        elif current is not None and remaining > 0 and ln.startswith(("+", " ")):
            if ln.startswith("+") and ln[1:].strip():
                numbers.append(current)
            current += 1
            remaining -= 1
    return numbers


def check_changelog(base: str, branch: str) -> tuple[bool, str]:
    if branch.startswith("autonomy/"):
        return True, "autonomy/* 分支豁免（与 CI 一致）"
    patterns = product_patterns(GATE_WORKFLOW.read_text(encoding="utf-8"))
    changed = [p for p in _git("diff", "--name-only", base).splitlines() if p]
    product = [p for p in changed if any(fnmatch(p, pat) for pat in patterns)]
    if not product:
        return True, "未改产品代码路径，不要求 CHANGELOG"
    span = unreleased_range((REPO_ROOT / CHANGELOG).read_bytes().decode("utf-8"))
    added = added_line_numbers(_git("diff", "-U0", base, "--", CHANGELOG))
    if span and any(span[0] < n <= span[1] for n in added):
        return True, "CHANGELOG.md「## Unreleased」已有新增说明"
    return False, (
        f"改了产品代码（如 {product[0]}），但 {CHANGELOG} 的「## Unreleased」节没有新增说明："
        "补一行写给非技术读者的变更说明再 commit"
    )


def check_net_deletion(base: str) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(FHD_ROOT / "scripts" / "dev" / "check_net_deletion.py"), "--json"],
        cwd=str(FHD_ROOT),
        capture_output=True,
        text=True,
    )
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False, f"净删除检查无法运行：{proc.stderr.strip()[:200]}"
    try:
        old = json.loads(_git("show", f"{base}:{BASELINE}"))
    except (SystemExit, ValueError):
        old = {}
    new = json.loads((REPO_ROOT / BASELINE).read_text(encoding="utf-8"))
    raised = int(info["baseline"]) > int(old.get("lines", info["baseline"]))
    if raised and (not str(new.get("note") or "").strip() or new.get("note") == old.get("note")):
        return (
            False,
            "line_baseline 被抬升但 note 没写新原因：禁止静默抬升，按下方命令带 --reason 重做",
        )
    if not info["ok"]:
        return False, (
            f"净增 {info['delta']} 行（当前 {info['current']} / 基线 {info['baseline']}）。"
            "不要删无关代码凑数；按仓库惯例在 xc/ 下运行 "
            'python scripts/dev/check_net_deletion.py --update --force --reason "<中文、评审可见：改了什么、各增多少行、谁批准>"，'
            f"把 {BASELINE} 随本 PR 一起 commit，并在 PR 正文写明"
        )
    if raised:
        return (
            True,
            f"基线已显式抬升 {old.get('lines')} → {info['baseline']}（note 已写原因，PR 正文须同步说明）",
        )
    return True, f"净删除 OK（差 {info['delta']:+d} 行）"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="对比基线（默认 origin/main）")
    parser.add_argument("--fix", action="store_true", help="兼容既有调用，官网由独立工程校验")
    args = parser.parse_args(argv)
    base = _git("merge-base", "HEAD", args.base).strip()
    branch = os.environ.get("GITHUB_HEAD_REF") or _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    results = [
        ("changelog", *check_changelog(base, branch)),
    ]
    for name, ok, msg in results:
        print(f"[preflight] {name:<18} {'OK  ' if ok else 'FAIL'} {msg}")
    failed = [name for name, ok, _ in results if not ok]
    print(
        "[preflight] 全部通过，可以 push / 开 PR"
        if not failed
        else f"[preflight] 未过：{', '.join(failed)}"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
