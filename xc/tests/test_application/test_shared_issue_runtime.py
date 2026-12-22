import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.application import shared_issue_runtime as bridge
from app.application.private_mod_delivery_artifacts import custom_delivery_remote_json


@pytest.fixture
def host(monkeypatch, tmp_path):
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    identity = {"git_sha": "a" * 40, "product_version": "1.2.3"}
    target = {
        "host_sha": "a" * 40,
        "release_id": "release-1",
        "signed_metadata_sha256": "b" * 64,
        "case_id": "case-1",
    }
    remote = AsyncMock(return_value={"items": [{"id": 7, "ready": True, "target": target}]})
    monkeypatch.setattr(bridge, "build_identity", lambda: identity)
    monkeypatch.setattr(bridge, "desktop_installation_id", lambda: "actual-client")
    monkeypatch.setattr(bridge, "get_logged_in_user", lambda _: SimpleNamespace(id=1))
    monkeypatch.setattr(
        bridge, "_private_delivery_market_token", AsyncMock(return_value="fixture-token")
    )
    monkeypatch.setattr(bridge, "custom_delivery_remote_json", remote)
    return Request({"type": "http", "headers": []}), remote, identity, target


@pytest.mark.asyncio
async def test_automatic_receipt_uses_actual_host_and_never_confirms_the_customer_result(host):
    request, remote, _, _ = host
    await bridge.report_ready_issue_identities(request)
    payload = remote.await_args.kwargs["payload"]
    assert payload["host_sha"] == "a" * 40
    assert payload["client_instance_id"] == "actual-client"
    assert payload["customer_confirmed"] is False
    assert payload["confirmation_note"] == ""


@pytest.mark.asyncio
async def test_confirmation_requires_note_and_matching_release_with_stable_retry_identity(host):
    request, remote, _, target = host
    with pytest.raises(HTTPException) as caught:
        await bridge.report_issue(request, 7, confirmed=True, note="好")
    assert caught.value.status_code == 400
    assert remote.await_count == 0
    await bridge.report_issue(request, 7, confirmed=True, note="订单现在可以保存")
    first = dict(remote.await_args.kwargs["payload"])
    await bridge.report_issue(request, 7, confirmed=True, note="订单现在可以保存")
    assert remote.await_args.kwargs["payload"] == first
    assert first["customer_confirmed"] is True
    target["host_sha"] = "c" * 40
    with pytest.raises(HTTPException) as caught:
        await bridge.report_issue(request, 7, confirmed=True, note="订单现在可以保存")
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_unknown_host_and_missing_market_identity_cannot_report_delivery(host, monkeypatch):
    request, remote, identity, _ = host
    identity["git_sha"] = "unknown"
    assert await bridge.pending_issues(request) == {"items": [], "runtime_unverified": True}
    assert remote.await_count == 0
    monkeypatch.setattr(bridge, "_private_delivery_market_token", AsyncMock(return_value=""))
    with pytest.raises(HTTPException) as caught:
        await bridge.pending_issues(request)
    assert caught.value.status_code == 401


