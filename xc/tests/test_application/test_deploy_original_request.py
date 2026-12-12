"""Original admin deployment identities survive a missing acknowledgement without re-posting."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.admin_control.protocols import ErrorPolicy
from app.domain.app_pure import admin_deploy_push as deploy
from app.fastapi_routes.admin_control import deployment


@pytest.fixture
def deploy_client(monkeypatch):
    posted = []
    state = {"owner": (1, 2, 3, None)}

    async def execute(job):
        posted.append(job.job_id)
        job.status = "done"
        for step in job.steps:
            step.status = "done"

    monkeypatch.setattr(deploy, "_execute_deploy_job", execute)
    monkeypatch.setattr(deploy, "_JOB_LOCK", asyncio.Lock())
    monkeypatch.setattr(deploy, "_ACTIVE_JOB", None)
    monkeypatch.setattr(deploy, "_JOBS", {})
    monkeypatch.setattr(deployment, "_request_owner", lambda request: state["owner"])
    routes = deployment.Deployment(
        errors=ErrorPolicy(lambda: (RuntimeError, ValueError), logging.getLogger(__name__)),
        gate=lambda _: None,
    )
    app = FastAPI()
    app.post("/push")(routes.admin_deploy_push)
    app.get("/jobs/{job_id}")(routes.admin_deploy_job)
    with TestClient(app) as client:
        yield client, posted, state


def test_read_by_original_request_after_lost_response_and_reject_conflicting_replay(deploy_client):
    client, posted, state = deploy_client
    key = uuid4().hex
    body = {"request_id": key, "channel": "staging"}
    assert client.post("/push", json=body).status_code == 200
    job = client.get("/jobs/" + key).json()["data"]
    assert job["job_id"] == key and job["status"] == "done"
    assert "owner" not in job and "request_id" not in job["options"]
    assert client.post("/push", json=body).json()["data"] == job
    assert client.post("/push", json={**body, "channel": "stable"}).status_code == 409
    state["owner"] = (1, 2, 4, None)
    assert client.get("/jobs/" + key).status_code == 404
    assert client.post("/push", json=body).status_code == 409
    assert posted == [key]
    new = uuid4().hex
    assert client.post("/push", json={**body, "request_id": new}).status_code == 200
    assert posted == [key, new]


@pytest.mark.parametrize("bad", [None, False, 1, "", "0" * 31, "A" * 32, "a" * 33])
def test_invalid_identity_never_creates_a_deployment(deploy_client, bad):
    client, posted, _ = deploy_client
    assert client.post("/push", json={"request_id": bad}).status_code == 400
    assert posted == []


def test_header_disagreement_and_missing_owner_stop_before_dispatch(deploy_client):
    client, posted, state = deploy_client
    body = {"request_id": uuid4().hex}
    result = client.post("/push", json=body, headers={"Idempotency-Key": uuid4().hex})
    assert result.status_code == 400
    state["owner"] = None
    assert client.post("/push", json=body).status_code == 403
    assert posted == []


def test_legacy_receipt_is_still_readable(deploy_client):
    client, posted, _ = deploy_client
    key = client.post("/push", json={}).json()["data"]["job_id"]
    assert len(key) == 12
    assert client.get("/jobs/" + key).json()["data"]["job_id"] == key
    assert posted == [key]


async def test_same_request_admitted_once_while_running_and_after_completion(monkeypatch):
    monkeypatch.setattr(deploy, "_JOB_LOCK", asyncio.Lock())
    monkeypatch.setattr(deploy, "_ACTIVE_JOB", None)
    monkeypatch.setattr(deploy, "_JOBS", {})
    started = []
    finished = asyncio.Event()

    async def execute(job):
        started.append(job.job_id)
        job.status = "running"
        await finished.wait()
        job.status = "done"

    monkeypatch.setattr(deploy, "_execute_deploy_job", execute)
    key = uuid4().hex

    async def submit():
        return await deploy.start_deploy_push(request_id=key, owner=(1, 2, 3, None))

    try:
        first, second = await asyncio.gather(submit(), submit())
        assert first is second and started == [key]
        assert first is await submit()
    finally:
        finished.set()
        await asyncio.sleep(0)
    assert first.status == "done" and first is await submit()
    assert started == [key]


def test_scope_uses_verified_account_metadata(monkeypatch):
    from app.application import session_account_meta
    from app.fastapi_routes.domains.misc import helpers

    profile = dict(account_kind="admin", market_is_admin=True, local_user_id=2, tenant_id=3)
    monkeypatch.setattr(helpers, "_session_id_from_request", lambda _: "fixture")

    def read_profile(sid, *, require_current_admin):
        assert sid == "fixture" and require_current_admin is True
        return profile

    monkeypatch.setattr(session_account_meta, "load_session_account_meta", read_profile)
    assert deployment._request_owner(None) == (None, 2, 3, None)
    profile.update(market_user_id=1, impersonating_market_user_id=4)
    assert deployment._request_owner(None) == (1, 2, 3, 4)
    profile.update(market_is_admin=False)
    assert deployment._request_owner(None) is None
