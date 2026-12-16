"""Per-test market client and isolated token and account-overview caches."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application import market_account as ma


@pytest.fixture
def market_client():
    app = FastAPI()
    from app.fastapi_routes.market_account import router as market_router
    app.include_router(market_router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture(autouse=True)
def clear_market_account_caches():
    def clear():
        ma._MARKET_SESSION_TOKENS.clear()
        ma._MARKET_SESSION_REFRESH_TOKENS.clear()
        ma._ACCOUNT_OVERVIEW_CACHE.clear()

    clear()
    try:
        yield
    finally:
        clear()