@pytest.mark.asyncio
async def test_confirmation_response_loss_replays_saved_payload_after_ticket_leaves_pending(host):
    request, remote, _, target = host
    pending = {"items": [{"id": 7, "ready": True, "target": target}]}
    remote.side_effect = [
        pending,
        ConnectionError("server committed but response lost"),
        {"replayed": True},
    ]
    with pytest.raises(ConnectionError):
        await bridge.report_issue(request, 7, confirmed=True, note="订单现在可以保存")
    original = dict(remote.await_args.kwargs["payload"])
    result = await bridge.report_issue(request, 7, confirmed=True, note="订单现在可以保存")
    assert result == {"replayed": True}
    assert remote.await_count == 3  # retry POST does not require a still-pending ticket
    assert remote.await_args.kwargs["payload"] == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(503, json={"detail": "receipt service unavailable"}),
        RuntimeError("receipt bug"),
    ],
    ids=["http503", "programming-error"],
)
async def test_failed_background_receipt_keeps_original_pending_evidence(
    host, monkeypatch, failure
):
    request, remote, _, target = host
    remote.side_effect = [
        {"items": [{"id": 7, "ready": True, "target": target}]},
        ConnectionError("response lost"),
    ]
    with pytest.raises(ConnectionError):
        await bridge.report_issue(request, 7)
    original = list(bridge._records(bridge._owner(request)))
    client_type, sent = httpx.AsyncClient, []

    def respond(outbound):
        assert outbound.headers["Authorization"] == "Bearer fixture-token"
        sent.append(outbound)
        if outbound.method == "POST":
            assert outbound.url.path == "/api/customer-service/issues/7/runtime-receipt"
            if isinstance(failure, Exception):
                raise failure
            return failure
        assert outbound.url.path == "/api/customer-service/issues/pending-runtime"
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(bridge, "custom_delivery_remote_json", custom_delivery_remote_json)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw)
    )
    monkeypatch.setattr(
        "app.application.market_account._market_api_base_url", lambda: "https://market.test"
    )
    if isinstance(failure, RuntimeError):
        with pytest.raises(RuntimeError) as caught:
            await bridge.report_ready_issue_identities(request)
        assert caught.value is failure
        assert len(sent) == 1
    else:
        assert await bridge.report_ready_issue_identities(request) == {"reported": 0}
        assert len(sent) == 2
    assert list(bridge._records(bridge._owner(request))) == original
    assert len(original) == 1 and original[0][1]["reported"] is False
    assert json.loads(sent[0].content) == original[0][1]["payload"]
    assert original[0][1]["payload"]["customer_confirmed"] is False


@pytest.mark.asyncio
async def test_list_flags_only_fixes_running_here_and_decision_forwards_owner_note(host):
    request, remote, _, target = host
    mine = {
        "items": [
            {"id": 7, "state": "awaiting_customer_verification", "status": "awaiting_customer"},
            {"id": 8, "status": "processing", "state": "received"},
        ]
    }
    remote.side_effect = [mine, {"items": [{"id": 7, "ready": True, "target": target}]}]
    listed = await bridge.list_issues(request)
    assert [(row["id"], row["ready"]) for row in listed["items"]] == [(7, True), (8, False)]
    assert [r["state"] for r in listed["items"]] == ["awaiting_customer", "processing"]
    assert remote.await_args_list[0].args[1] == "/api/customer-service/issues/mine"
    with pytest.raises(HTTPException) as caught:
        await bridge.decide_issue(
            request, 8, decision="reopen", note="不行", idempotency_key="k" * 8
        )
    assert caught.value.status_code == 400
    remote.side_effect = None
    remote.return_value = {"success": True, "issue": {"id": 8, "status": "resolved"}}
    args = {"decision": "resolved", "note": "导出成功了", "idempotency_key": "resolve-8"}
    assert (await bridge.decide_issue(request, 8, **args))["state"] == "succeeded"
    remote.return_value = {"success": True, "issue": {"id": 8, "status": "processing"}}
    reopened = await bridge.decide_issue(
        request, 8, decision="reopen", note=" 导出还是报错 ", idempotency_key="k" * 8
    )
    assert reopened["state"] == "queued"
    assert (await bridge.decide_issue(request, 8, **args))["state"] == "succeeded"
    assert remote.await_count == 4
    assert remote.await_args.args[1] == "/api/customer-service/issues/8/decision"
    assert remote.await_args.kwargs["payload"] == {
        "decision": "reopen",
        "note": "导出还是报错",
        "idempotency_key": "k" * 8,
    }


