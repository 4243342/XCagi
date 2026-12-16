from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request

from app.application import mod_delivery_receipt_outbox as outbox
from app.application.private_mod_delivery_artifacts import DeliveryRemoteError


@pytest.fixture
def pending(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.mods.install_receipts.read_verified_install",
        lambda _: {
            "owner_scope": "tenant:1",
            "package_sha256": "b" * 64,
            "package_version": "1.1.0",
        },
    )
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    monkeypatch.setattr(
        "app.application.desktop_delivery_receipt.desktop_installation_id",
        lambda: "fixture-device-123456",
    )
    monkeypatch.setattr("app.build_identity.build_identity", lambda: {"git_sha": "a" * 40})
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.get_logged_in_user",
        lambda request: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        "app.application.tenant_workspace_prefs.resolve_workspace_owner_id",
        lambda request, user: "tenant:1",
    )
    outbox.record_installed_delivery(
        owner="tenant:1",
        ticket_id=9,
        artifact_kind="module",
        artifact_id="fixture-mod",
        version="1.1.0",
        package_sha256="b" * 64,
        receipt_token="fixture-grant-token-long",
    )
    return Request({"type": "http", "headers": []}), tmp_path


def _mock_remote_http(monkeypatch, handler):
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "app.application.market_account._market_api_base_url",
        lambda: "https://market.test",
    )
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=transport, trust_env=False, **kwargs),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["installed", "running"])
@pytest.mark.parametrize(
    "response_error",
    ["http_status", "invalid_body", "redirect", "html", "no_record", "wrong_id", "wrong_stage"],
)
async def test_unknown_remote_response_preserves_receipt_for_same_identity_retry(
    pending, monkeypatch, stage, response_error
):
    request, root = pending
    path = next(root.glob("mod-delivery-receipts/*/*.json"))
    original = json.loads(path.read_text())
    sent, accepted = [], {}
    failed = False

    def respond(remote_request):
        nonlocal failed
        payload = json.loads(remote_request.content)
        assert remote_request.method == "POST"
        assert remote_request.url.path == "/api/customer-service/custom-deliveries/9/installed"
        assert remote_request.headers["Authorization"] == "Bearer current-token"
        sent.append(payload)
        receipt_id = payload["receipt_id"]
        # The server committed this receipt even if the caller cannot read its response.
        assert accepted.setdefault(receipt_id, payload) == payload
        if payload["stage"] == stage and not failed:
            failed = True
            if response_error == "http_status":
                return httpx.Response(503, json={"detail": "response lost after commit"})
            if response_error == "redirect":
                return httpx.Response(302, headers={"location": "/login"})
            if response_error == "html":
                return httpx.Response(200, text="<title>Login</title>")
            if response_error == "no_record":
                return httpx.Response(200, json={"ok": True})
            if response_error == "wrong_id":
                return httpx.Response(
                    200,
                    json={"record": {"receipt_id": "other-id", "stage": stage, "verified": True}},
                )
            if response_error == "wrong_stage":
                return httpx.Response(
                    200,
                    json={
                        "record": {
                            "receipt_id": receipt_id,
                            "stage": "other-stage",
                            "verified": True,
                        }
                    },
                )
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={
                "receipt": {
                    "record": {
                        "receipt_id": receipt_id,
                        "stage": payload["stage"],
                        "verified": payload["stage"] == "running",
                    }
                }
            },
        )

    async def runtime(request, row):
        return row.get("runtime_payload") or dict(
            row["payload"],
            stage="running",
            receipt_id="fixture-runtime-receipt",
            observed_at="2026-11-24T00:00:00Z",
        )

    _mock_remote_http(monkeypatch, respond)
    monkeypatch.setattr(outbox, "_runtime_payload", runtime)
    assert await outbox.retry_delivery_receipts(request, "current-token") == {
        "installed_reported": int(stage == "running"),
        "runtime_reported": 0,
        "pending": 1,
    }
    unknown = json.loads(path.read_text())
    assert unknown["payload"] == original["payload"]
    assert unknown["owner"] == original["owner"] == "tenant:1"
    assert unknown["ticket_id"] == original["ticket_id"] == 9
    assert unknown["installed_reported"] is (stage == "running")
    assert unknown["runtime_reported"] is False
    assert unknown["last_error"] == "DeliveryRemoteError"
    if stage == "running":
        assert unknown["runtime_payload"] == sent[-1]

    assert await outbox.retry_delivery_receipts(request, "current-token") == {
        "installed_reported": int(stage == "installed"),
        "runtime_reported": 1,
        "pending": 0,
    }
    retried = [payload for payload in sent if payload["stage"] == stage]
    assert len(retried) == 2 and retried[0] == retried[1]
    assert len(sent) == 3 and len(accepted) == 2
    complete = json.loads(path.read_text())
    assert complete["payload"] == original["payload"]
    assert complete["runtime_payload"] == accepted["fixture-runtime-receipt"]
    assert complete["installed_reported"] is True
    assert complete["runtime_reported"] is True
    assert "last_error" not in complete
    assert await outbox.retry_delivery_receipts(request, "current-token") == {
        "installed_reported": 0,
        "runtime_reported": 0,
        "pending": 0,
    }
    assert len(sent) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, TypeError, AttributeError, KeyError])
