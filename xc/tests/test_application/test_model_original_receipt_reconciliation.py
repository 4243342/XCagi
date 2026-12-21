"""Original Responses readback is bounded, owner-bound and never a replay."""

import copy

import httpx
import pytest

from app.infrastructure.billing import model_usage as ledger
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post
from tests.test_application.test_xiaox_model_gateway_settlement import (
    market_gateway as market_gateway,
)


def _original_billing_receipt(key, usage):
    return {
        "schema": "xcmax.responses-billing.v1",
        "provider": "enterprise",
        "model": "local-agent",
        "key_source": "platform",
        "config_revision": "rev-1",
        "client_request_id": key,
        "request_id": "original-platform-request",
        "hold_no": "original-hold",
        "billed": True,
        "charge_amount": "0.02",
        "billing_status": "settled",
        "usage": usage,
    }


@pytest.mark.parametrize(
    "change",
    [
        "inventory_job_id",
        "inventory_input_digest",
        "inventory_response",
        "inventory_response_digest",
    ],
)
def test_repository_preserves_original_inventory_checkpoint(gateway, change):
    from app.application.agent_orchestrator.run_model_support import preserve_model_requests
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    _, store, *_ = gateway
    run = store.run
    body = {"id": "original"}
    run.metadata["xiaox_runtime"]["model_requests"] = {
        "original-request": {
            "state": "completed",
            "inventory_job_id": "original-job",
            "inventory_input_digest": "original-input",
            "inventory_response": body,
            "inventory_response_digest": canonical_digest(body),
        },
    }
    update = copy.deepcopy(run)
    entry = update.metadata["xiaox_runtime"]["model_requests"]["original-request"]
    entry[change] = {"id": "new"} if change == "inventory_response" else "changed"
    with pytest.raises(ValueError, match="cannot change"):
        preserve_model_requests(update, run, compare_and_swap=True)


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "execution_context",
        "existing_execution_context",
        "settling",
        "foreign_request",
        "different_response_id",
        "different_observed_model",
        "different_terminal_digest",
        "fallback_used",
        "_fallback_used",
        "conflicting_verification_digest",
        "changed_config",
        "missing_usage",
        "unverified_attempts",
        "context_rejection",
        "unreleased_context_rejection",
        "zero_usage_missing_receipt",
        "zero_usage_missing_hold",
        "active_during_settlement",
    ],
)
def test_original_market_receipt_reconciles_once_without_model_or_tool_replay(
    market_gateway, monkeypatch, defect
):
    from app.application.market_llm.protocols import Connection
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    client, store, calls, response, app, control = market_gateway
    control["status"] = 503
    assert post(client, model="enterprise/local-agent").status_code == 502
    key, original = next(iter(store.binding.metadata["model_requests"].items()))
    store.run.status = "blocked"
    execution_context = defect in {"execution_context", "existing_execution_context"}
    original.update(
        purpose="execution" if execution_context else "verification",
        verification_job_id="original-review",
        verification_input_digest="original-evidence",
    )
    prior_observation = {
        "basis": "responses.usage.input_tokens",
        "count": response["usage"]["input_tokens"],
        "observed_at": 2,
    }
    if defect == "existing_execution_context":
        original["_context_input_receipt"] = prior_observation.copy()
    receipt = _original_billing_receipt(key, response["usage"])
    if defect == "foreign_request":
        receipt["client_request_id"] = "another-request"
    if defect == "changed_config":
        receipt["config_revision"] = "different-revision"
    payload = {**response, "xcagi": receipt}
    if defect == "different_response_id":
        original["provider_response_id"] = "original-response-id"
    if defect == "different_observed_model":
        original["observed_model"] = "different-deployment"
    if defect == "different_terminal_digest":
        original["provider_response_digest"] = "different-terminal"
    if defect in {"fallback_used", "_fallback_used"}:
        payload[defect] = True
    if defect == "conflicting_verification_digest":
        original["verification_response_digest"] = "different-verification-response"
    if defect in {"zero_usage_missing_receipt", "zero_usage_missing_hold"}:
        payload["usage"] = receipt["usage"] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
        }
        receipt.update(billed=False, charge_amount="0.00")
        if defect == "zero_usage_missing_receipt":
            payload.pop("xcagi")
        else:
            receipt.pop("hold_no")
    if defect == "missing_usage":
        payload.pop("usage")
    headers = {"X-XCMax-Upstream-Attempts": "1", "X-XCMax-Upstream-Fallbacks": "0"}
    if defect == "unverified_attempts":
        headers.clear()
    reads = []
    real_client = httpx.Client

    def read(request):
        reads.append(request)
        assert request.method == "GET" and request.url.path.endswith("/" + key)
        assert request.headers["authorization"] == "Bearer original-account-session"
        if defect == "settling":
            return httpx.Response(200, json={"state": "settling", "client_request_id": key})
        if defect in {"context_rejection", "unreleased_context_rejection"}:
            return httpx.Response(
                200,
                json={
                    "state": "completed",
                    "client_request_id": key,
                    "rejection": {
                        "code": "CODEX_UPSTREAM_CONTEXT_LIMIT",
                        "provider": "enterprise",
                        "model": "local-agent",
                        "response_model": response["model"],
                        "key_source": "platform",
                        "config_revision": "rev-1",
                        "billing_status": "released" if defect == "context_rejection" else "held",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "state": "completed",
                "client_request_id": key,
                "response": payload,
                "headers": headers,
            },
        )

    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda owner: Connection("http://127.0.0.1:9876", "original-account-session", None, 5),
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
    )
    if defect == "active_during_settlement":
        from app.infrastructure.billing import model_reservation

        record = model_reservation.record_platform_model_usage

        def activate_after_ledger(**kwargs):
            settled = record(**kwargs)
            store.binding.metadata["coordinator_active"] = True
            return settled

        monkeypatch.setattr(model_reservation, "record_platform_model_usage", activate_after_ledger)
    reconcile_model_receipts(store, store.run)
    first_receipt = copy.deepcopy(original)
    reconcile_model_receipts(store, store.run)
    assert original == first_receipt
    assert len(reads) == 1 and len(calls) == 1
    assert store.run.status == "blocked" and not store.run.tool_calls
    if defect == "context_rejection":
        assert original["state"] == "failed"
        assert not store.binding.metadata["model_reconciliation_required"]
        assert original["diagnostic"]["failure_kind"] == "model_input_over_budget"
        assert "verification_response" not in original
        assert original["verification_job_id"] == "original-review"
        assert original["verification_input_digest"] == "original-evidence"
    elif defect and not execution_context:
        assert (
            original["state"] == "unknown"
            and store.binding.metadata["model_reconciliation_required"]
        )
        assert not store.run.llm_calls
        assert "verification_response" not in original
        if defect == "settling":
            assert original["gateway_receipt_state"] == "settling"
    else:
        assert original["state"] == "completed"
        assert not store.binding.metadata["model_reconciliation_required"]
        assert original["reconciled_response"]["xcagi"]["client_request_id"] == key
        assert original["gateway_receipt_state"] == "completed"
        assert original["provider_response_id"] == payload["id"]
        if execution_context:
            from app.application.agent_orchestrator.trace_payloads import runtime_model_observation

            observation = runtime_model_observation(store.run)["context_capacity"]
            assert observation["request_id"] == key
            assert observation["recent_input"] == response["usage"]["input_tokens"]
            assert observation["window_capacity"] == 32000
            assert observation["status"] == "observed"
            assert "verification_response" not in original
            if defect == "existing_execution_context":
                assert original["_context_input_receipt"] == prior_observation
                assert observation["observed_at"] == 2
        else:
            assert original["verification_response"] == payload
        assert original["verification_job_id"] == "original-review"
        assert original["verification_input_digest"] == "original-evidence"
        assert len(store.run.llm_calls) == 1 and store.run.metadata["reserved_cost_units"] == 0
    if defect and not execution_context:
        assert "_context_input_receipt" not in original
    assert ledger.get_model_wallet("71")["balance_units"] == 100