@pytest.mark.asyncio
async def test_rejected_ticket_is_not_executed_and_repeat_decision_is_idempotent(host):
    request, remote, _, _ = host
    remote.return_value = {"success": True, "decision": "reject"}
    first = await bridge.decide_issue(
        request, 8, decision="reject", note="导出还是报错", idempotency_key="reject-key"
    )
    assert first["decision"] == "reject"
    assert first["state"] == "rejected"
    assert remote.await_count == 1
    replay = await bridge.decide_issue(
        request, 8, decision="reject", note="导出还是报错", idempotency_key="reject-key"
    )
    assert replay == first and remote.await_count == 1
    with pytest.raises(HTTPException) as caught:
        await bridge.decide_issue(
            request, 8, decision="reopen", note="导出还是报错", idempotency_key="reopen-key"
        )
    assert caught.value.status_code == 409
    assert remote.await_count == 1


@pytest.mark.asyncio
async def test_old_decision_receipt_restores_original_state_without_repeating_remote_call(host):
    request, remote, _, _ = host
    remote.return_value = {"success": True, "decision": "approve"}
    first = await bridge.decide_issue(
        request, 8, decision="approve", note="修复现在已生效", idempotency_key="approved-key"
    )
    owner = bridge._owner(request)
    saved = bridge._ticket_load(owner)
    saved["idem"]["approved-key"]["result"].pop("state")
    saved["tickets"]["8"]["status"] = "succeeded"
    bridge._ticket_save(owner, saved)

    replay = await bridge.decide_issue(
        request, 8, decision="approve", note="修复现在已生效", idempotency_key="approved-key"
    )
    assert replay == first == {"success": True, "decision": "approve", "state": "queued"}
    assert remote.await_count == 1


@pytest.mark.asyncio
async def test_route_surfaces_market_refusal_instead_of_internal_error(host):
    from app.fastapi_routes import issue_runtime_routes as routes

    request, remote, _, _ = host
    remote.side_effect = RuntimeError("工单仍在处理中，请等处理结果出来后再决定")
    body = routes.IssueDecision(decision="reopen", note="导出还是报错", idempotency_key="k" * 8)
    with pytest.raises(HTTPException) as caught:
        await routes.submit_issue_decision(8, body, request)
    assert (caught.value.status_code, caught.value.detail) == (
        502,
        "工单仍在处理中，请等处理结果出来后再决定",
    )


@pytest.mark.asyncio
async def test_background_sync_reads_reported_history_once_without_blocking_loop(host, monkeypatch):
    import threading
    from collections import Counter
    from pathlib import Path

    from app.application.mod_delivery_receipt_outbox import _save

    request, remote, _, target = host
    owner = bridge._owner(request)
    directory = bridge._ticket_path(owner).parent
    for index in range(5000):
        (directory / f"history-{index}.json").write_text(
            json.dumps({"owner": owner, "ticket_id": index, "reported": True})
        )
    (directory / "broken.json").write_text("{")
    _save(directory / "foreign.json", {"owner": "other-owner", "reported": False})
    loop_thread = threading.get_ident()
    reads = Counter()
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path.parent == directory:
            assert threading.get_ident() != loop_thread
            reads[path.name] += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    items = [{"id": 6000 + index, "ready": True, "target": target} for index in range(25)]

    async def respond(token, route, **kwargs):
        return {"success": True} if kwargs.get("method") == "POST" else {"items": items}

    remote.side_effect = respond
    assert await bridge.report_ready_issue_identities(request) == {"reported": 20}
    assert sum(reads.values()) == 5022  # one scan plus 20 exact identity lookups
    assert all(reads[f"history-{index}.json"] == 1 for index in range(5000))
    posts = [call for call in remote.await_args_list if call.kwargs.get("method") == "POST"]
    assert len(posts) == 20
    assert remote.await_count == 41  # retain per-ticket authoritative readiness reads
    assert all(call.kwargs["payload"]["customer_confirmed"] is False for call in posts)
    assert (directory / "broken.json").exists() and (directory / "foreign.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reported", "owner", "payload"])
