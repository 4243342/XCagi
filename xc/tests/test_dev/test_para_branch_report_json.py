"""Reject ambiguous JSON before Para branch receipts can reach GitHub verification."""

import io
import json

import pytest

from scripts.dev import para_issue_dispatch as dispatch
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


TASK_ID = "12345678-1234-4234-8234-123456789abc"


def _response(monkeypatch, raw):
    def read_management(request, *, timeout):
        assert request.full_url.startswith("https://example.invalid/api/service/mac-control/")
        assert timeout == 30
        return io.BytesIO(raw.encode("utf-8"))

    monkeypatch.setattr(dispatch.repair.publication, "read_management", read_management)
    return dispatch.DispatchClient("https://example.invalid", "synthetic-token")


@pytest.mark.parametrize(
    "raw",
    [
        f'{{"success":false,"success":true,"task":{{"id":"{TASK_ID}"}}}}',
        f'{{"success":true,"task":null,"task":{{"id":"{TASK_ID}"}}}}',
        f'{{"success":true,"task":{{"id":"other","id":"{TASK_ID}"}}}}',
        f'{{"success":true,"task":{{"id":"{TASK_ID}","state":"failed","state":"done"}}}}',
        f'{{"success":true,"task":{{"id":"{TASK_ID}","reports":[],"reports":[]}}}}',
        f'{{"success":true,"task":{{"id":"{TASK_ID}","reports":[{{"report":null,"report":{{}}}}]}}}}',
        f'{{"success":true,"task":{{"id":"{TASK_ID}","reports":['
        '{"report":{"pushed":false,"pushed":true}}]}}',
        rf'{{"success":true,"task":{{"id":"{TASK_ID}","reports":['
        r'{"report":{"\u0070ushed":false,"pushed":true}}]}}',
        f'{{"success":true,"task":{{"id":"{TASK_ID}","reports":['
        '{"report":{"commit_sha":"a","commit_sha":"b"}}]}}',
    ],
)
def test_transport_duplicate_get(monkeypatch, raw):
    with pytest.raises(ValueError, match="duplicate member"):
        _response(monkeypatch, raw).get(TASK_ID)


def test_transport_duplicate_create(monkeypatch):
    raw = f'{{"accepted":false,"accepted":true,"success":true,"task":{{"id":"{TASK_ID}"}}}}'
    with pytest.raises(ValueError, match="duplicate member"):
        _response(monkeypatch, raw).create({})


def test_transport_duplicate_lookup(monkeypatch):
    raw = '{"success":false,"success":true,"task":null}'
    with pytest.raises(ValueError, match="duplicate member"):
        _response(monkeypatch, raw).find_issue("example/repo", 1, "main")


def test_transport_duplicate_publication(monkeypatch):
    raw = '{"success":false,"success":true}'
    with pytest.raises(ValueError, match="duplicate member"):
        _response(monkeypatch, raw).publication(TASK_ID)


def test_transport_valid_get(monkeypatch):
    task = {"id": TASK_ID, "reports": [{"report": {"pushed": True, "branch": "fix/a"}}]}
    client = _response(monkeypatch, json.dumps({"success": True, "task": task}))
    assert dispatch.branch_from_execution(client.get(TASK_ID)) == ("fix/a", "")


def test_transport_valid_create(monkeypatch):
    task = {"id": TASK_ID}
    raw = json.dumps({"accepted": True, "success": True, "task": task})
    assert _response(monkeypatch, raw).create({}) == task


def test_transport_empty_lookup(monkeypatch):
    assert (
        _response(monkeypatch, '{"success":true,"task":null}').find_issue("example/repo", 1, "main")
        is None
    )


def test_transport_valid_publication(monkeypatch):
    assert _response(monkeypatch, '{"success":true}').publication(TASK_ID) == {"success": True}


def test_transport_invalid_identity(monkeypatch):
    with pytest.raises(ValueError, match="identity mismatch"):
        _response(monkeypatch, '{"success":true,"task":{"id":"other"}}').get(TASK_ID)


def test_transport_invalid_json(monkeypatch):
    with pytest.raises(json.JSONDecodeError):
        _response(monkeypatch, "{").get(TASK_ID)


def test_transport_string_report_still_checked(monkeypatch):
    task = {"id": TASK_ID, "reports": [{"report": '{"pushed":false,"pushed":true}'}]}
    client = _response(monkeypatch, json.dumps({"success": True, "task": task}))
    with pytest.raises(ValueError, match="duplicate member"):
        dispatch.branch_from_execution(client.get(TASK_ID))


