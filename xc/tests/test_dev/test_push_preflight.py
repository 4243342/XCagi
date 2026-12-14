"""push_preflight 纯函数单测：与 CI changelog 门禁同口径、只认 Unreleased 节的新增行。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.dev import push_preflight as pf


def test_product_patterns_follow_ci_gate():
    patterns = pf.product_patterns(pf.GATE_WORKFLOW.read_text(encoding="utf-8"))
    assert "xc/app/**" in patterns and "xc/VERSION.md" in patterns


def test_unreleased_range_stops_at_next_release():
    text = "# 日志\n\n## Unreleased\n- 新条目\n\n## 1.0.0.4\n- 旧条目\n"
    assert pf.unreleased_range(text) == (3, 5)
    assert pf.unreleased_range("# 日志\n## 1.0.0.4\n") is None


def test_added_line_numbers_skip_blank_and_header():
    diff = "--- a/x\n+++ b/x\n@@ -3,0 +4,2 @@\n+- 新条目\n+\n@@ -9 +11 @@\n-旧\n+- 另一条\n"
    assert pf.added_line_numbers(diff) == [4, 11]


def test_stale_event_base_cannot_borrow_main_changelog(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "probe@example.invalid")
    git("config", "user.name", "probe")
    app = tmp_path / "xc/app/feature.py"
    app.parent.mkdir(parents=True)
    app.write_text("value = 0\n", encoding="utf-8")
    changelog = tmp_path / "xc/CHANGELOG.md"
    changelog.write_text("## Unreleased\n- Original\n", encoding="utf-8")
    gate = tmp_path / "gate.yml"
    gate.write_text('      - "xc/app/**"\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    stale_base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "candidate")
    app.write_text("value = 1\n", encoding="utf-8")
    git("commit", "-qam", "candidate without changelog")
    candidate = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    changelog.write_text("## Unreleased\n- Unrelated main change\n- Original\n", encoding="utf-8")
    git("commit", "-qam", "unrelated main update")
    git("merge", "--no-ff", "-qm", "synthetic merge", candidate)
    monkeypatch.setattr(pf, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pf, "GATE_WORKFLOW", gate)
    monkeypatch.setenv("GITHUB_HEAD_REF", "candidate")

    # Reproduce the old synthetic-merge checkout with a stale event base.
    assert pf.main(["--base", stale_base]) == 0
    # The root workflow now checks out the exact candidate instead.
    git("checkout", "-q", "--detach", candidate)
    assert pf.main(["--base", stale_base]) == 1
    changelog.write_text("## Unreleased\n- Candidate change\n- Original\n", encoding="utf-8")
    git("commit", "-qam", "candidate changelog")
    assert pf.main(["--base", stale_base]) == 0


def test_added_line_numbers_treat_plus_prefix_as_hunk_content():
    diff = "--- a/x\n+++ b/x\n@@ -2,0 +3,2 @@\n+++ Current note\n+- Another current\n"
    assert pf.added_line_numbers(diff) == [3, 4]


def test_added_line_numbers_preserve_offsets_and_hunk_bounds():
    diff = (
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n"
        "@@ -3,2 +3,3 @@\n context\n-old\n+new\n context2\n"
        "@@ -8 +9,0 @@\n-old\n"
        "diff --git a/y b/y\n--- a/y\n+++ b/y\n"
        "@@ -1,0 +2,3 @@\n+ \n+++ note\n+next\n"
    )
    assert pf.added_line_numbers(diff) == [4, 3, 4]


def test_added_line_numbers_real_git_plus_prefix(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "probe@example.invalid")
    git("config", "user.name", "probe")
    path = tmp_path / "CHANGELOG.md"
    path.write_text("## Unreleased\n- Original\n## Released\n- Old\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    path.write_text(
        "## Unreleased\n- Original\n++ Current note\n- Another current\n## Released\n- Old\n",
        encoding="utf-8",
    )
    assert pf.added_line_numbers(git("diff", "-U0", "HEAD", "--", "CHANGELOG.md")) == [3, 4]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\r", "\v", "\f", "\x1c"])
@pytest.mark.parametrize("current", [False, True])
def test_changelog_uses_git_lf_lines(tmp_path, monkeypatch, separator, current):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init", "-q", "-b", "main")
    git("config", "user.email", "probe@example.invalid")
    git("config", "user.name", "probe")
    app = tmp_path / "xc/app/feature.py"
    app.parent.mkdir(parents=True)
    app.write_text("value = 0\n", encoding="utf-8")
    changelog = tmp_path / "xc/CHANGELOG.md"
    before = f"## Unreleased\n- Current{separator}part{separator}part\n## Released\n- Old\n"
    changelog.write_bytes(before.encode("utf-8"))
    gate = tmp_path / "gate.yml"
    gate.write_text('      - "xc/app/**"\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    app.write_text("value = 1\n", encoding="utf-8")
    after = (
        before.replace("## Released", "- New\n## Released")
        if current
        else before.replace("- Old", "- Changed old")
    )
    changelog.write_bytes(after.encode("utf-8"))
    monkeypatch.setattr(pf, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(pf, "GATE_WORKFLOW", gate)
    assert pf.check_changelog("HEAD", "candidate")[0] is current


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_unreleased_range_counts_final_git_line(ending):
    assert pf.unreleased_range("## Unreleased\n- Current" + ending) == (1, 2)


def test_added_line_numbers_unicode_separator_is_not_diff_structure():
    assert pf.added_line_numbers("@@ -2,0 +3,2 @@\n+note\u2028+not a separate line\n+next\n") == [
        3,
        4,
    ]