async def test_batch_rechecks_saved_receipts_changed_after_the_directory_scan(
    host, monkeypatch, change
):
    from app.application.mod_delivery_receipt_outbox import _save

    request, remote, _, _ = host
    owner = bridge._owner(request)
    path = bridge._ticket_path(owner).parent / "pending.json"
    row = {
        "owner": owner,
        "ticket_id": 7,
        "reported": False,
        "payload": {"receipt_id": "original", "customer_confirmed": True},
    }
    _save(path, row)
    original = bridge._records
    replacement = dict(row)
    replacement[change] = {
        "reported": True,
        "owner": "another-owner",
        "payload": {"receipt_id": "replacement", "customer_confirmed": False},
    }[change]

    def records(workspace):
        yield from original(workspace)
        _save(path, replacement)

    monkeypatch.setattr(bridge, "_records", records)
    remote.return_value = {"items": []}
    assert await bridge.report_ready_issue_identities(request) == {"reported": 0}
    assert remote.await_count == 1
    assert json.loads(path.read_text()) == replacement


@pytest.mark.asyncio
async def test_batch_rechecks_current_release_before_each_new_receipt(host):
    request, remote, _, target = host
    first = {"id": 7, "ready": True, "target": dict(target)}
    second = {"id": 8, "ready": True, "target": dict(target, host_sha="c" * 40)}
    remote.side_effect = [
        {"items": [first, dict(first, id=8)]},
        {"items": [first]},
        {"success": True},
        {"items": [second]},
    ]
    with pytest.raises(HTTPException) as caught:
        await bridge.report_ready_issue_identities(request)
    assert caught.value.status_code == 409
    assert (
        len([call for call in remote.await_args_list if call.kwargs.get("method") == "POST"]) == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True], ids=["new", "response-lost-retry"])
@pytest.mark.parametrize("confirmed", [False, True], ids=["automatic", "customer-confirmed"])
async def test_concurrent_receipts_keep_one_durable_identity(host, monkeypatch, retry, confirmed):
    import asyncio
    import threading
    from copy import deepcopy

    request, remote, _, target = host
    owner = bridge._owner(request)
    note = "原问题已通过实际使用确认" if confirmed else ""
    committed, sent = {}, []
    both_posting = asyncio.Event()
    seeding = retry

    async def respond(token, route, **kwargs):
        assert token == "fixture-token"
        if kwargs.get("method") != "POST":
            return {"items": [{"id": 7, "ready": True, "target": target}]}
        payload = deepcopy(kwargs["payload"])
        receipt_id = payload["receipt_id"]
        if seeding:
            committed[receipt_id] = payload
            raise ConnectionError("server committed; original response lost")
        sent.append(payload)
        if len(sent) == 2:
            both_posting.set()
        await asyncio.wait_for(both_posting.wait(), timeout=10)
        replayed = receipt_id in committed
        assert committed.setdefault(receipt_id, payload) == payload
        return {"success": True, "replayed": replayed}

    remote.side_effect = respond
    if retry:
        with pytest.raises(ConnectionError):
            await bridge.report_issue(request, 7, confirmed=confirmed, note=note)
        assert len(list(bridge._records(owner))) == 1
        seeding = False

    # Both public invocations take their initial snapshot before either can
    # proceed. The two POSTs also overlap before either acknowledgement lands.
    original = bridge._records
    scanned = threading.Barrier(2, timeout=10)

    def records(workspace):
        rows = list(original(workspace))
        scanned.wait()
        yield from rows

    monkeypatch.setattr(bridge, "_records", records)
    results = await asyncio.gather(
        bridge.report_issue(request, 7, confirmed=confirmed, note=note),
        bridge.report_issue(request, 7, confirmed=confirmed, note=note),
    )
    assert all(result["success"] for result in results)
    assert sum(result["replayed"] for result in results) == (2 if retry else 1)
    assert len(committed) == 1 and len(sent) == 2
    assert sent[0] == sent[1] == next(iter(committed.values()))
    assert sent[0]["customer_confirmed"] is confirmed
    assert sent[0]["confirmation_note"] == note
    paths = list(bridge._ticket_path(owner).parent.glob("*.json"))
    assert len(paths) == 1 and paths[0].stem == sent[0]["receipt_id"]
    row = json.loads(paths[0].read_text())
    assert row == {"owner": owner, "ticket_id": 7, "payload": sent[0], "reported": True}
    assert list(original(owner)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", ["owner", "token", "server"])
async def test_pending_customer_confirmation_rechecks_current_authority(host, monkeypatch, revoked):
    from app.application.private_mod_delivery_artifacts import DeliveryRemoteError

    request, remote, _, target = host
    note = "原问题已通过实际使用确认"
    remote.side_effect = [
        {"items": [{"id": 7, "ready": True, "target": target}]},
        ConnectionError("confirmation delivery interrupted"),
    ]
    with pytest.raises(ConnectionError):
        await bridge.report_issue(request, 7, confirmed=True, note=note)
    owner = bridge._owner(request)
    path, row = next(bridge._records(owner))
    original_bytes = path.read_bytes()
    original_records = bridge._records
    client_type, sent = httpx.AsyncClient, []

    def reject(outbound):
        sent.append(outbound)
        return httpx.Response(403, json={"detail": "工单确认权限已撤销"})

    monkeypatch.setattr(bridge, "custom_delivery_remote_json", custom_delivery_remote_json)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(reject), **kw)
    )
    monkeypatch.setattr(
        "app.application.market_account._market_api_base_url", lambda: "https://market.test"
    )
    if revoked == "owner":

        def records(workspace):
            yield from original_records(workspace)
            monkeypatch.setattr(bridge, "get_logged_in_user", lambda _: SimpleNamespace(id=2))

        monkeypatch.setattr(bridge, "_records", records)
        expected = HTTPException
    elif revoked == "token":
        monkeypatch.setattr(bridge, "_private_delivery_market_token", AsyncMock(return_value=""))
        expected = PermissionError
    else:
        expected = DeliveryRemoteError

    with pytest.raises(expected) as caught:
        await bridge.report_issue(request, 7, confirmed=True, note=note)
    if revoked == "owner":
        assert caught.value.status_code == 403
    assert len(sent) == (1 if revoked == "server" else 0)
    if sent:
        assert sent[0].method == "POST"
        assert sent[0].headers["Authorization"] == "Bearer fixture-token"
        assert json.loads(sent[0].content) == row["payload"]
    assert path.read_bytes() == original_bytes
    assert row["reported"] is False and row["payload"]["customer_confirmed"] is True
    assert list(original_records(owner)) == [(path, row)]


