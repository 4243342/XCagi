"""The task dispatcher and health requests must progress during a cold knowledge read."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from app.fastapi_routes import founder_autonomy_api, ops_autonomy


@pytest.mark.parametrize("endpoint", ["scorecard", "support"])
def test_cold_read_does_not_block_other_requests(monkeypatch, endpoint):
    app = FastAPI()
    app.include_router(founder_autonomy_api.router)
    app.include_router(ops_autonomy.router)
    monkeypatch.setenv("AUTONOMY_WEBHOOK_TOKEN", "local-test")
    release = threading.Event()

    @app.get("/health")
    async def health():
        release.set()
        return {"ok": True}

    async def exercise():
        loop = asyncio.get_running_loop()
        reading = asyncio.Event()
        concurrent = []

        def cold_read(**kwargs):
            loop.call_soon_threadsafe(reading.set)
            concurrent.append(release.wait(timeout=2))
            return {"success": True, "chunks": [], "indexed_sources": 7}

        if endpoint == "scorecard":
            url = "/api/xcmax/ops/founder-autonomy/refresh-internal"
            monkeypatch.setattr(
                founder_autonomy_api.admin_routes, "_market_admin_proxy", AsyncMock(return_value={})
            )
            monkeypatch.setattr(
                "app.fastapi_routes.knowledge_v1._knowledge_runtime_snapshot", cold_read
            )
            monkeypatch.setattr(
                "app.application.autonomy.approval_center.list_pending_actions", list
            )
            monkeypatch.setattr(
                "app.application.ops_closure_status.build_ops_closure_status", lambda _: {}
            )
            monkeypatch.setattr(
                "app.application.founder_autonomy_status.build_founder_autonomy_snapshot",
                lambda **kw: kw["knowledge"],
            )
            monkeypatch.setattr(
                "app.application.founder_autonomy_status.write_public_founder_autonomy_projection",
                lambda _: {"ok": True},
            )
        else:
            url = "/api/ops/autonomy/cs-ssot/retrieve"
            service = Mock(query=cold_read)
            monkeypatch.setattr(
                "app.application.dataset_rag_app_service.get_dataset_rag_app_service",
                lambda: service,
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            task = asyncio.create_task(
                client.post(
                    url,
                    json={"query": "read"},
                    headers={
                        "X-Autonomy-Token": "local-test",
                        "Authorization": "Bearer local-test",
                    },
                )
            )
            try:
                await asyncio.wait_for(reading.wait(), timeout=5)
                assert (await client.get("/health")).json()["ok"]
            finally:
                release.set()
                response = await task
            assert response.status_code == 200
            assert concurrent == [True]
            if endpoint == "scorecard":
                assert response.json()["data"]["indexed_sources"] == 7
            else:
                assert response.json()["ok"] is True

    asyncio.run(exercise())