async def test_unclassified_programming_error_is_not_saved_as_retryable_receipt(
    pending, monkeypatch, error_type
):
    request, root = pending
    path = next(root.glob("mod-delivery-receipts/*/*.json"))
    before = path.read_bytes()
    error = error_type("synthetic programming failure")

    def fail(remote_request):
        raise error

    _mock_remote_http(monkeypatch, fail)
    with pytest.raises(error_type) as raised:
        await outbox.retry_delivery_receipts(request, "current-token")
    assert raised.value is error
    assert path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionError, DeliveryRemoteError])
async def test_response_loss_retries_same_install_id_and_body(pending, monkeypatch, failure):
    request, root = pending
    sent = []

    def post(request):
        assert request.method == "POST"
        assert request.url.path == "/api/customer-service/custom-deliveries/9/installed"
        assert request.headers["Authorization"] == "Bearer current-token"
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            if failure is ConnectionError:
                raise httpx.ReadError("response lost", request=request)
            return httpx.Response(503, json={"detail": "receipt response unavailable"})
        return httpx.Response(
            200,
            json={
                "receipt": {
                    "record": {
                        "receipt_id": sent[-1]["receipt_id"],
                        "stage": sent[-1]["stage"],
                        "verified": False,
                    }
                }
            },
        )

    async def no_runtime(request, row):
        return None

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(post), **kwargs)
    )
    monkeypatch.setattr(outbox, "_runtime_payload", no_runtime)
    assert (await outbox.retry_delivery_receipts(request, "current-token"))["pending"] == 1
    assert (await outbox.retry_delivery_receipts(request, "current-token"))[
        "installed_reported"
    ] == 1
    assert sent[0] == sent[1]
    row = json.loads(next(root.glob("mod-delivery-receipts/*/*.json")).read_text())
    assert row["installed_reported"] is True
    assert row["runtime_reported"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, TypeError])
@pytest.mark.parametrize(
    "retry", [outbox.retry_delivery_receipts, outbox.retry_delivery_receipts_best_effort]
)
async def test_programming_error_surfaces_without_marking_receipt(
    pending, monkeypatch, retry, error_type
):
    request, root = pending
    path = next(root.glob("mod-delivery-receipts/*/*.json"))
    original = path.read_bytes()
    error = error_type("invalid internal contract")

    async def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", broken
    )
    with pytest.raises(error_type) as caught:
        await retry(request, "current-token")
    assert caught.value is error
    row = json.loads(path.read_text())
    assert row["installed_reported"] is False and row["runtime_reported"] is False
    assert "last_error" not in row
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_unverified_server_runtime_stays_pending_until_verified(pending, monkeypatch):
    request, _ = pending
    verified = False

    async def post(token, path, *, method, payload):
        return {
            "receipt": {
                "record": {
                    "receipt_id": payload["receipt_id"],
                    "stage": payload["stage"],
                    "verified": verified and payload["stage"] == "running",
                }
            }
        }

    async def runtime(request, row):
        return dict(row["payload"], stage="running", receipt_id="stable-runtime-id")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", runtime)
    first = await outbox.retry_delivery_receipts(request, "current-token")
    assert first == {"installed_reported": 1, "runtime_reported": 0, "pending": 1}
    verified = True
    second = await outbox.retry_delivery_receipts(request, "current-token")
    assert second == {"installed_reported": 0, "runtime_reported": 1, "pending": 0}


@pytest.mark.asyncio
async def test_account_switch_does_not_report_other_owners_grant(pending, monkeypatch):
    request, _ = pending
    monkeypatch.setattr(
        "app.application.tenant_workspace_prefs.resolve_workspace_owner_id",
        lambda request, user: "tenant:2",
    )

    async def unexpected(*args, **kwargs):
        pytest.fail("another owner's receipt must not be sent")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", unexpected
    )
    assert await outbox.retry_delivery_receipts(request, "account-two-token") == {
        "installed_reported": 0,
        "runtime_reported": 0,
        "pending": 0,
    }