@pytest.mark.parametrize("as_text", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_sha_aliases_rejected(as_text, reverse):
    conflicting = {**VALID, "head_sha": "d" * 40}
    reports = [{"report": VALID}, {"report": json.dumps(conflicting) if as_text else conflicting}]
    if reverse:
        reports.reverse()
    with pytest.raises(ValueError, match="conflicting SHA aliases"):
        branch_from_execution({"reports": reports, "subtasks": [{"branch_name": "fallback"}]})


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({"commit_sha": SHA}, SHA),
        ({"head_sha": SHA}, SHA),
        ({"commit_sha": SHA, "head_sha": SHA}, SHA),
        ({"commit_sha": SHA, "head_sha": ""}, SHA),
        ({"commit_sha": None, "head_sha": SHA}, SHA),
        ({}, ""),
    ],
)
def test_sha_aliases_compatible(fields, expected):
    report = {"pushed": True, "branch": "devfleet/fix", **fields}
    assert branch_from_execution({"reports": [{"report": report}]}) == ("devfleet/fix", expected)


def test_unconfirmed_conflicting_report_ignored():
    report = {**VALID, "pushed": False, "head_sha": "d" * 40}
    assert branch_from_execution({"reports": [{"report": report}]}) == ("", "")


def _deep_json():
    depth = 20_000
    return "[" * depth + "0" + "]" * depth


@pytest.mark.parametrize("method", ["get", "create", "find_issue", "publication"])
def test_transport_deep_json(monkeypatch, method):
    raw = (
        '{"success":true,"accepted":true,"task":{"id":"'
        + TASK_ID
        + '","nested":'
        + _deep_json()
        + "}}"
    )
    client = _response(monkeypatch, raw)
    args = {
        "get": (TASK_ID,),
        "create": ({},),
        "find_issue": ("example/repo", 1, "main"),
        "publication": (TASK_ID,),
    }
    with pytest.raises(ValueError, match="nesting too deep"):
        getattr(client, method)(*args[method])


@pytest.mark.parametrize("field", ["report", "content"])
@pytest.mark.parametrize("reverse", [False, True])
def test_string_report_deep_json(field, reverse):
    bad = {field: '{"nested":' + _deep_json() + "}"}
    reports = [{"report": VALID}, bad]
    if reverse:
        reports.reverse()
    with pytest.raises(ValueError, match="nesting too deep"):
        branch_from_execution({"reports": reports, "subtasks": [{"branch_name": "fallback"}]})


def _resume_args():
    from types import SimpleNamespace

    return SimpleNamespace(
        repo="example/repo", issue_number=42, base_branch="main", control_task_id=TASK_ID
    )


def _resume_marker(raw, *, trusted=True):
    return {
        "user": {
            "login": "github-actions[bot]" if trusted else "example",
            "type": "Bot" if trusted else "User",
        },
        "body": dispatch.RECEIPT_MARKER + raw + " -->",
    }


def _resume_json():
    return json.dumps(
        {
            "repo": "example/repo",
            "issue_number": 42,
            "base_branch": "main",
            "control_task_id": TASK_ID,
        }
    )


@pytest.mark.parametrize("kind", ["duplicate", "escaped_duplicate", "deep"])
@pytest.mark.parametrize("mode", ["explicit", "lookup"])
def test_resume_marker_ambiguous_json_rejected(monkeypatch, kind, mode):
    valid = _resume_json()
    prefix = {
        "duplicate": '"control_task_id":"other",',
        "escaped_duplicate": r'"\u0063ontrol_task_id":"other",',
        "deep": '"nested":' + _deep_json() + ",",
    }[kind]
    comments = [_resume_marker("{" + prefix + valid[1:])]
    client = dispatch.DispatchClient("https://example.invalid", "synthetic-token")

    def unexpected_lookup(*args):
        pytest.fail("ambiguous receipt reached the authoritative lookup")

    monkeypatch.setattr(client, "find_issue", unexpected_lookup)
    with pytest.raises(ValueError, match="duplicate member|nesting too deep"):
        if mode == "explicit":
            dispatch._validated_resume(_resume_args(), comments)
        else:
            dispatch._ordinary_task(client, _resume_args(), comments)


@pytest.mark.parametrize("mode", ["explicit", "lookup"])
def test_resume_marker_healthy_and_plain_syntax_compatibility(monkeypatch, mode):
    comments = [
        _resume_marker("{bad}"),
        _resume_marker('{"nested":' + _deep_json() + "}", trusted=False),
        _resume_marker(_resume_json()),
    ]
    client = dispatch.DispatchClient("https://example.invalid", "synthetic-token")
    monkeypatch.setattr(client, "find_issue", lambda *args: {"id": TASK_ID})
    if mode == "explicit":
        assert dispatch._validated_resume(_resume_args(), comments) == TASK_ID
    else:
        assert dispatch._ordinary_task(client, _resume_args(), comments) == TASK_ID