@pytest.mark.parametrize(
    "name,args",
    [
        ("shell", "{}"),
        ("mcp__xcmax__request_input", '{"q":1,"q":2}'),
        ("mcp__xcmax__request_input", "{"),
    ],
)
def test_invalid_reconciled_model_output_fails_once_without_retry_loop(
    market_gateway, monkeypatch, caplog, name, args
):
    from app.application.market_llm.protocols import Connection
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    client, store, calls, response, _, control = market_gateway
    control["status"] = 503
    assert post(client, model="enterprise/local-agent").status_code == 502
    key, original = next(iter(store.binding.metadata["model_requests"].items()))
    store.run.status = "blocked"
    item = {"type": "function_call", "name": name, "arguments": args, "call_id": "bad"}
    receipt = _original_billing_receipt(key, response["usage"])
    terminal = dict(response, output=[item], xcagi=receipt)
    reads = []
    real_client = httpx.Client

    def read(request):
        reads.append(request)
        assert request.method == "GET" and request.url.path.endswith("/" + key)
        return httpx.Response(
            200,
            json={
                "state": "completed",
                "client_request_id": key,
                "response": terminal,
                "headers": {
                    "X-XCMax-Upstream-Attempts": "1",
                    "X-XCMax-Upstream-Fallbacks": "0",
                },
            },
        )

    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda owner: Connection("http://127.0.0.1:9876", "original-account-session", None, 5),
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
    )
    reconcile_model_receipts(store, store.run)
    assert original["state"] == "failed"
    assert not store.binding.metadata["model_reconciliation_required"]
    assert len(reads) == 1
    assert not any("原模型请求回执尚未核对" in r.message for r in caplog.records)
    reconcile_model_receipts(store, store.run)
    assert len(reads) == 1 and len(calls) == 1
    assert len(ledger.list_model_usage_entries(run_id=store.run.run_id)) == 1


