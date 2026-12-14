"""Reject ambiguous JSON before Para branch receipts can reach GitHub verification."""

import json

import pytest

from scripts.dev.para_issue_dispatch import branch_from_execution

SHA = "c" * 40
VALID = {"pushed": True, "branch": "devfleet/fix", "commit_sha": SHA}


@pytest.mark.parametrize("field", ["report", "content"])
@pytest.mark.parametrize(
    "prefix",
    [
        '"pushed":false,',
        '"branch":"devfleet/other",',
        '"commit_sha":"' + "d" * 40 + '",',
        r'"\u0070ushed":false,',
        '"meta":{"source":1,"source":2},',
        '"pushed":true,',
    ],
)
def test_duplicate_member_rejected(field, prefix):
    raw = "{" + prefix + json.dumps(VALID)[1:]
    with pytest.raises(ValueError, match="duplicate member"):
        branch_from_execution({"reports": [{field: raw}]})


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_report_cannot_use_other_valid_report(reverse):
    bad = {"report": '{"pushed":false,' + json.dumps(VALID)[1:]}
    reports = [{"report": VALID}, bad]
    if reverse:
        reports.reverse()
    with pytest.raises(ValueError, match="duplicate member"):
        branch_from_execution({"reports": reports, "subtasks": [{"branch_name": "fallback"}]})


def test_head_sha_duplicate_rejected():
    raw = (
        '{"pushed":true,"branch":"devfleet/fix","head_sha":"'
        + "d" * 40
        + '","head_sha":"'
        + SHA
        + '"}'
    )
    with pytest.raises(ValueError, match="duplicate member"):
        branch_from_execution({"reports": [{"report": raw}]})


@pytest.mark.parametrize("report", [VALID, json.dumps(VALID)])
def test_valid_report_unchanged(report):
    assert branch_from_execution({"reports": [{"report": report}]}) == ("devfleet/fix", SHA)


def test_valid_head_alias():
    report = {"pushed": True, "branch": "devfleet/fix", "head_sha": SHA}
    assert branch_from_execution({"reports": [{"content": json.dumps(report)}]}) == (
        "devfleet/fix",
        SHA,
    )


def test_plain_syntax_error_still_ignored():
    assert branch_from_execution({"reports": [{"report": "not json"}, {"report": VALID}]}) == (
        "devfleet/fix",
        SHA,
    )


def test_fallback_has_no_sha():
    execution = {"reports": [{"report": "not json"}], "subtasks": [{"branch_name": "fallback"}]}
    assert branch_from_execution(execution) == ("fallback", "")


def test_latest_valid_report_selected():
    execution = {"reports": [{"report": VALID}, {"report": {**VALID, "branch": "devfleet/new"}}]}
    assert branch_from_execution(execution) == ("devfleet/new", SHA)


def test_non_boolean_push_remains_unconfirmed():
    assert branch_from_execution({"reports": [{"report": {**VALID, "pushed": "true"}}]}) == ("", "")