@pytest.mark.asyncio
async def test_business_failure_is_reported_once_to_original_ticket_without_runtime_success(
    pending, monkeypatch
):
    request, root = pending
    sent = []

    async def post(token, path, *, method, payload):
        sent.append((path, copy.deepcopy(payload)))
        return {
            "receipt": {
                "record": {
                    "receipt_id": payload["receipt_id"],
                    "stage": payload["stage"],
                    "verified": False,
                    "failure_recorded": payload["stage"] == "verification_failed",
                }
            }
        }

    async def failed_runtime(request, row):
        return dict(row["payload"], stage="verification_failed", receipt_id="failed-runtime-id")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", failed_runtime)
    result = await outbox.retry_delivery_receipts(request, "current-token")
    assert result["runtime_reported"] == 0
    assert result["pending"] == 0
    assert len(sent) == 2
    assert all(path == "/api/customer-service/custom-deliveries/9/installed" for path, _ in sent)
    await outbox.retry_delivery_receipts(request, "current-token")
    assert len(sent) == 2
    row = json.loads(next(root.glob("mod-delivery-receipts/*/*.json")).read_text())
    assert row["failure_reported"] is True
    assert row["runtime_reported"] is False


@pytest.mark.asyncio
async def test_concurrent_refresh_does_not_resend_inflight_receipt_or_change_body(
    pending, monkeypatch
):
    import asyncio

    request, _ = pending
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def post(token, path, *, method, payload):
        sent.append(copy.deepcopy(payload))
        entered.set()
        await release.wait()
        return {}

    async def no_runtime(request, row):
        return None

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", no_runtime)
    task = asyncio.create_task(outbox.retry_delivery_receipts(request, "token"))
    await entered.wait()
    assert (await outbox.retry_delivery_receipts(request, "token"))["pending"] == 1
    assert len(sent) == 1
    release.set()
    await task


@pytest.mark.asyncio
async def test_corrupt_row_does_not_stop_other_durable_receipts(pending, monkeypatch):
    request, root = pending
    directory = next(root.glob("mod-delivery-receipts/*"))
    (directory / "corrupt.json").write_text("{not-json")

    async def post(token, path, *, method, payload):
        return {"record": {"receipt_id": payload["receipt_id"], "stage": payload["stage"]}}

    async def no_runtime(*args):
        return None

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", no_runtime)
    result = await outbox.retry_delivery_receipts(request, "token")
    assert result == {"installed_reported": 1, "runtime_reported": 0, "pending": 2}
    assert (directory / "corrupt.json").read_text() == "{not-json"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_ticket", [None, [], {}, True, False, 0, -1, 1.5, "bad", "0", "-1"])
@pytest.mark.parametrize("valid_ticket", [9, "9"])
async def test_invalid_ticket_id_isolated_without_resending_valid_receipt(
    pending, monkeypatch, invalid_ticket, valid_ticket
):
    request, root = pending
    directory = next(root.glob("mod-delivery-receipts/*"))
    valid_path = next(directory.glob("*.json"))
    valid_row = json.loads(valid_path.read_text())
    valid_row["ticket_id"] = valid_ticket
    outbox._save(valid_path, valid_row)

    corrupt_path = directory / ("!corrupt-" + valid_path.name)
    corrupt_row = copy.deepcopy(valid_row)
    corrupt_row["ticket_id"] = invalid_ticket
    outbox._save(corrupt_path, corrupt_row)
    original = corrupt_path.read_bytes()
    assert corrupt_path.name < valid_path.name

    sent = []

    async def post(token, path, *, method, payload):
        assert method == "POST"
        assert path == "/api/customer-service/custom-deliveries/9/installed"
        sent.append(payload["stage"])
        return {
            "record": {
                "receipt_id": payload["receipt_id"],
                "stage": payload["stage"],
                "verified": payload["stage"] == "running",
            }
        }

    async def runtime(request, row):
        return dict(row["payload"], stage="running", receipt_id="stable-runtime-id")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", runtime)
    assert await outbox.retry_delivery_receipts(request, "token") == {
        "installed_reported": 1,
        "runtime_reported": 1,
        "pending": 1,
    }
    assert corrupt_path.read_bytes() == original
    assert json.loads(valid_path.read_text())["runtime_reported"] is True
    assert await outbox.retry_delivery_receipts(request, "token") == {
        "installed_reported": 0,
        "runtime_reported": 0,
        "pending": 1,
    }
    assert sent == ["installed", "running"]
    assert corrupt_path.read_bytes() == original