@pytest.mark.parametrize("next_state", ["receipt_missing", "settling"])
def test_missing_draft_slows_only_original_reads_and_still_settles_once(
    market_gateway, monkeypatch, next_state
):
    import time
    from types import SimpleNamespace

    from app.application.market_llm.protocols import Connection
    from app.infrastructure.xiaox import receipt_projection

    client, store, calls, response, _, control = market_gateway
    control["status"] = 503
    assert post(client, model="enterprise/local-agent").status_code == 502
    key, original = next(iter(store.binding.metadata["model_requests"].items()))
    store.run.status = "blocked"
    reads = []
    now = time.time()
    terminal = {**response, "xcagi": _original_billing_receipt(key, response["usage"])}

    def read(request):
        assert request.method == "GET" and request.url.path.endswith("/" + key)
        reads.append(now)
        state = ["receipt_missing", next_state, "completed"][len(reads) - 1]
        payload = {"client_request_id": key, "state": state}
        if state == "completed":
            payload.update(
                response=terminal,
                headers={"x-xcmax-upstream-attempts": "1", "x-xcmax-upstream-fallbacks": "0"},
            )
        return httpx.Response(200, json=payload)

    real_client = httpx.Client
    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda owner: Connection("http://127.0.0.1:9876", "original-account-session", None, 5),
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
    )
    monkeypatch.setattr(
        receipt_projection, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )

    for index, interval in enumerate([300, 300 if next_state == "receipt_missing" else 30], 1):
        receipt_projection.reconcile_model_receipts(store, store.run)
        assert original["reconciliation_after"] == now + interval
        assert original["state"] == "unknown"
        assert store.binding.metadata["model_reconciliation_required"]
        now += interval - 1
        receipt_projection.reconcile_model_receipts(store, store.run)
        assert len(reads) == index and not store.run.llm_calls
        now += 1
    events = [
        event for event in store.run.events if event.event_type == "runtime.model.receipt_pending"
    ]
    assert len(events) == (1 if next_state == "receipt_missing" else 2)
    assert "核对原请求和账务" in events[0].message
    receipt_projection.reconcile_model_receipts(store, store.run)
    now += 600
    receipt_projection.reconcile_model_receipts(store, store.run)
    assert original["state"] == original["gateway_receipt_state"] == "completed"
    assert not store.binding.metadata["model_reconciliation_required"]
    assert len(reads) == 3 and len(calls) == len(store.run.llm_calls) == 1
    assert len(ledger.list_model_usage_entries(run_id=store.run.run_id)) == 1
    assert not store.run.tool_calls


@pytest.mark.parametrize("historical", [None, "matching", "changed"])
def test_interrupted_goal_inventory_consumes_original_response_once(
    market_gateway, monkeypatch, historical
):
    from app.application.agent_runtime.goal_admission import (
        INVENTORY_HEADER,
        advance_goal_inventory,
        inventory_recovery_ready,
    )
    from app.application.market_llm.protocols import Connection
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.xiaox.model_gateway import MODEL_PATH
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts
    from tests.fixtures.xiaox_goal_review import response as model_response
    from tests.test_application.test_goal_obligation_inventory import _inventory_phase

    client, store, calls, response, _, control = market_gateway
    job = _inventory_phase(store)
    control["status"] = 503
    attempted = client.post(
        MODEL_PATH,
        headers={"authorization": "Bearer model-secret", INVENTORY_HEADER: job["job_id"]},
        json={"model": "enterprise/local-agent", **job["request"]},
    )
    assert attempted.status_code == 502
    key, original = next(iter(store.binding.metadata["model_requests"].items()))
    store.run.status = "blocked"
    receipt = _original_billing_receipt(key, response["usage"])
    output = model_response(
        {
            "obligations": [
                {
                    "source_id": "request",
                    "source": store.run.message,
                    "kind": "read",
                    "acceptance": "取得查询结果",
                }
            ],
            "unresolved": [],
        }
    )["output"]
    terminal = {**response, "output": output, "xcagi": receipt}
    reads = []

    def read(request):
        reads.append(request)
        assert request.method == "GET" and request.url.path.endswith("/" + key)
        return httpx.Response(
            200,
            json={
                "client_request_id": key,
                "state": "completed",
                "response": terminal,
                "headers": {"x-xcmax-upstream-attempts": "1", "x-xcmax-upstream-fallbacks": "0"},
            },
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda owner: Connection("http://127.0.0.1:9876", "original-account-session", None, 5),
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
    )
    assert not inventory_recovery_ready(store.run)
    reconcile_model_receipts(store, store.run)
    if historical:
        original.pop("inventory_response")
        original.pop("inventory_response_digest")
        original.pop("provider_response_digest")
        original.pop("provider_response_id")
        original["reconciliation_after"] = 0
        if historical == "changed":
            terminal["id"] = "different-original"
        assert not inventory_recovery_ready(store.run)
    reconcile_model_receipts(store, store.run)
    reconcile_model_receipts(store, store.run)
    assert len(reads) == (2 if historical else 1)
    assert len(calls) == len(store.run.llm_calls) == 1
    assert len(ledger.list_model_usage_entries(run_id=store.run.run_id)) == 1
    assert store.run.status == "blocked" and not store.run.tool_calls
    if historical == "changed":
        assert "inventory_response" not in original
        assert not inventory_recovery_ready(store.run)
    else:
        assert original["inventory_response_digest"] == canonical_digest(terminal)
        assert original["inventory_response"] == terminal
        assert inventory_recovery_ready(store.run)
        assert advance_goal_inventory(store.run, store.binding.metadata)["phase"] == "review"