@pytest.mark.parametrize("number, bad", [(42, 42.0), (1, True)])
@pytest.mark.parametrize("mode", ["explicit", "lookup"])
def test_resume_marker_numeric_identity_type(monkeypatch, number, bad, mode):
    args = _resume_args()
    args.issue_number = number
    identity = json.loads(_resume_json())
    identity["issue_number"] = bad
    comments = [_resume_marker(json.dumps(identity))]
    client = dispatch.DispatchClient("https://example.invalid", "synthetic-token")

    def unexpected_lookup(*args):
        pytest.fail("ambiguous receipt reached authoritative lookup")

    monkeypatch.setattr(client, "find_issue", unexpected_lookup)
    with pytest.raises(ValueError):
        if mode == "explicit":
            dispatch._validated_resume(args, comments)
        else:
            dispatch._ordinary_task(client, args, comments)


@pytest.mark.parametrize(
    "key, bad",
    [("source_run_id", 123.0), ("source_run_attempt", True), ("issue_number", 42.0)],
)
@pytest.mark.parametrize("worker_proof", [False, True])
def test_resume_source_identity_type(monkeypatch, key, bad, worker_proof):
    args = _resume_args()
    source = {"source_sha": SHA, "source_run_id": 123, "source_run_attempt": 1}
    if worker_proof:
        gate = {
            "request_id": TASK_ID,
            "repository": args.repo,
            "issue_number": 42,
            **source,
        }
        gate[key] = bad
        args._worker_resume_proof = object()
        monkeypatch.setattr(
            dispatch.repair.publication, "require_live_publication", lambda proof: gate
        )
        comments = []
    else:
        identity = {**json.loads(_resume_json()), **source}
        identity[key] = bad
        comments = [_resume_marker(json.dumps(identity))]
    with pytest.raises(ValueError):
        dispatch._validated_resume(args, comments, **source)


@pytest.mark.parametrize("worker_proof", [False, True])
def test_resume_source_integer_identity_unchanged(monkeypatch, worker_proof):
    args = _resume_args()
    source = {"source_sha": SHA, "source_run_id": 123, "source_run_attempt": 1}
    if worker_proof:
        args._worker_resume_proof = object()
        gate = {
            "request_id": TASK_ID,
            "repository": args.repo,
            "issue_number": 42,
            **source,
        }
        monkeypatch.setattr(
            dispatch.repair.publication, "require_live_publication", lambda proof: gate
        )
        comments = []
    else:
        comments = [_resume_marker(json.dumps({**json.loads(_resume_json()), **source}))]
    assert dispatch._validated_resume(args, comments, **source) == TASK_ID

@pytest.mark.parametrize("bad", [None, False, 0, 0.0, [], {}, "   "])
def test_ordinary_receipt_invalid_task_identity(monkeypatch, bad):
    identity = json.loads(_resume_json())
    identity["control_task_id"] = bad
    client = dispatch.DispatchClient("https://example.invalid", "synthetic-token")

    def unexpected_lookup(*args):
        pytest.fail("malformed task identity reached authoritative lookup")

    monkeypatch.setattr(client, "find_issue", unexpected_lookup)
    with pytest.raises(ValueError, match="ordinary issue receipt scope conflicts"):
        dispatch._ordinary_task(client, _resume_args(), [_resume_marker(json.dumps(identity))])


def test_ordinary_receipt_missing_task_identity(monkeypatch):
    identity = json.loads(_resume_json())
    del identity["control_task_id"]
    client = dispatch.DispatchClient("https://example.invalid", "synthetic-token")

    def unexpected_lookup(*args):
        pytest.fail("missing task identity reached authoritative lookup")

    monkeypatch.setattr(client, "find_issue", unexpected_lookup)
    with pytest.raises(ValueError, match="ordinary issue receipt scope conflicts"):
        dispatch._ordinary_task(client, _resume_args(), [_resume_marker(json.dumps(identity))])


@pytest.mark.parametrize("task", [None, {"id": TASK_ID}])
def test_ordinary_receipt_empty_task_identity_uses_original_lookup(monkeypatch, task):
    identity = json.loads(_resume_json())
    identity["control_task_id"] = ""
    client = dispatch.DispatchClient("https://example.invalid", "synthetic-token")
    monkeypatch.setattr(client, "find_issue", lambda *args: task)
    assert dispatch._ordinary_task(
        client, _resume_args(), [_resume_marker(json.dumps(identity))]
    ) == (TASK_ID if task else "")
