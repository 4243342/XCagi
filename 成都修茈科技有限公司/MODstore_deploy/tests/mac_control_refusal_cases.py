from __future__ import annotations

import json

from modstore_server import mac_control_worker as worker
from modstore_server.db.mac_control import MacControlEvent, MacControlTask
from modstore_server.mac_control_store import accept


def assert_control_refusal(factory, para, monkeypatch, status, body, refused, request):
    import httpx

    from modstore_server.mac_control_transport import ParaClient

    calls = []

    def send(request):
        calls.append(request.url.path)
        return httpx.Response(status, json=body) if body else httpx.Response(status, text="denied")

    client = object.__new__(ParaClient)
    client.prefix = "/api/control/"
    client.client = httpx.Client(
        base_url="https://control.test", transport=httpx.MockTransport(send)
    )
    monkeypatch.setattr(para, "submit", client.submit)
    with factory() as db:
        task_id = accept(db, actor="a", key="stable-key", request=request()).id
    with client.client:
        worker.run_mac_control_sync()
        worker.run_mac_control_sync()
    assert calls == ["/api/control/tasks"]
    with factory() as db:
        row = db.get(MacControlTask, task_id)
        assert row.attempt_id and not row.para_task_id
        if refused:
            assert row.state == "failed" and row.reason == body["error"]
            assert json.loads(row.snapshot_json) == {"accepted": False}
            assert db.query(MacControlEvent).filter_by(task_id=task_id, state="failed").count() == 1
        else:
            assert row.state == "reconciling"
            assert row.reason == "dispatch_outcome_unknown_no_automatic_resubmit"