@pytest.mark.asyncio
async def test_saved_grant_without_installation_never_claims_installed(pending, monkeypatch):
    request, _ = pending
    monkeypatch.setattr(
        "app.infrastructure.mods.install_receipts.read_verified_install", lambda _: None
    )

    async def unexpected(*args, **kwargs):
        pytest.fail("a grant is not installed-package evidence")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", unexpected
    )
    assert await outbox.retry_delivery_receipts(request, "token") == {
        "installed_reported": 0,
        "runtime_reported": 0,
        "pending": 1,
    }


@pytest.mark.asyncio
async def test_revoked_probe_entitlement_stays_pending_and_does_not_trigger_rework(
    pending, monkeypatch
):
    from fastapi import HTTPException

    request, _ = pending
    sent = []

    async def post(token, path, *, method, payload):
        sent.append(payload["stage"])
        return {}

    async def denied(*args):
        raise HTTPException(403, "entitlement revoked")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", denied)
    assert (await outbox.retry_delivery_receipts(request, "token"))["pending"] == 1
    assert sent == ["installed"]


@pytest.mark.asyncio
async def test_fresh_download_after_reported_failure_has_new_immutable_receipts(pending, monkeypatch):
    request, root = pending
    old_path = next(root.glob("mod-delivery-receipts/*/*.json"))
    old = json.loads(old_path.read_text())
    old["installed_reported"] = True
    old["failure_reported"] = True
    old["runtime_payload"] = {"stage": "verification_failed", "receipt_id": "original-failure"}
    outbox._save(old_path, old)
    before = old_path.read_bytes()
    grant = dict(
        owner="tenant:1",
        ticket_id=9,
        artifact_kind="module",
        artifact_id="fixture-mod",
        version="1.1.0",
        package_sha256="b" * 64,
        receipt_token="new-server-delivery-grant",
    )
    new_id = outbox.record_installed_delivery(**grant)
    assert new_id != old["payload"]["receipt_id"].removesuffix(":installed")
    assert outbox.record_installed_delivery(**grant) == new_id
    assert old_path.read_bytes() == before
    sent = []

    async def post(token, path, *, method, payload):
        sent.append(payload.copy())
        return {
            "record": {
                "receipt_id": payload["receipt_id"],
                "stage": payload["stage"],
                "verified": payload["stage"] == "running",
            }
        }

    async def runtime(request, row):
        return dict(row["payload"], stage="running", receipt_id=new_id + ":running")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", runtime)
    assert await outbox.retry_delivery_receipts(request, "token") == {
        "installed_reported": 1,
        "runtime_reported": 1,
        "pending": 0,
    }
    assert [row["stage"] for row in sent] == ["installed", "running"]
    assert all(row["receipt_token"] == grant["receipt_token"] for row in sent)
    assert old_path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("installed_reported", [False, True])
async def test_fresh_grant_recovers_when_unconfirmed_old_grant_expires(
    pending, monkeypatch, installed_reported
):
    from fastapi import HTTPException

    request, root = pending
    old_path = next(root.glob("mod-delivery-receipts/*/*.json"))
    old = json.loads(old_path.read_text())
    old["installed_reported"] = installed_reported
    outbox._save(old_path, old)
    before = old_path.read_bytes()
    grant = dict(
        owner="tenant:1",
        ticket_id=9,
        artifact_kind="module",
        artifact_id="fixture-mod",
        version="1.1.0",
        package_sha256="b" * 64,
        receipt_token="fresh-server-grant",
    )
    new_id = outbox.record_installed_delivery(**grant)
    assert new_id != old["payload"]["receipt_id"].removesuffix(":installed")
    new_path = old_path.parent / (new_id + ".json")
    new_before = new_path.read_bytes()
    assert outbox.record_installed_delivery(**grant) == new_id
    assert new_path.read_bytes() == new_before
    assert old_path.read_bytes() == before
    accepted = []

    async def post(token, path, *, method, payload):
        if payload["receipt_token"] != grant["receipt_token"]:
            raise HTTPException(409, "old grant no longer retained")
        accepted.append(payload.copy())
        return {
            "record": {
                "receipt_id": payload["receipt_id"],
                "stage": payload["stage"],
                "verified": payload["stage"] == "running",
            }
        }

    async def runtime(request, row):
        payload = row["payload"]
        return dict(
            payload,
            stage="running",
            receipt_id=payload["receipt_id"].removesuffix(":installed") + ":running",
        )

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", post
    )
    monkeypatch.setattr(outbox, "_runtime_payload", runtime)
    assert await outbox.retry_delivery_receipts(request, "token") == {
        "installed_reported": 1,
        "runtime_reported": 1,
        "pending": 1,
    }
    assert [row["stage"] for row in accepted] == ["installed", "running"]
    assert all(row["receipt_token"] == grant["receipt_token"] for row in accepted)
    assert json.loads(new_path.read_text())["runtime_reported"] is True
    retained = json.loads(old_path.read_text())
    assert retained["payload"] == old["payload"]
    assert retained["runtime_reported"] is False