@pytest.mark.asyncio
async def test_more_than_twenty_pending_receipts_remain_for_next_sync(host):
    from copy import deepcopy

    request, remote, _, target = host
    items = [{"id": 100 + index, "ready": True, "target": target} for index in range(25)]
    seeding = True
    delivered = []

    async def respond(token, route, **kwargs):
        if kwargs.get("method") != "POST":
            return {"items": items if seeding else []}
        if seeding:
            raise ConnectionError("retain original receipt for the next sync")
        delivered.append(deepcopy(kwargs["payload"]))
        return {"success": True}

    remote.side_effect = respond
    for item in items:
        confirmed = item["id"] % 2 == 0
        with pytest.raises(ConnectionError):
            await bridge.report_issue(
                request,
                item["id"],
                confirmed=confirmed,
                note="原问题已通过实际使用确认" if confirmed else "",
            )
    owner = bridge._owner(request)
    original = dict(bridge._records(owner))
    assert len(original) == 25
    seeding = False
    assert await bridge.report_ready_issue_identities(request) == {"reported": 0}
    remaining = dict(bridge._records(owner))
    assert len(delivered) == 20 and len(remaining) == 5
    assert all(row == original[path] for path, row in remaining.items())

    assert await bridge.report_ready_issue_identities(request) == {"reported": 0}
    assert len(delivered) == 25 and list(bridge._records(owner)) == []
    assert {row["receipt_id"] for row in delivered} == {
        row["payload"]["receipt_id"] for row in original.values()
    }
    for path, row in original.items():
        assert json.loads(path.read_text()) == dict(row, reported=True)
        assert delivered.count(row["payload"]) == 1
    assert await bridge.report_ready_issue_identities(request) == {"reported": 0}
    assert len(delivered) == 25
