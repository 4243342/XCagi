"""Verify host receipt replay against the explicitly supplied store package using ASGI and SQLite."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.application import mod_delivery_receipt_outbox as outbox
from scripts.dev.modstore_contract import contract_root
from tests.test_application.test_mod_delivery_receipt_outbox import pending as pending


@pytest.fixture
def store_checkout(monkeypatch, tmp_path):
    root = contract_root()
    assert (root / "modstore_server/customer_service_delivery_api.py").is_file(), root
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setenv("MODSTORE_PYTEST_USE_SQLITE", "1")
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "store.sqlite"))
    from modstore_server import customer_service_delivery_api

    assert Path(customer_service_delivery_api.__file__).resolve().is_relative_to(root)
    return customer_service_delivery_api


@pytest.mark.asyncio
async def test_response_loss_and_release_verification_across_store_and_host(
    pending, store_checkout, monkeypatch
):
    from modstore_server import customer_delivery_receipts
    from modstore_server.db.identity import User
    from modstore_server.models_cs import CustomerServiceSession, CustomerServiceTicket

    service = store_checkout
    request, root = pending
    receipt_file = next(root.glob("mod-delivery-receipts/*/*.json"))
    initial = json.loads(receipt_file.read_text())
    install = initial["payload"]
    grant = {
        "owner_user_id": 1,
        "generation": "g1",
        "token": install["receipt_token"],
        "kind": "module",
        "id": install["artifact_id"],
        "version": install["installed_version"],
        "package_sha256": install["package_sha256"],
        "runtime_files_sha256": "c" * 64,
        "verification_case_id": "business-case",
    }
    evidence = {
        "acceptance_status": "accepted",
        "delivery_generation": "g1",
        "download_grants": [grant],
        "delivery_artifacts": [{"kind": "module", "id": install["artifact_id"]}],
    }
    engine = create_engine("sqlite:///" + str(root / "store.sqlite"))
    for model in (User, CustomerServiceSession, CustomerServiceTicket):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(id=1, username="local-fixture", password_hash="no-login"))
        db.flush()
        db.add(CustomerServiceSession(id=1, user_id=1))
        db.flush()
        db.add(
            CustomerServiceTicket(
                id=9,
                user_id=1,
                session_id=1,
                ticket_no="test-ticket-9",
                intent="custom_delivery",
                submitter_type="customer",
                evidence_json=json.dumps(evidence),
            )
        )
        db.commit()

    def store_events():
        with Session(engine) as db:
            return json.loads(db.get(CustomerServiceTicket, 9).evidence_json)["receipt_events"]

    def get_session():
        with Session(engine) as db:
            yield db

    def authenticated(request: Request):
        assert request.headers["authorization"] == "Bearer local-only"
        return SimpleNamespace(id=1, is_admin=False)

    web = FastAPI()
    web.include_router(service.router, prefix="/api/customer-service")
    web.dependency_overrides[service.get_db] = get_session
    web.dependency_overrides[service._get_current_user] = authenticated

    # Runtime probe and host-release identity are local fixture inputs.
    async def runtime(request, row):
        observed = {
            "case_id": "business-case",
            "passed": True,
            "observed_at": "2026-11-01T00:00:00Z",
            "observations": {"case_count": 1},
        }
        proof = dict(observed, evidence_sha256=outbox._digest(observed))
        return dict(
            row["payload"],
            stage="running",
            receipt_id="case-verified-running",
            runtime_files_sha256="c" * 64,
            business_verification=proof,
        )

    ledger = {}
    monkeypatch.setattr(outbox, "_runtime_payload", runtime)
    monkeypatch.setattr(customer_delivery_receipts, "trusted_host_release", ledger.get)
    monkeypatch.setattr(
        "app.application.market_account._market_api_base_url", lambda: "https://test.invalid"
    )
    client_class = httpx.AsyncClient
    asgi = httpx.ASGITransport(app=web)
    sends, responses = [], []

    async def send(request):
        sends.append(json.loads(request.content))
        response = await asgi.handle_async_request(request)
        await response.aread()
        assert response.status_code == 200, response.text
        responses.append(response.json()["receipt"])
        if len(sends) == 1:
            raise httpx.ReadError("fixture response lost after commit", request=request)
        return response

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(send), **kwargs),
    )
    first = await outbox.retry_delivery_receipts(request, "local-only")
    assert first == {"installed_reported": 0, "runtime_reported": 0, "pending": 1}
    assert len(store_events()) == 1
    assert store_events()[0]["verified"] is False
    assert json.loads(receipt_file.read_text())["installed_reported"] is False
    second = await outbox.retry_delivery_receipts(request, "local-only")
    assert second == {"installed_reported": 1, "runtime_reported": 0, "pending": 1}
    assert sends[0] == sends[1] and responses[1]["replayed"]
    assert [event["stage"] for event in store_events()] == ["installed", "running"]
    assert store_events()[-1]["blocker"] == "host_release_provenance_unverified"
    ledger["a" * 40] = {"git_sha": "a" * 40, "source_ref": "main"}
    third = await outbox.retry_delivery_receipts(request, "local-only")
    assert third == {"installed_reported": 0, "runtime_reported": 1, "pending": 0}
    assert sends[2] == sends[3]
    assert len(store_events()) == 2 and store_events()[-1]["verified"] is True