@pytest.mark.parametrize(
    "defect",
    [
        "changed_endpoint",
        "missing_endpoint",
        "active_owner",
        "foreign_session",
        "malformed_state",
        "malformed_headers",
        "future_lease",
    ],
)
def test_original_receipt_guard_never_dispatches_or_releases_unknown(
    market_gateway, monkeypatch, defect
):
    import time

    from app.application.agent_runtime.configuration import RuntimeSetupError
    from app.application.market_llm.protocols import Connection
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    client, store, calls, _, _, control = market_gateway
    control["status"] = 503
    assert post(client, model="enterprise/local-agent").status_code == 502
    key, call = next(iter(store.binding.metadata["model_requests"].items()))
    if defect == "missing_endpoint":
        call.pop("receipt_endpoint")
    if defect == "active_owner":
        store.binding.metadata["coordinator_active"] = True
    if defect == "future_lease":
        call["reconciliation_after"] = time.time() + 120

    def connection(owner):
        assert owner == "71"
        if defect == "foreign_session":
            raise RuntimeSetupError("runtime_login_required", "wrong owner")
        return Connection(
            "https://other-market.example"
            if defect == "changed_endpoint"
            else "http://127.0.0.1:9876",
            "session",
            None,
            5,
        )

    reads = []

    def read(request):
        reads.append(request)
        return httpx.Response(
            200,
            json={
                "client_request_id": key,
                "state": [] if defect == "malformed_state" else "completed",
                "headers": [],
            },
        )

    original_client = httpx.Client
    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection", connection
    )
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original_client(transport=httpx.MockTransport(read), **kw)
    )
    reconcile_model_receipts(store, store.run)
    assert call["state"] == "unknown"
    assert len(calls) == 1 and not store.run.llm_calls
    assert len(reads) == (1 if defect in {"malformed_state", "malformed_headers"} else 0)


def test_quota_exhaustion_without_an_authorized_backup_never_spends_retry_calls(market_gateway):
    client, store, calls, _, _, control = market_gateway
    control.update(status=429, body={"detail": {"code": "CODEX_UPSTREAM_QUOTA_EXHAUSTED"}})
    response = post(client, model="enterprise/local-agent")
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "CODEX_UPSTREAM_QUOTA_EXHAUSTED"
    assert len(calls) == 1
    call = next(iter(store.binding.metadata["model_requests"].values()))
    assert call["state"] == "failed" and call["usage"]["total_tokens"] == 0
    assert call["diagnostic"]["failure_kind"] == "model_quota_exhausted"
    assert not store.binding.metadata["model_reconciliation_required"]


@pytest.mark.parametrize(
    "corruption",
    [
        [],
        "legacy",
        {123: {}},
        {"bad-key": []},
        {"bad-key": {"state": []}},
        {"old-key1": {"state": "unknown", "reconciliation_after": "bad"}},
        {"old-key1": {"state": "unknown", "reconciliation_after": 10**400}},
        {"old-key1": {"state": "unknown", "reconciliation_after": float("nan")}},
    ],
)
def test_invalid_historical_request_metadata_never_crashes_scan(gateway, monkeypatch, corruption):
    from app.infrastructure.xiaox.receipt_projection import reconcile_model_receipts

    _, store, calls, _, _ = gateway
    store.binding.metadata["model_requests"] = corruption
    monkeypatch.setattr(
        "app.application.agent_runtime.configuration._account_connection",
        lambda *_: pytest.fail("corrupt history cannot authorize network"),
    )
    reconcile_model_receipts(store, store.run)
    assert not calls