@pytest.mark.asyncio
async def test_legacy_global_employee_grant_does_not_claim_installation(pending, monkeypatch):
    request, root = pending
    path = next(root.glob("mod-delivery-receipts/*/*.json"))
    row = json.loads(path.read_text())
    row["payload"]["artifact_kind"] = "employee"
    outbox._save(path, row)

    async def unexpected(*args, **kwargs):
        pytest.fail("legacy global employee grant is not owner-scoped installation proof")

    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", unexpected
    )
    assert await outbox.retry_delivery_receipts(request, "current-token") == {
        "installed_reported": 0,
        "runtime_reported": 0,
        "pending": 1,
    }
    saved = json.loads(path.read_text())
    assert saved["last_error"] == "private_employee_runtime_mod_required"
    assert saved["payload"] == row["payload"]
    assert saved["installed_reported"] is False


@pytest.mark.asyncio
async def test_install_waits_for_receipt_refresh_lock(pending, monkeypatch):
    from app.infrastructure.mods.state_lock import state_lock

    _, root = pending
    directory = next(root.glob("mod-delivery-receipts/*"))
    attempted = asyncio.Event()
    loop = asyncio.get_running_loop()
    record = outbox.record_installed_delivery

    def observed_record(**grant):
        try:
            return record(**grant)
        except BlockingIOError:
            loop.call_soon_threadsafe(attempted.set)
            raise

    monkeypatch.setattr(outbox, "record_installed_delivery", observed_record)
    with state_lock(directory):
        install = asyncio.create_task(
            outbox.wait_to_record_installed_delivery(
                owner="tenant:1",
                ticket_id=10,
                artifact_kind="module",
                artifact_id="new-mod",
                version="1.0",
                package_sha256="d" * 64,
                receipt_token="new-grant-token",
            )
        )
        await asyncio.wait_for(attempted.wait(), timeout=5)
        assert not install.done()
    identity = await asyncio.wait_for(install, timeout=5)
    assert json.loads((directory / (identity + ".json")).read_text())["ticket_id"] == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_position", [0, 1])
async def test_bounded_retry_rotates_after_timeout_and_preserves_written_progress(
    pending, monkeypatch, slow_position
):
    request, root = pending
    outbox.record_installed_delivery(
        owner="tenant:1",
        ticket_id=10,
        artifact_kind="module",
        artifact_id="other-mod",
        version="1.1.0",
        package_sha256="b" * 64,
        receipt_token="other-signed-grant",
    )
    paths = sorted(root.glob("mod-delivery-receipts/*/*.json"))
    original = [json.loads(path.read_text())["payload"] for path in paths]
    slow, fast = original[slow_position], original[1 - slow_position]
    sent = []
    stalled = True

    async def remote(token, endpoint, *, method, payload):
        assert token == "account-token"
        assert payload in original
        sent.append(payload)
        if stalled and payload == slow:
            await asyncio.Event().wait()
        return {"record": {"receipt_id": payload["receipt_id"], "stage": payload["stage"]}}

    async def no_runtime(request, row):
        return None

    monkeypatch.setattr(outbox, "_INTERACTIVE_RETRY_SECONDS", 0.1)
    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.custom_delivery_remote_json", remote
    )
    monkeypatch.setattr(outbox, "_runtime_payload", no_runtime)
    first = await outbox.retry_delivery_receipts_best_effort(request, "account-token")
    assert first["installed_reported"] == slow_position
    assert first["incomplete"] == 1
    assert first["pending"] >= 1
    assert json.loads(paths[slow_position].read_text())["installed_reported"] is False

    # Login resolves the account again. The cursor is recovered from its on-disk outbox.
    second = await outbox.retry_delivery_receipts_for_session("renewed-session", "account-token")
    assert first["installed_reported"] + second["installed_reported"] == 1
    assert second["incomplete"] == 1
    assert sent.count(fast) == 1
    assert json.loads(paths[1 - slow_position].read_text())["installed_reported"] is True
    assert json.loads(paths[slow_position].read_text())["payload"] == slow

    stalled = False
    final = await outbox.retry_delivery_receipts(request, "account-token")
    assert final["installed_reported"] == 1
    assert sent.count(fast) == 1
    assert all(json.loads(path.read_text())["installed_reported"] for path in paths)
