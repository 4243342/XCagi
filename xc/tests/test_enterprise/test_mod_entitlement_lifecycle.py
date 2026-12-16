"""Native durable sessions, original sync/retirement and explicit market transport doubles."""

import asyncio
import gc
import json
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.db.db_base import Base
from app.db.models.user import Session as UserSession
from app.db.models.user import User
from app.domain.shared_services import session_service
from app.enterprise import mod_entitlements as entitlements
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.registry import ModRegistry
from app.infrastructure.session import session_manager
from app.utils.time import utc_now_naive
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def lifecycle_host(tmp_path, monkeypatch, trusted_actor):
    entitlements.clear_session_entitlements()
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCAGI_BUNDLED_MODS_DIR", str(tmp_path / "bundled"))
    monkeypatch.setenv("XCAGI_INDUSTRY_SEEDS_DIR", str(tmp_path / "seeds"))
    monkeypatch.setattr("app.db.bootstrap.guarded.enabled", lambda: False)
    owner = trusted_actor(tenant_id=71)
    other = trusted_actor(tenant_id=72)

    @contextmanager
    def database():
        with owner.factory() as db:
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    monkeypatch.setattr(session_manager, "get_host_db", database)
    monkeypatch.setattr(entitlements, "_session_row_db_context", database)
    token = AsyncMock(return_value="synthetic-market-transport")
    monkeypatch.setattr(
        "app.application.market_account.resolve_valid_market_access_token", token
    )

    async def grants(_token):
        frame = entitlements._active_sync_frame.get()
        return {"mod-" + frame.session_id[-8:]}

    fetch = AsyncMock(side_effect=grants)
    monkeypatch.setattr(entitlements, "fetch_entitled_client_mod_ids_from_market", fetch)
    mods_root = tmp_path / "mods"
    mods_root.mkdir()
    monkeypatch.setenv("XCAGI_MODS_ROOT", str(mods_root))
    monkeypatch.setattr(mod_manager, "_repo_layout_mods_candidates", lambda: [])
    manager = mod_manager.ModManager(str(mods_root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    application = FastAPI()
    monkeypatch.setattr("app.fastapi_app.get_fastapi_app", lambda: application)
    with owner.factory.begin() as db:
        for actor in (owner, other):
            row = db.get(UserSession, actor.session_row_id)
            row.market_user_id = actor.user_id
            row.account_kind = "enterprise"
            row.entitled_mod_ids_json = '["original-grant"]'
    state = SimpleNamespace(
        owner=owner,
        other=other,
        database=database,
        manager=session_manager.SessionManager(),
        mods=manager,
        fetch=fetch,
        token=token,
    )
    yield state
    entitlements.clear_session_entitlements()


async def sync(sid, **kwargs):
    with entitlements.request_entitlement_scope():
        return await entitlements.sync_entitlements_for_session(sid, **kwargs)


@pytest.mark.asyncio
async def test_native_sync_deduplicates_and_timer_does_not_retain_request_context(lifecycle_host):
    host = lifecycle_host
    marker = ContextVar("synthetic-request-marker")

    class RequestMarker:
        pass

    value = RequestMarker()
    reference = weakref.ref(value)
    token = marker.set(value)
    expected = await sync(host.owner.session_id)
    marker.reset(token)
    del value
    gc.collect()
    assert reference() is None
    assert entitlements._sync_cleanup_handle is not None
    assert not entitlements._session_sync_locks
    assert await sync(host.owner.session_id) == expected
    assert host.fetch.await_count == 1
    assert host.token.await_count == 1
    assert len(entitlements._reloaded_entitlement_ids_by_session[host.owner.session_id]) == 32
    with host.database() as db:
        row = db.get(UserSession, host.owner.session_row_id)
        assert set(json.loads(row.entitled_mod_ids_json)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["token", "market", "reload"])
async def test_native_retirement_fences_each_refresh_wait_and_preserves_other_session(
    lifecycle_host, monkeypatch, phase
):
    host = lifecycle_host
    other_ids = await sync(host.other.session_id)
    other_stamp = entitlements._entitlement_sync_at_by_session[host.other.session_id]
    entered, release = asyncio.Event(), asyncio.Event()
    if phase == "token":

        async def token(sid):
            if sid == host.owner.session_id:
                entered.set()
                await release.wait()
            return "synthetic-market-transport"

        host.token.side_effect = token
    elif phase == "market":
        original = host.fetch.side_effect

        async def grants(token):
            if entitlements._active_sync_frame.get().session_id == host.owner.session_id:
                entered.set()
                await release.wait()
            return await original(token)

        host.fetch.side_effect = grants
    else:
        original_reload = entitlements.reload_enterprise_mods_after_login

        async def reload():
            entered.set()
            await release.wait()
            return await original_reload()

        monkeypatch.setattr(entitlements, "reload_enterprise_mods_after_login", reload)
    task = asyncio.create_task(sync(host.owner.session_id))
    await asyncio.wait_for(entered.wait(), 5)
    assert host.manager.delete_session(host.owner.session_id)
    release.set()
    assert await asyncio.wait_for(task, 5) == set()
    assert host.owner.session_id not in entitlements._entitlement_sync_at_by_session
    assert host.owner.session_id not in entitlements._reloaded_entitlement_ids_by_session
    assert entitlements._entitlement_sync_at_by_session[host.other.session_id] == other_stamp
    assert await sync(host.other.session_id) == other_ids
    with host.database() as db:
        assert db.get(UserSession, host.owner.session_row_id) is None
        assert (
            set(json.loads(db.get(UserSession, host.other.session_row_id).entitled_mod_ids_json))
            == other_ids
        )


@pytest.mark.asyncio
async def test_native_commit_failure_preserves_grants_and_does_not_claim_fresh_sync(lifecycle_host):
    host = lifecycle_host

    def bulk_update(context):
        context.session.info["synthetic-sync-commit-failure"] = True

    def fail_commit(db):
        if db.info.pop("synthetic-sync-commit-failure", False):
            raise OSError("synthetic host commit failure")

    event.listen(host.owner.factory.class_, "after_bulk_update", bulk_update)
    event.listen(host.owner.factory.class_, "before_commit", fail_commit)
    try:
        assert await sync(host.owner.session_id) == {"original-grant"}
        assert host.owner.session_id not in entitlements._entitlement_sync_at_by_session
        with host.database() as db:
            assert json.loads(
                db.get(UserSession, host.owner.session_row_id).entitled_mod_ids_json
            ) == ["original-grant"]
    finally:
        event.remove(host.owner.factory.class_, "after_bulk_update", bulk_update)
        event.remove(host.owner.factory.class_, "before_commit", fail_commit)


@pytest.mark.asyncio
async def test_native_domain_logout_uses_host_authority_and_keeps_business_history(
    lifecycle_host, monkeypatch, tmp_path
):
    host = lifecycle_host
    await sync(host.owner.session_id)
    await sync(host.other.session_id)
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-business.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add(User(id=999, username="synthetic-legacy", password="disabled"))
        db.flush()
        db.add(
            UserSession(
                user_id=999,
                session_id=host.owner.session_id,
                expires_at=utc_now_naive() + timedelta(hours=1),
                entitled_mod_ids_json='["historical-business-record"]',
            )
        )

    @contextmanager
    def business():
        with factory() as db:
            yield db

    monkeypatch.setattr(session_service, "get_db", business)
    try:
        assert session_service.SessionService().delete_session(host.owner.session_id)
        assert host.owner.session_id not in entitlements._entitlement_sync_at_by_session
        assert host.other.session_id in entitlements._entitlement_sync_at_by_session
        with host.database() as db:
            assert db.get(UserSession, host.owner.session_row_id) is None
        with factory() as db:
            assert (
                db.query(UserSession).one().entitled_mod_ids_json
                == '["historical-business-record"]'
            )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_native_idle_expiry_reclaims_without_sid_revisit_or_durable_deletion(
    lifecycle_host, monkeypatch
):
    host = lifecycle_host
    monkeypatch.setenv("XCAGI_ENTITLEMENT_SYNC_TTL_SECONDS", "0.01")
    with host.database() as db:
        for index in range(10000):
            db.add(
                UserSession(
                    user_id=host.owner.user_id,
                    session_id=f"synthetic-idle-{index}",
                    expires_at=utc_now_naive() + timedelta(hours=1),
                    entitled_mod_ids_json='["retained-history"]',
                )
            )
    fingerprint = entitlements._entitlement_fingerprint({f"mod-{index}" for index in range(16)})
    timer = None
    for index in range(10000):
        entitlements._record_entitlement_sync(f"synthetic-idle-{index}", fingerprint)
        timer = timer or entitlements._sync_cleanup_handle
        assert entitlements._sync_cleanup_handle is timer
    assert len(entitlements._entitlement_sync_at_by_session) == 512
    with host.database() as db:
        db.query(UserSession).filter(UserSession.session_id.like("synthetic-idle-%")).update(
            {"expires_at": utc_now_naive() - timedelta(seconds=1)}, synchronize_session=False
        )
    await asyncio.sleep(1.2)
    assert not entitlements._entitlement_sync_at_by_session
    assert not entitlements._reloaded_entitlement_ids_by_session
    with host.database() as db:
        rows = db.query(UserSession).filter(UserSession.session_id.like("synthetic-idle-%")).all()
        assert len(rows) == 10000
        assert {row.entitled_mod_ids_json for row in rows} == {'["retained-history"]'}


@pytest.mark.asyncio
async def test_native_replacement_refresh_survives_old_refresh_cleanup(lifecycle_host):
    host = lifecycle_host
    entered, release = asyncio.Event(), asyncio.Event()

    async def grants(token):
        frame = entitlements._active_sync_frame.get()
        if frame.identity[2] == host.owner.user_id:
            entered.set()
            await release.wait()
            return {"old-owner-grant"}
        return {"replacement-owner-grant"}

    host.fetch.side_effect = grants
    old = asyncio.create_task(sync(host.owner.session_id))
    await asyncio.wait_for(entered.wait(), 5)
    with host.database() as db:
        row = db.get(UserSession, host.owner.session_row_id)
        db.delete(row)
        db.flush()
        db.add(
            UserSession(
                id=host.owner.session_row_id,
                user_id=host.other.user_id,
                session_id=host.owner.session_id,
                created_at=utc_now_naive() + timedelta(seconds=1),
                expires_at=utc_now_naive() + timedelta(hours=1),
                entitled_mod_ids_json='["replacement-original"]',
            )
        )
    entitlements.forget_session_entitlement_sync(host.owner.session_id)
    assert await sync(host.owner.session_id) == {"replacement-owner-grant"}
    stamp = entitlements._entitlement_sync_at_by_session[host.owner.session_id]
    release.set()
    assert await asyncio.wait_for(old, 5) == set()
    assert entitlements._entitlement_sync_at_by_session[host.owner.session_id] == stamp
    with host.database() as db:
        row = db.get(UserSession, host.owner.session_row_id)
        assert row.user_id == host.other.user_id
        assert json.loads(row.entitled_mod_ids_json) == ["replacement-owner-grant"]


@pytest.mark.asyncio
async def test_native_delete_rollback_does_not_retire_a_live_session(lifecycle_host):
    host = lifecycle_host
    expected = await sync(host.owner.session_id)
    stamp = entitlements._entitlement_sync_at_by_session[host.owner.session_id]

    def fail_commit(db):
        if any(isinstance(row, UserSession) for row in db.deleted):
            raise OSError("synthetic logout rollback")

    event.listen(host.owner.factory.class_, "before_commit", fail_commit)
    try:
        with pytest.raises(OSError, match="synthetic logout rollback"):
            host.manager.delete_session(host.owner.session_id)
    finally:
        event.remove(host.owner.factory.class_, "before_commit", fail_commit)
    assert entitlements._entitlement_sync_at_by_session[host.owner.session_id] == stamp
    assert await sync(host.owner.session_id) == expected


@pytest.mark.asyncio
async def test_native_user_logout_and_expiry_cleanup_only_retire_the_selected_sessions(
    lifecycle_host,
):
    host = lifecycle_host
    extra = host.manager.create_session(host.owner.user_id)["session_id"]
    fingerprint = entitlements._entitlement_fingerprint({"synthetic-grant"})
    for sid in (host.owner.session_id, extra, host.other.session_id):
        entitlements._record_entitlement_sync(sid, fingerprint)
    assert session_service.SessionService().delete_user_sessions(host.owner.user_id) == 2
    assert set(entitlements._entitlement_sync_at_by_session) == {host.other.session_id}
    with host.database() as db:
        row = db.get(UserSession, host.other.session_row_id)
        row.expires_at = utc_now_naive() - timedelta(seconds=1)
    assert session_service.SessionService().cleanup_expired_sessions() == 1
    assert not entitlements._entitlement_sync_at_by_session
    assert not entitlements._reloaded_entitlement_ids_by_session


@pytest.mark.asyncio
async def test_native_warm_ttl_still_reads_revocation_and_account_deactivation(lifecycle_host):
    host = lifecycle_host
    assert await sync(host.owner.session_id)
    with host.database() as db:
        db.get(UserSession, host.owner.session_row_id).entitled_mod_ids_json = "[]"
    assert await sync(host.owner.session_id) == set()
    assert host.fetch.await_count == 1
    with host.database() as db:
        db.get(UserSession, host.owner.session_row_id).entitled_mod_ids_json = '["must-not-return"]'
        db.get(User, host.owner.user_id).is_active = False
    assert await sync(host.owner.session_id) == set()
    assert host.fetch.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("interval,refresh_count", [(299, 2), (300, 3), (301, 3)])
async def test_native_unchanged_entitlements_do_not_reload_at_refresh_boundary(
    lifecycle_host, monkeypatch, interval, refresh_count
):
    host = lifecycle_host
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setenv("XCAGI_ENTITLEMENT_SYNC_TTL_SECONDS", "300")
    monkeypatch.setattr(entitlements, "time", SimpleNamespace(monotonic=lambda: clock.now))
    reload_mods = AsyncMock(wraps=entitlements.reload_enterprise_mods_after_login)
    monkeypatch.setattr(entitlements, "reload_enterprise_mods_after_login", reload_mods)
    sid = host.owner.session_id
    expected = await sync(sid)
    for _ in range(2):
        clock.now += interval
        with entitlements._sync_tracking_lock:
            entitlements._prune_sync_tracking(clock.now)
        assert await sync(sid) == expected
    assert host.fetch.await_count == refresh_count
    assert reload_mods.await_count == 1

    # A real grant change still requires the original reload, and a later
    # idle cleanup still releases both bookkeeping entries.
    clock.now += 301
    host.fetch.side_effect = None
    host.fetch.return_value = {"changed-synthetic-grant"}
    with entitlements._sync_tracking_lock:
        entitlements._prune_sync_tracking(clock.now)
    assert await sync(sid) == {"changed-synthetic-grant"}
    assert host.fetch.await_count == refresh_count + 1
    assert reload_mods.await_count == 2
    clock.now += 600
    with entitlements._sync_tracking_lock:
        entitlements._prune_sync_tracking(clock.now)
    assert sid not in entitlements._entitlement_sync_at_by_session
    assert sid not in entitlements._reloaded_entitlement_ids_by_session


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize(
    "stage",
    ["load_all_mods", "get_fastapi_app", "load_mod_routes", "mount_entitled_client_mod_api_routes"],
)
async def test_native_failed_reload_does_not_claim_applied_fingerprint(
    lifecycle_host, monkeypatch, stage, changed
):
    host = lifecycle_host
    sid = host.owner.session_id
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setenv("XCAGI_ENTITLEMENT_SYNC_TTL_SECONDS", "300")
    monkeypatch.setattr(entitlements, "time", SimpleNamespace(monotonic=lambda: clock.now))
    if changed:
        await sync(sid)
        host.fetch.side_effect = None
        host.fetch.return_value = {"changed-synthetic-grant"}
        clock.now += 301

    def fail(*args, **kwargs):
        raise OSError("synthetic local reload-stage failure")

    with monkeypatch.context() as patch:
        if stage == "load_all_mods":
            patch.setattr(host.mods, stage, fail)
        elif stage == "get_fastapi_app":
            patch.setattr("app.fastapi_app.get_fastapi_app", fail)
        else:
            patch.setattr(mod_manager, stage, fail)
        await sync(sid)
    # Actual failed partial loading cannot be an applied-route receipt, including
    # an old fingerprint after changed permissions partially touched the host.
    assert sid not in entitlements._reloaded_entitlement_ids_by_session
    assert sid not in entitlements._entitlement_sync_at_by_session
    # A normal request, without force or an extra TTL wait, retries the real
    # loader and persists only its successful applied fingerprint.
    expected = await sync(sid)
    assert host.fetch.await_count == (3 if changed else 2)
    assert entitlements._reloaded_entitlement_ids_by_session[sid] == (
        entitlements._entitlement_fingerprint(expected)
    )
    with host.database() as db:
        row = db.get(UserSession, host.owner.session_row_id)
        assert row is not None and row.session_id == sid
        assert set(json.loads(row.entitled_mod_ids_json)) == expected
    before = host.fetch.await_count
    assert await sync(sid) == expected
    assert host.fetch.await_count == before
