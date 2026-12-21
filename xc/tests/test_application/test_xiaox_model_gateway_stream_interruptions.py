"""A lost Responses stream must preserve its original reservation and tool fence."""

import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anyio
import httpx
import pytest

from app.infrastructure.billing import model_usage as ledger
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import use_model_transport
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post


def frame(data):
    return f"data: {json.dumps(data)}\n\n".encode()


@pytest.mark.parametrize("after_output", [False, True])
@pytest.mark.parametrize(
    "ending",
    ["eof", "premature_done", "read_error", "read_timeout", "event_timeout", "inference_deadline"],
)
def test_interrupted_stream_preserves_one_original_request(
    gateway, monkeypatch, after_output, ending
):
    client, store, calls, response, app = gateway
    event_timeout = "1" if ending == "inference_deadline" else "0.1"
    monkeypatch.setenv("XCAGI_MODEL_FIRST_EVENT_TIMEOUT_SEC", event_timeout)
    monkeypatch.setenv("XCAGI_MODEL_STREAM_IDLE_TIMEOUT_SEC", event_timeout)
    drained = []

    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            if after_output:
                yield frame(
                    {"type": "response.created", "response": {**response, "status": "in_progress"}}
                )
                yield frame(
                    {
                        "type": "response.output_item.added",
                        "item": {
                            "type": "function_call",
                            "name": "mcp__xcmax__request_input",
                            "call_id": "held-call",
                            "arguments": "{}",
                        },
                    }
                )
            if ending == "premature_done":
                yield b"data: [DONE]\n\n"
                drained.append(True)
            elif ending == "read_error":
                raise httpx.RemoteProtocolError("private transport detail")
            elif ending == "read_timeout":
                raise httpx.ReadTimeout("private transport detail")
            elif ending in {"event_timeout", "inference_deadline"}:
                for _ in range(25):
                    yield b": heartbeat\n\n"
                    await anyio.sleep(0.02)
                drained.append(True)

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Interrupted()
        )

    use_model_transport(app, handler)
    with monkeypatch.context() as lease:
        if ending == "inference_deadline":
            lease.setitem(store.binding.metadata, "deadline_at", time.time() + 0.25)
        result = post(client, stream=True)
    assert result.status_code == 200
    assert '"code": "model_stream_interrupted"' in result.text
    assert "private transport detail" not in result.text and "held-call" not in result.text
    assert not drained
    (row,) = store.binding.metadata["model_requests"].values()
    assert row["state"] == "unknown" and store.binding.metadata["model_reconciliation_required"]
    diagnostic = row["diagnostic"]
    assert diagnostic["failure_kind"] == "model_stream_interrupted"
    assert diagnostic["stream_end_reason"] == ending
    assert diagnostic["stream_phase"] == ("stream_idle" if after_output else "first_event")
    assert diagnostic["stream_frame"] == (2 if after_output else 0)
    assert diagnostic["output_started"] is after_output
    assert diagnostic["outcome"] == "unknown" and diagnostic["recovery_action"] == "reconcile"
    assert diagnostic["retryable"] is False
    if ending == "read_timeout":
        assert diagnostic["request_phase"] == "read"
    assert post(client, stream=True).status_code == 409 and len(calls) == 1
    assert not store.run.llm_calls and ledger.get_model_wallet("71")["balance_units"] == 68


def test_sse_heartbeat_after_event_id_preserves_terminal_receipt(gateway):
    client, store, calls, response, app = gateway
    created = {"type": "response.created", "response": {**response, "status": "in_progress"}}
    completed = {"type": "response.completed", "response": response}

    def handler(request):
        calls.append(request)
        content = b"id: upstream-1\n" + frame(created) + b": heartbeat\n\n" + frame(completed)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

    use_model_transport(app, handler)
    result = post(client, stream=True)
    assert '"type": "response.completed"' in result.text and '"type": "error"' not in result.text
    (row,) = store.binding.metadata["model_requests"].values()
    assert row["state"] == "completed"
    assert len(calls) == len(store.run.llm_calls) == 1
    assert ledger.get_model_wallet("71")["balance_units"] == 98


@pytest.mark.parametrize("stream,truncated_http_body", [(True, True), (True, False), (False, True)])
def test_real_socket_closes_during_model_response(gateway, stream, truncated_http_body):
    client, store, _, response, app = gateway
    paths = []
    content = (
        frame({"type": "response.created", "response": {**response, "status": "in_progress"}})
        if stream
        else b'{"id":"resp_1",'
    )

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            if truncated_http_body:
                self.send_header("Content-Length", str(len(content) + 100))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        worker = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
        )
        worker.start()
        try:
            route = replace(
                app.state.xiaox_model_route, base_url=f"http://127.0.0.1:{server.server_port}/v1"
            )
            app.state.xiaox_model_route = route
            store.binding.metadata["runtime_config"] = route.runtime_identity()
            app.state.xiaox_http_client_factory = httpx.AsyncClient
            result = post(client, stream=stream)
            if stream:
                assert '"type": "response.created"' in result.text
                assert '"code": "model_stream_interrupted"' in result.text
            else:
                assert result.status_code == 502
            (row,) = store.binding.metadata["model_requests"].values()
            assert row["diagnostic"]["failure_kind"] == "model_stream_interrupted"
            assert row["diagnostic"]["stream_phase"] == (
                "stream_idle" if stream else "response_body"
            )
            assert row["diagnostic"]["stream_end_reason"] == (
                "read_error" if truncated_http_body else "eof"
            )
            assert row["diagnostic"]["recovery_action"] == "reconcile"
            assert row["state"] == "unknown"
            assert post(client, stream=stream).status_code == 409
            assert paths == ["/v1/responses"] and not store.run.llm_calls
        finally:
            server.shutdown()
            worker.join(timeout=2)


def test_json_read_timeout_after_accepted_headers_records_original_failure(gateway):
    client, store, calls, _, app = gateway

    class TimeoutBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"id":'
            raise httpx.ReadTimeout("private transport detail")

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200, headers={"content-type": "application/json"}, stream=TimeoutBody()
        )

    use_model_transport(app, handler)
    result = post(client)
    assert result.status_code == 502 and "private transport detail" not in result.text
    (row,) = store.binding.metadata["model_requests"].values()
    diagnostic = row["diagnostic"]
    assert diagnostic["failure_kind"] == "model_stream_interrupted"
    assert (
        diagnostic["stream_phase"] == "response_body" and diagnostic["error_type"] == "ReadTimeout"
    )
    assert diagnostic["stream_end_reason"] == "read_timeout" and diagnostic["retryable"] is False
    assert diagnostic["request_phase"] == "read"
    assert diagnostic["recovery_action"] == "reconcile" and row["state"] == "unknown"
    assert post(client).status_code == 409 and len(calls) == 1
    assert not store.run.llm_calls and ledger.get_model_wallet("71")["balance_units"] == 68
