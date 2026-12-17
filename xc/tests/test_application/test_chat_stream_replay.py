"""回放缓冲的归属隔离、生产权租约与游标连续性。"""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import fakeredis
import pytest
from fastapi import HTTPException
from redis.exceptions import LockError
from starlette.requests import Request

from app.application import chat_stream_replay as replay
from app.fastapi_routes.domains.conversation import chat_routes
from app.infrastructure.auth.agent_principal import AgentPrincipal
from app.utils.performance import redis_cache as rc_mod
from app.utils.performance.redis_cache import RedisCache
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_neurobus_streams_lifecycle import redis_client as redis_client


class _FakeRedis:
    """覆盖回放路径用到的最小 Redis 子集（含 redis-py Lock 依赖的命令）。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.available = True
        self._seq = 0
        self._entries_added: dict[str, int] = {}

    def ping(self) -> bool:
        if not self.available:
            raise ConnectionError("redis down")
        return True

    def set(self, key, value, ex=None, px=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    def get(self, key):
        return self.values.get(key)

    def pexpire(self, key, ms: int) -> bool:
        return key in self.values or key in self.streams

    def expire(self, key, seconds: int) -> bool:
        return self.pexpire(key, seconds * 1000)

    def exists(self, *keys: str) -> int:
        return sum(1 for key in keys if key in self.values or key in self.streams)

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            removed += int(self.values.pop(key, None) is not None)
            removed += int(self.streams.pop(key, None) is not None)
            self._entries_added.pop(key, None)
        return removed

    def get_encoder(self):
        class _Encoder:
            @staticmethod
            def encode(value):
                return value.encode() if isinstance(value, str) else value

        return _Encoder()

    def register_script(self, script):
        return _FakeScript(self, script)

    def xadd(self, key, fields, maxlen=None, approximate=False):
        self._seq += 1
        self._entries_added[key] = self._entries_added.get(key, 0) + 1
        entry_id = f"{1_700_000_000_000 + self._seq}-0"
        self.streams.setdefault(key, []).append((entry_id, dict(fields)))
        if maxlen:
            self.streams[key] = self.streams[key][-maxlen:]
        return entry_id

    def xrange(self, key, min="-", max="+", count=None):
        rows = self.streams.get(key) or []
        if min in ("-", None):
            return list(rows)[:count]
        for index, (entry_id, _fields) in enumerate(rows):
            if entry_id == min:
                return list(rows[index:])[:count]
        return []

    def xinfo_stream(self, key):
        rows = self.streams[key]
        return {
            "length": len(rows),
            "entries-added": self._entries_added[key],
            "first-entry": rows[0] if rows else None,
        }


class _FakeScript:
    """替代 redis-py Script：实现租约与回放的固定脚本语义；Lua 后端测试验证实际脚本。"""

    def __init__(self, client: _FakeRedis, script: str) -> None:
        self._client = client
        self._script = script

    def __call__(self, keys=None, args=None, client=None):
        if len(keys or []) == 3:
            stream, status, lease = keys
            token = args[0]
            if "'NX'" in self._script:
                if not self._client.set(lease, token, nx=True, px=args[1]):
                    return 0
                self._client.delete(stream, status)
                return 1
            if self._client.values.get(lease) != token:
                return None
            _, action, value, ttl, maxlen = args
            if action == "append":
                return self._client.xadd(stream, {"payload": value}, maxlen=maxlen)
            if action == "finish":
                self._client.set(status, value, ex=ttl)
            elif action == "clear":
                self._client.delete(stream, status)
            return 1
        key = (keys or [None])[0]
        token = (args or [None])[0]
        if "del" in self._script:
            if self._client.values.get(key) == token:
                del self._client.values[key]
                return 1
            return 0
        return 1 if self._client.values.get(key) == token else 0


@pytest.fixture(autouse=True)
def _isolated_backend(monkeypatch):
    from redis.lock import Lock

    previous = rc_mod._redis_cache_instance
    previous_scripts = (Lock.lua_release, Lock.lua_extend, Lock.lua_reacquire)
    Lock.lua_release = Lock.lua_extend = Lock.lua_reacquire = None
    rc_mod._redis_cache_instance = None
    for name in ("CACHE_REDIS_URL", "REDIS_URL", "XCAGI_REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    _reset_local()
    yield
    _reset_local()
    Lock.lua_release, Lock.lua_extend, Lock.lua_reacquire = previous_scripts
    rc_mod._redis_cache_instance = previous


def _reset_local() -> None:
    replay._events.clear()
    replay._status.clear()
    replay._running.clear()
    replay._touched.clear()
    for scoped in list(replay._leases):
        lease = replay._leases.pop(scoped)
        try:
            lease.release()
        except (ConnectionError, LockError):
            pass


def _use_redis(fake: _FakeRedis) -> None:
    rc_mod._redis_cache_instance = RedisCache(fake)


def test_local_replay_is_scoped_by_owner_and_tenant():
    replay.append("turn-1", {"type": "token", "text": "a"}, owner="7", tenant="2")

    assert replay.events_after("turn-1", 0, owner="7", tenant="2")
    assert replay.events_after("turn-1", 0, owner="8", tenant="2") == []
    assert replay.events_after("turn-1", 0, owner="7", tenant="3") == []
    assert replay.has_replay("turn-1", owner="8", tenant="2") is False


@pytest.mark.parametrize("read", ["events", "status", "has"])
def test_local_replay_expires_without_new_writes(monkeypatch, read):
    clock = [100.0]
    monkeypatch.setattr(replay, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    monkeypatch.setattr(replay, "REPLAY_TTL_SECONDS", 10)
    replay.claim_runner("ttl")
    cursor = replay.append("ttl", {"text": "old"})
    replay.mark_finished("ttl")
    clock[0] += 9
    assert replay.events_after("ttl")
    clock[0] += 1
    if read == "events":
        assert replay.events_after("ttl") == []
    elif read == "status":
        assert replay.finish_status("ttl") is None
    else:
        assert not replay.has_replay("ttl")
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.events_after("ttl", cursor)
    assert not replay._events and not replay._status and not replay._touched


def test_local_unknown_reads_do_not_create_replay_state():
    for i in range(250):
        assert replay.events_after(str(i)) == []
    assert not replay._touched


def test_local_expiry_preserves_running_producer(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(replay, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    monkeypatch.setattr(replay, "REPLAY_TTL_SECONDS", 10)
    replay.claim_runner("active")
    replay.append("active", {"text": "first"})
    clock[0] += 11
    assert replay.events_after("active")
    replay.mark_finished("active")
    assert replay.finish_status("active") == "done"


async def test_idle_local_replay_maintenance_prunes_without_requests(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(replay, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    monkeypatch.setattr(replay, "REPLAY_TTL_SECONDS", 10)
    monkeypatch.setattr(replay, "_LOCAL_PRUNE_INTERVAL_SECONDS", 0.01)
    for i in range(100):
        turn = f"idle-{i}"
        replay.claim_runner(turn, owner="7", tenant="2")
        replay.append(turn, {"text": str(i)}, owner="7", tenant="2")
        replay.mark_finished(turn, owner="7", tenant="2")
    replay.claim_runner("active")
    replay.append("active", {"text": "running"})
    active = replay.scope_key("active", "", "")
    clock[0] += 10

    async def wait_for_prune():
        while True:
            with replay._lock:
                if set(replay._touched) == {active}:
                    return
            await asyncio.sleep(0.01)

    async with replay.local_replay_maintenance():
        await asyncio.wait_for(wait_for_prune(), timeout=2)
        with replay._lock:
            assert set(replay._events) == {active}
            assert not replay._status
            assert set(replay._touched) == {active}
        assert replay.events_after("active")[0]["payload"] == {"text": "running"}

    # After leaving the host lifetime no independent cleanup keeps running.
    replay.mark_finished("active")
    clock[0] += 10
    await asyncio.sleep(0.04)
    assert active in replay._events


async def test_local_replay_maintenance_joins_on_exception(monkeypatch):
    monkeypatch.setattr(replay, "_LOCAL_PRUNE_INTERVAL_SECONDS", 60.0)
    before = asyncio.all_tasks()
    with pytest.raises(RuntimeError, match="shutdown"):
        async with replay.local_replay_maintenance():
            assert asyncio.all_tasks() - before
            raise RuntimeError("shutdown")
    assert asyncio.all_tasks() == before


def test_redis_claim_does_not_accumulate_local_timestamps():
    _use_redis(_FakeRedis())
    for i in range(10):
        assert replay.claim_runner(str(i))
        replay.mark_finished(str(i))
    assert not replay._touched


def test_local_claim_allows_only_one_producer():
    assert replay.claim_runner("turn-2", owner="7", tenant="2") is True
    assert replay.claim_runner("turn-2", owner="7", tenant="2") is False
    # 其它主体在各自命名空间内不共享生产权。
    assert replay.claim_runner("turn-2", owner="8", tenant="2") is True

    replay.release_runner("turn-2", owner="7", tenant="2")
    assert replay.claim_runner("turn-2", owner="7", tenant="2") is True


def test_local_cursor_only_returns_newer_events():
    first = replay.append("turn-3", {"type": "token", "text": "a"}, owner="7")
    replay.append("turn-3", {"type": "token", "text": "b"}, owner="7")

    rows = replay.events_after("turn-3", first, owner="7")
    assert [row["payload"]["text"] for row in rows] == ["b"]


@pytest.mark.parametrize("backend", ["local", "redis"])
def test_expired_cursor_must_not_replay_an_incomplete_suffix(monkeypatch, backend):
    monkeypatch.setattr(replay, "REPLAY_MAX_EVENTS", 2)
    if backend == "redis":
        _use_redis(_FakeRedis())
    assert replay.claim_runner("gap", owner="7", tenant="2")
    first = replay.append("gap", {"type": "token", "text": "a"}, owner="7", tenant="2")
    second = replay.append("gap", {"type": "token", "text": "b"}, owner="7", tenant="2")
    replay.append("gap", {"type": "token", "text": "c"}, owner="7", tenant="2")
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.events_after("gap", first, owner="7", tenant="2")
    assert [
        row["payload"]["text"] for row in replay.events_after("gap", second, owner="7", tenant="2")
    ] == ["c"]


def test_local_finish_status_and_lease_liveness():
    replay.claim_runner("turn-4", owner="7")
    assert replay.lease_alive("turn-4", owner="7") is True
    assert replay.finish_status("turn-4", owner="7") is None

    replay.mark_finished("turn-4", "done", owner="7")
    assert replay.finish_status("turn-4", owner="7") == "done"
    assert replay.lease_alive("turn-4", owner="7") is False


def test_redis_stream_uses_entry_id_as_monotonic_cursor():
    fake = _FakeRedis()
    _use_redis(fake)

    assert replay.claim_runner("turn-5", owner="7", tenant="2")
    first = replay.append("turn-5", {"type": "token", "text": "a"}, owner="7", tenant="2")
    replay.append("turn-5", {"type": "token", "text": "b"}, owner="7", tenant="2")

    rows = replay.events_after("turn-5", first, owner="7", tenant="2")
    assert [row["payload"]["text"] for row in rows] == ["b"]
    assert rows[0]["seq"] > first


def test_redis_claim_is_a_cross_process_lease():
    fake = _FakeRedis()
    _use_redis(fake)

    assert replay.claim_runner("turn-6", owner="7", tenant="2") is True
    # 另一个 worker 看到的是同一把 Redis 锁，不能重复生产。
    assert replay.claim_runner("turn-6", owner="7", tenant="2") is False

    replay.mark_finished("turn-6", "done", owner="7", tenant="2")
    assert replay.finish_status("turn-6", owner="7", tenant="2") == "done"
    assert replay.lease_alive("turn-6", owner="7", tenant="2") is False
    # 上一轮结束后才允许重试抢占。
    assert replay.claim_runner("turn-6", owner="7", tenant="2") is True


def test_redis_replay_does_not_leak_across_owners():
    fake = _FakeRedis()
    _use_redis(fake)

    assert replay.claim_runner("turn-7", owner="7", tenant="2")
    replay.append("turn-7", {"type": "token", "text": "secret"}, owner="7", tenant="2")

    assert replay.events_after("turn-7", 0, owner="8", tenant="2") == []
    assert replay.has_replay("turn-7", owner="8", tenant="2") is False


def test_redis_outage_fails_loudly_instead_of_falling_back_to_process_memory():
    fake = _FakeRedis()
    fake.available = False
    _use_redis(fake)

    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.append("turn-8", {"type": "token"}, owner="7")
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.events_after("turn-8", 0, owner="7")
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.claim_runner("turn-8", owner="7")


@pytest.mark.parametrize("setting", ["CACHE_REDIS_URL", "REDIS_URL", "XCAGI_REDIS_URL"])
def test_configured_redis_setup_failure_cannot_create_a_local_replay(monkeypatch, setting):
    monkeypatch.setenv(setting, "redis://unavailable-test.invalid:6379/0")

    def unavailable():
        raise ConnectionError("Redis initialization failed")

    monkeypatch.setattr(rc_mod, "get_redis_cache", unavailable)
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.claim_runner("setup-failure", owner="7")
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.append("setup-failure", {"type": "token", "text": "not local"}, owner="7")
    assert replay._events == {} and replay._running == set()


@pytest.mark.parametrize("backend", ["local", "redis", "lua"])
def test_replay_from_start_rejects_a_trimmed_prefix(monkeypatch, backend):
    monkeypatch.setattr(replay, "REPLAY_MAX_EVENTS", 2)
    if backend != "local":
        _use_redis(
            _FakeRedis() if backend == "redis" else fakeredis.FakeRedis(decode_responses=True)
        )
    scope = {"owner": "7", "tenant": "2"}
    assert replay.claim_runner("trimmed-prefix", **scope)
    for text in ("lost", "kept", "tail"):
        replay.append("trimmed-prefix", {"type": "token", "text": text}, **scope)
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.events_after("trimmed-prefix", 0, **scope)


def test_follower_can_detect_a_dead_producer_after_lease_loss():
    fake = _FakeRedis()
    _use_redis(fake)

    replay.claim_runner("turn-9", owner="7", tenant="2")
    # 模拟生产进程被强杀：租约到期后从 Redis 消失，且没有终态。
    fake.values.clear()

    assert replay.finish_status("turn-9", owner="7", tenant="2") is None
    assert replay.lease_alive("turn-9", owner="7", tenant="2") is False


def _http_request(headers: dict[str, str] | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/ai/chat/stream/resume",
            "headers": [
                (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
            ],
        }
    )


def _start_scoped_replay(actor, turn, session_id="auth-session"):
    from app.application.task_conversation_store import task_conversation_store

    revision = task_conversation_store.prepare_revision(
        session_id=session_id, user_id=actor.user_id
    )
    scope = {
        "owner": str(actor.user_id),
        "tenant": str(actor.tenant_id),
        "mod": str((actor.principal.mod_authorization or {}).get("mod_id") or ""),
        "session": session_id,
        "revision": revision,
    }
    replay_args = {"owner": scope["owner"], "tenant": scope["tenant"]}
    assert replay.claim_runner(turn, **replay_args)
    replay.append(
        turn, {"type": "stream_scope", "scope": scope, "stream_id": uuid.uuid4().hex}, **replay_args
    )
    return scope


async def test_resume_endpoint_rejects_anonymous_callers():
    with pytest.raises(HTTPException) as exc_info:
        await chat_routes.ai_chat_stream_resume(_http_request(), turn_id="turn-1", after="0")

    assert exc_info.value.status_code == 401


async def test_resume_endpoint_hides_another_owners_turn(monkeypatch):
    replay.append("turn-10", {"type": "token", "text": "secret"}, owner="7", tenant="2")
    monkeypatch.setattr(
        "app.infrastructure.auth.agent_principal.require_agent_principal",
        lambda request, x_user_id=None: AgentPrincipal(user_id="8", tenant_id="2"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await chat_routes.ai_chat_stream_resume(_http_request(), turn_id="turn-10", after="0")

    assert exc_info.value.status_code == 404


@pytest.mark.parametrize("backend", ["fake", "lua"])
@pytest.mark.parametrize("operation", ["append", "clear", "finish"])
def test_expired_producer_cannot_mutate_replacement_replay(operation, backend):
    fake = _FakeRedis() if backend == "fake" else fakeredis.FakeRedis(decode_responses=True)
    _use_redis(fake)
    turn, owner, tenant = "turn-fenced", "7", "2"
    assert replay.claim_runner(turn, owner=owner, tenant=tenant)
    old = replay.runner_for(turn, owner=owner, tenant=tenant)
    fake.delete(old.name)  # Redis expiry while the original worker remains alive.
    assert replay.claim_runner(turn, owner=owner, tenant=tenant)
    new = replay.runner_for(turn, owner=owner, tenant=tenant)
    replay.clear(turn, owner=owner, tenant=tenant, runner=new)
    replay.append(turn, {"text": "new"}, owner=owner, tenant=tenant, runner=new)
    with pytest.raises(replay.ReplayBackendUnavailable):
        if operation == "append":
            replay.append(turn, {"text": "stale"}, owner=owner, tenant=tenant, runner=old)
        elif operation == "clear":
            replay.clear(turn, owner=owner, tenant=tenant, runner=old)
        else:
            replay.mark_finished(turn, owner=owner, tenant=tenant, runner=old)
    assert replay.runner_for(turn, owner=owner, tenant=tenant) is new
    assert replay.lease_alive(turn, owner=owner, tenant=tenant)
    assert replay.finish_status(turn, owner=owner, tenant=tenant) is None
    assert [row["payload"] for row in replay.events_after(turn, owner=owner, tenant=tenant)] == [
        {"text": "new"}
    ]


def test_redis_retry_does_not_use_stale_local_terminal_state():
    fake = _FakeRedis()
    _use_redis(fake)
    replay._status[replay.scope_key("retry", "7", "2")] = "done"
    assert replay.claim_runner("retry", owner="7", tenant="2")
    assert replay.finish_status("retry", owner="7", tenant="2") is None
    fake.available = False
    with pytest.raises(replay.ReplayBackendUnavailable):
        replay.finish_status("retry", owner="7", tenant="2")


async def test_producer_cancels_and_joins_heartbeat_after_losing_lease(monkeypatch):
    fake = _FakeRedis()
    _use_redis(fake)
    assert replay.claim_runner("cancel", owner="7", tenant="2")
    runner = replay.runner_for("cancel", owner="7", tenant="2")
    started, closed = asyncio.Event(), asyncio.Event()
    released = []

    async def upstream(*args, **kwargs):
        try:
            started.set()
            await asyncio.Event().wait()
            yield ""
        finally:
            closed.set()

    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr(
        "app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: released.append(True)
    )
    monkeypatch.setattr(replay, "LEASE_TTL_SECONDS", 1)
    task = asyncio.create_task(
        chat_routes._produce_replay(
            _http_request(),
            chat_routes.XcagiCompatChatBody(message="hello"),
            ai_tier="p1",
            turn_id="cancel",
            owner="7",
            tenant="2",
            runner=runner,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    fake.delete(runner.name)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=3)
    assert closed.is_set()
    assert released == [True]
    assert replay.finish_status("cancel", owner="7", tenant="2") is None
    assert not any(t.get_coro().__name__ == "_renew_replay_lease" for t in asyncio.all_tasks())


@pytest.mark.parametrize("cancel", [False, True])
async def test_producer_completion_joins_heartbeat_and_releases_lease(monkeypatch, cancel):
    fake = fakeredis.FakeRedis(decode_responses=True)
    _use_redis(fake)
    assert replay.claim_runner("exit", owner="7", tenant="2")
    runner = replay.runner_for("exit", owner="7", tenant="2")
    started, closed = asyncio.Event(), asyncio.Event()
    slots = []

    async def upstream(*args, **kwargs):
        try:
            started.set()
            if cancel:
                await asyncio.Event().wait()
            yield b'data: {"type": "token", "text": "kept"}\n\n'
            yield b'data: {"type": "done", "result": {"response": "kept"}}\n\n'
        finally:
            closed.set()

    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr(
        "app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: slots.append(True)
    )
    task = asyncio.create_task(
        chat_routes._produce_replay(
            _http_request(),
            chat_routes.XcagiCompatChatBody(message="hello"),
            ai_tier="p1",
            turn_id="exit",
            owner="7",
            tenant="2",
            runner=runner,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert closed.is_set() and slots == [True]
    assert replay.runner_for("exit", owner="7", tenant="2") is None
    assert not replay.lease_alive("exit", owner="7", tenant="2")
    assert replay.finish_status("exit", owner="7", tenant="2") == ("aborted" if cancel else "done")
    assert not any(t.get_coro().__name__ == "_renew_replay_lease" for t in asyncio.all_tasks())


@pytest.mark.parametrize("kind", ["runtime", "type", "io", "eof"])
async def test_producer_persists_unknown_error_instead_of_silent_eof(monkeypatch, kind):
    from app.application.agent_task_context import publish_admitted_chat_run

    turn = "early-failure"
    scope = {"owner": "7", "tenant": "2"}
    assert replay.claim_runner(turn, **scope)
    released = []

    async def upstream(*args, **kwargs):
        if kind != "runtime":
            publish_admitted_chat_run("original-run", turn)
            yield b'data: {"type": "tool_progress", "phase": "started"}\n\n'
        if kind == "runtime":
            raise RuntimeError("private startup diagnostic")
        if kind == "type":
            raise TypeError("private programming diagnostic")
        if kind == "io":
            raise OSError("private transport diagnostic")

    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr(
        "app.middleware.chat_stream_limit.release_chat_stream_slot",
        lambda: released.append(True),
    )
    await chat_routes._produce_replay(
        _http_request(),
        chat_routes.XcagiCompatChatBody(message="read only"),
        ai_tier="p1",
        turn_id=turn,
        **scope,
    )
    rows = replay.events_after(turn, **scope)
    failure = rows[-1]["payload"]
    assert failure["type"] == "error"
    assert failure["code"] == (
        "CHAT_STREAM_TERMINAL_MISSING" if kind == "eof" else "CHAT_STREAM_PRODUCER_FAILED"
    )
    assert failure["turn_id"] == turn
    assert failure["execution_outcome"] == "unknown"
    assert failure["requires_reconciliation"] is True
    assert failure.get("run_id") == (None if kind == "runtime" else "original-run")
    assert "private" not in failure["message"]
    assert replay.finish_status(turn, **scope) == "error"
    assert released == [True]
    chunks = [
        chunk
        async for chunk in chat_routes._follow_replay(
            turn, **scope, authorize=AsyncMock(return_value=True)
        )
    ]
    assert chunks == [chat_routes._replay_line(row) for row in rows]


@pytest.mark.parametrize("terminal", ["done", "error", "requires_token"])
async def test_late_producer_failure_preserves_recorded_terminal(monkeypatch, terminal):
    turn = "recorded-terminal"
    scope = {"owner": "7", "tenant": "2"}
    assert replay.claim_runner(turn, **scope)

    async def upstream(*args, **kwargs):
        yield chat_routes._replay_line(
            {"seq": 0, "payload": {"type": terminal}}
        ).split(b"\n", 1)[1]
        raise RuntimeError("cleanup failed after terminal")

    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr("app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: None)
    await chat_routes._produce_replay(
        _http_request(),
        chat_routes.XcagiCompatChatBody(message="read only"),
        ai_tier="p1",
        turn_id=turn,
        **scope,
    )
    assert [row["payload"]["type"] for row in replay.events_after(turn, **scope)] == [
        terminal
    ]
    assert replay.finish_status(turn, **scope) == (
        "error" if terminal == "error" else "done"
    )


async def test_missing_failure_receipt_is_not_a_successful_replay(monkeypatch):
    turn = "failure-write-unavailable"
    scope = {"owner": "7", "tenant": "2"}
    assert replay.claim_runner(turn, **scope)
    original_append = replay.append

    def append(*args, **kwargs):
        if args[1].get("type") == "error":
            raise replay.ReplayBackendUnavailable("error receipt unavailable")
        return original_append(*args, **kwargs)

    async def upstream(*args, **kwargs):
        yield b'data: {"type": "token", "text": "partial"}\n\n'
        raise RuntimeError("producer exited")

    monkeypatch.setattr(replay, "append", append)
    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr("app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: None)
    await chat_routes._produce_replay(
        _http_request(),
        chat_routes.XcagiCompatChatBody(message="read only"),
        ai_tier="p1",
        turn_id=turn,
        **scope,
    )
    assert replay.finish_status(turn, **scope) == "incomplete"
    chunks = [
        chunk
        async for chunk in chat_routes._follow_replay(
            turn, **scope, authorize=AsyncMock(return_value=True)
        )
    ]
    assert b"partial" in chunks[0]
    assert b"STREAM_INTERRUPTED" in chunks[-1]
    assert b'"execution_outcome": "unknown"' in chunks[-1]
    assert b'"requires_reconciliation": true' in chunks[-1]


@pytest.mark.parametrize("backend", ["local", "lua"])
def test_claim_clears_old_replay_before_publishing_lease(backend):
    if backend == "lua":
        _use_redis(fakeredis.FakeRedis(decode_responses=True))
    turn, owner, tenant = "atomic-retry", "7", "2"
    assert replay.claim_runner(turn, owner=owner, tenant=tenant)
    replay.append(turn, {"text": "old"}, owner=owner, tenant=tenant)
    replay.mark_finished(turn, owner=owner, tenant=tenant)
    assert replay.finish_status(turn, owner=owner, tenant=tenant) == "done"
    assert replay.claim_runner(turn, owner=owner, tenant=tenant)
    # A competing follower observes the lease but never the previous terminal/data.
    assert not replay.claim_runner(turn, owner=owner, tenant=tenant)
    assert replay.lease_alive(turn, owner=owner, tenant=tenant)
    assert replay.finish_status(turn, owner=owner, tenant=tenant) is None
    assert replay.events_after(turn, owner=owner, tenant=tenant) == []
    replay.append(turn, {"text": "new"}, owner=owner, tenant=tenant)
    assert not replay.claim_runner(turn, owner=owner, tenant=tenant)
    assert [row["payload"] for row in replay.events_after(turn, owner=owner, tenant=tenant)] == [
        {"text": "new"}
    ]


@pytest.mark.parametrize("decode_responses", [False, True])
def test_atomic_claim_uses_real_redis_lock_token_protocol(decode_responses):
    fake = fakeredis.FakeRedis(decode_responses=decode_responses)
    _use_redis(fake)
    assert replay.claim_runner("protocol", owner="7")
    runner = replay.runner_for("protocol", owner="7")
    assert isinstance(runner.local.token, bytes)
    assert runner.owned()
    assert 0 < fake.pttl(runner.name) <= replay.LEASE_TTL_SECONDS * 1000
    assert runner.reacquire()
    replay.release_runner("protocol", owner="7", runner=runner)
    assert runner.local.token is None
    assert not fake.exists(runner.name)


@pytest.mark.parametrize("already_done", [False, True])
async def test_heartbeat_does_not_renew_completed_producer(monkeypatch, mocker, already_done):
    release = asyncio.Event()
    producer = asyncio.create_task(release.wait())
    runner = mocker.Mock()

    async def finish_during_sleep(delay):
        release.set()
        await producer

    monkeypatch.setattr(chat_routes.asyncio, "sleep", finish_during_sleep)
    if already_done:
        release.set()
        await producer
    await asyncio.wait_for(chat_routes._renew_replay_lease(runner, producer), timeout=2)
    runner.reacquire.assert_not_called()
    assert producer.done() and not producer.cancelled()


@pytest.mark.parametrize("mode", ["progress", "idle", "interrupted"])
async def test_replay_idle_timeout_measures_time_since_last_event(monkeypatch, mocker, mode):
    turn, owner, tenant = "long-running", "7", "2"
    clock = 0.0
    scope = {"owner": owner, "tenant": tenant}
    mocker.patch.object(chat_routes, "time").monotonic.side_effect = lambda: clock
    if mode != "interrupted":
        assert replay.claim_runner(turn, **scope)

    async def advance_clock(_delay):
        nonlocal clock
        clock += 250
        assert clock <= 1000
        if mode == "progress":
            replay.append(turn, {"type": "token", "text": str(int(clock))}, **scope)
            if clock == 1000:
                replay.mark_finished(turn, **scope)

    monkeypatch.setattr(chat_routes.asyncio, "sleep", advance_clock)
    chunks = [
        chunk
        async for chunk in chat_routes._follow_replay(
            turn, **scope, authorize=AsyncMock(return_value=True)
        )
    ]

    if mode == "progress":
        rows = replay.events_after(turn, **scope)
        assert clock == 1000 and len(rows) == 4
        assert chunks == [chat_routes._replay_line(row) for row in rows]
    elif mode == "idle":
        assert clock == 750
        assert len(chunks) == 1
        assert b"STREAM_INTERRUPTED" in chunks[0]
        assert b'"execution_outcome": "unknown"' in chunks[0]
        assert b'"requires_reconciliation": true' in chunks[0]
        assert replay.lease_alive(turn, **scope)
        assert replay.finish_status(turn, **scope) is None
    else:
        assert clock == 250
        assert len(chunks) == 1 and b"STREAM_INTERRUPTED" in chunks[0]


@pytest.mark.parametrize("decode_responses", [False, True])
async def test_redis_response_modes_preserve_replay_payload_cursor_and_done(decode_responses):
    fake = fakeredis.FakeRedis(decode_responses=decode_responses)
    _use_redis(fake)
    turn, owner, tenant = "response-mode", "7", "2"
    assert replay.claim_runner(turn, owner=owner, tenant=tenant)
    payloads = [
        {"type": "token", "text": "首条"},
        {"type": "token", "text": "续传"},
        {"type": "done"},
    ]
    cursors = [replay.append(turn, payload, owner=owner, tenant=tenant) for payload in payloads]
    replay.mark_finished(turn, owner=owner, tenant=tenant)
    expected = [{"seq": cursor, "payload": payload} for cursor, payload in zip(cursors, payloads)]
    assert replay.events_after(turn, owner=owner, tenant=tenant) == expected
    assert replay.events_after(turn, owner=owner, tenant=tenant, limit=1) == expected[:1]
    assert replay.events_after(turn, cursors[0], owner=owner, tenant=tenant) == expected[1:]
    assert (
        replay.events_after(turn, cursors[0], owner=owner, tenant=tenant, limit=1) == expected[1:2]
    )
    assert replay.events_after(turn, cursors[-1], owner=owner, tenant=tenant) == []
    assert replay.finish_status(turn, owner=owner, tenant=tenant) == "done"

    async def follow():
        return [
            chunk
            async for chunk in chat_routes._follow_replay(
                turn,
                cursors[0],
                owner=owner,
                tenant=tenant,
                authorize=AsyncMock(return_value=True),
            )
        ]

    chunks = await asyncio.wait_for(follow(), timeout=2)
    assert chunks == [chat_routes._replay_line(row) for row in expected[1:]]


@pytest.mark.parametrize("surface", ["live", "resume"])
@pytest.mark.parametrize("revocation", ["session", "actor", "mod"])
async def test_chat_stream_rechecks_real_session_before_each_event(
    trusted_actor, monkeypatch, surface, revocation
):
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.utils.time import utc_now_naive

    actor = trusted_actor(mod_id="replay-mod" if revocation == "mod" else "")
    turn = "revoked-stream"
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    payloads = [
        {"type": "token", "text": "visible before revocation"},
        {"type": "token", "text": "secret after revocation"},
        {"type": "done"},
    ]
    if surface == "resume":
        _start_scoped_replay(actor, turn)
        for payload in payloads:
            replay.append(turn, payload, **scope)
        replay.mark_finished(turn, **scope)
        response = await chat_routes.ai_chat_stream_resume(actor.request, turn_id=turn, after="0")
    else:

        async def upstream(*args, **kwargs):
            for payload in payloads:
                yield chat_routes._replay_line({"seq": 0, "payload": payload}).split(b"\n", 1)[1]

        monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
        monkeypatch.setattr(
            chat_routes, "assert_p2_elevated_claim_or_raise", lambda request: None
        )
        monkeypatch.setattr(chat_routes, "resolve_ai_tier", lambda request: "p1")
        response = await chat_routes.ai_unified_chat_stream(
            actor.request,
            chat_routes.XcagiCompatChatBody(
                message="observe", context={"turn_id": turn, "conversation_id": "auth-session"}
            ),
        )
    first = await asyncio.wait_for(anext(response.body_iterator), timeout=2)
    assert b"visible before revocation" in first
    with actor.factory.begin() as db:
        if revocation == "session":
            db.get(UserSession, actor.session_row_id).expires_at = utc_now_naive() - timedelta(
                seconds=1
            )
        elif revocation == "actor":
            db.get(User, actor.user_id).is_active = False
        else:
            db.get(UserSession, actor.session_row_id).entitled_mod_ids_json = "[]"
    remaining = b"".join([chunk async for chunk in response.body_iterator])
    assert b"secret after revocation" not in remaining
    assert b"STREAM_ACCESS_REVOKED" in remaining


async def test_closing_live_subscription_does_not_cancel_background_producer(
    trusted_actor, monkeypatch
):
    from app.application.agent_task_context import observed_chat_run, publish_admitted_chat_run

    actor = trusted_actor()
    starts = []
    complete, closed = asyncio.Event(), asyncio.Event()

    async def upstream(*args, **kwargs):
        try:
            receipt = observed_chat_run.get()
            assert receipt == {"turn_id": "detached-stream"}
            publish_admitted_chat_run("original-run", "detached-stream")
            assert receipt["run_id"] == "original-run"
            starts.append(receipt["run_id"])
            yield b'data: {"type": "token", "text": "before disconnect"}\n\n'
            await complete.wait()
            yield b'data: {"type": "done", "result": {"response": "persisted after disconnect"}}\n\n'
        finally:
            closed.set()

    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr(chat_routes, "assert_p2_elevated_claim_or_raise", lambda request: None)
    monkeypatch.setattr(chat_routes, "resolve_ai_tier", lambda request: "p1")
    response = await chat_routes.ai_unified_chat_stream(
        actor.request,
        chat_routes.XcagiCompatChatBody(
            message="observe",
            context={"turn_id": "detached-stream", "conversation_id": "detach-session"},
        ),
    )
    first = await asyncio.wait_for(anext(response.body_iterator), timeout=2)
    assert b"before disconnect" in first
    cursor = first.splitlines()[0].removeprefix(b"id: ").decode()
    await response.body_iterator.aclose()
    assert not closed.is_set()
    assert chat_routes._replay_producers
    resumed = await chat_routes.ai_chat_stream_resume(
        actor.request, turn_id="detached-stream", after=cursor
    )
    complete.set()
    remaining = b"".join([chunk async for chunk in resumed.body_iterator])
    assert b"persisted after disconnect" in remaining
    assert b"before disconnect" not in remaining
    assert starts == ["original-run"]
    await asyncio.wait_for(closed.wait(), timeout=2)
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    assert replay.finish_status("detached-stream", **scope) == "done"
    rows = replay.events_after("detached-stream", **scope)
    assert rows[-1]["payload"]["result"]["response"] == "persisted after disconnect"


@pytest.mark.parametrize("surface", ["resume", "duplicate_post"])
@pytest.mark.parametrize("destination", ["host", "other_mod", "same_mod"])
async def test_replay_remains_bound_to_original_mod_when_same_owner_reconnects(
    trusted_actor, monkeypatch, surface, destination
):
    original = trusted_actor(mod_id="source-mod")
    target_mod = {"host": "", "other_mod": "other-mod", "same_mod": "source-mod"}[destination]
    requester = trusted_actor(user_id=original.user_id, mod_id=target_mod)
    turn = "scoped-reconnect"
    _start_scoped_replay(original, turn)
    scope = {"owner": str(original.user_id), "tenant": str(original.tenant_id)}
    replay.append(turn, {"type": "token", "text": "source Mod business result"}, **scope)
    if surface == "resume":
        response = await chat_routes.ai_chat_stream_resume(
            requester.request, turn_id=turn, after="0"
        )
    else:
        monkeypatch.setattr(
            chat_routes, "assert_p2_elevated_claim_or_raise", lambda request: None
        )
        monkeypatch.setattr(chat_routes, "resolve_ai_tier", lambda request: "p1")
        response = await chat_routes.ai_unified_chat_stream(
            requester.request,
            chat_routes.XcagiCompatChatBody(
                message="observe", context={"turn_id": turn, "conversation_id": "auth-session"}
            ),
        )
    replay.mark_finished(turn, **scope)
    chunks = b"".join([chunk async for chunk in response.body_iterator])
    if destination == "same_mod":
        assert b"source Mod business result" in chunks
    else:
        assert b"source Mod business result" not in chunks
        assert b"STREAM_ACCESS_REVOKED" in chunks
    assert b"stream_scope" not in chunks


@pytest.mark.parametrize("mutation", ["delete", "withdraw"])
async def test_resume_rechecks_original_sql_conversation_revision(trusted_actor, mutation):
    from app.application.task_conversation_store import task_conversation_store as store

    actor = trusted_actor()
    turn = "revoked-conversation"
    _start_scoped_replay(actor, turn)
    message_id = store.save_message(
        session_id="auth-session", user_id=actor.user_id, role="user", content="original turn"
    )
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    for text in ("before withdrawal", "late private result"):
        replay.append(turn, {"type": "token", "text": text}, **scope)
    replay.mark_finished(turn, **scope)
    marker_cursor = replay.events_after(turn, **scope)[0]["seq"]
    response = await chat_routes.ai_chat_stream_resume(
        actor.request, turn_id=turn, after=str(marker_cursor)
    )
    first = await anext(response.body_iterator)
    assert b"before withdrawal" in first and b"stream_scope" not in first
    if mutation == "delete":
        assert store.delete_session(session_id="auth-session", user_id=actor.user_id)
    else:
        assert (
            store.delete_messages_from(
                session_id="auth-session", user_id=actor.user_id, message_id=message_id
            )
            == 1
        )
    chunks = b"".join([chunk async for chunk in response.body_iterator])
    assert b"late private result" not in chunks
    assert b"STREAM_ACCESS_REVOKED" in chunks


@pytest.mark.parametrize("original_scope", ["missing", "trimmed"])
async def test_legacy_or_trimmed_scope_cannot_release_a_replay_tail(
    trusted_actor, monkeypatch, original_scope
):
    actor = trusted_actor()
    turn = "unbound-replay"
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    if original_scope == "trimmed":
        monkeypatch.setattr(replay, "REPLAY_MAX_EVENTS", 2)
        _start_scoped_replay(actor, turn)
    else:
        assert replay.claim_runner(turn, **scope)
    after = replay.append(turn, {"type": "token", "text": "earlier"}, **scope)
    replay.append(turn, {"type": "token", "text": "unbound private result"}, **scope)
    replay.mark_finished(turn, **scope)
    response = await chat_routes.ai_chat_stream_resume(actor.request, turn_id=turn, after=after)
    chunks = b"".join([chunk async for chunk in response.body_iterator])
    assert b"unbound private result" not in chunks
    assert b"REPLAY_SCOPE_UNAVAILABLE" in chunks


async def test_duplicate_turn_in_another_conversation_cannot_follow_original(
    trusted_actor, monkeypatch
):
    actor = trusted_actor()
    turn = "duplicate-different-session"
    _start_scoped_replay(actor, turn)
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    replay.append(turn, {"type": "token", "text": "original private result"}, **scope)
    monkeypatch.setattr(chat_routes, "assert_p2_elevated_claim_or_raise", lambda request: None)
    monkeypatch.setattr(chat_routes, "resolve_ai_tier", lambda request: "p1")
    response = await chat_routes.ai_unified_chat_stream(
        actor.request,
        chat_routes.XcagiCompatChatBody(
            message="observe", context={"turn_id": turn, "conversation_id": "different-session"}
        ),
    )
    replay.mark_finished(turn, **scope)
    chunks = b"".join([chunk async for chunk in response.body_iterator])
    assert b"original private result" not in chunks
    assert b"STREAM_ACCESS_REVOKED" in chunks


async def test_running_subscriber_cannot_borrow_a_replacement_producer(trusted_actor):
    actor = trusted_actor()
    turn = "replaced-replay"
    _start_scoped_replay(actor, turn)
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    marker_cursor = replay.events_after(turn, **scope)[0]["seq"]
    replay.append(turn, {"type": "token", "text": "original prefix"}, **scope)
    response = await chat_routes.ai_chat_stream_resume(
        actor.request, turn_id=turn, after=str(marker_cursor)
    )
    assert b"original prefix" in await anext(response.body_iterator)
    replay.mark_finished(turn, **scope)
    _start_scoped_replay(actor, turn)
    for text in ("replacement prefix", "replacement private result"):
        replay.append(turn, {"type": "token", "text": text}, **scope)
    replay.mark_finished(turn, **scope)
    chunks = b"".join([chunk async for chunk in response.body_iterator])
    assert b"replacement private result" not in chunks
    assert b"STREAM_ACCESS_REVOKED" in chunks


async def test_scope_is_rechecked_after_awaiting_sql_before_releasing_an_event(
    trusted_actor, monkeypatch
):
    from app.application.task_conversation_store import task_conversation_store as store

    actor = trusted_actor()
    turn = "replacement-during-authorization"
    _start_scoped_replay(actor, turn)
    scope = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    replay.append(turn, {"type": "token", "text": "stale producer result"}, **scope)
    snapshot = store.memory_snapshot
    reads = 0

    def replace_while_sql_returns(**kwargs):
        nonlocal reads
        saved = snapshot(**kwargs)
        reads += 1
        if reads == 2:
            replay.mark_finished(turn, **scope)
            _start_scoped_replay(actor, turn)
            replay.append(turn, {"type": "done"}, **scope)
            replay.mark_finished(turn, **scope)
        return saved

    monkeypatch.setattr(store, "memory_snapshot", replace_while_sql_returns)
    response = await chat_routes.ai_chat_stream_resume(actor.request, turn_id=turn, after="0")
    chunks = b"".join([chunk async for chunk in response.body_iterator])
    assert reads == 2
    assert b"stale producer result" not in chunks
    assert b"STREAM_ACCESS_REVOKED" in chunks


async def test_scope_publication_failure_releases_slot_without_starting_business(
    trusted_actor, monkeypatch
):
    actor = trusted_actor()
    releases = []
    starts = []

    def failed_append(*args, **kwargs):
        raise replay.ReplayBackendUnavailable("scope write unavailable")

    async def upstream(*args, **kwargs):
        starts.append(True)
        yield b'data: {"type": "done"}\n\n'

    monkeypatch.setattr(replay, "append", failed_append)
    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", upstream)
    monkeypatch.setattr(chat_routes, "assert_p2_elevated_claim_or_raise", lambda request: None)
    monkeypatch.setattr(chat_routes, "resolve_ai_tier", lambda request: "p1")
    monkeypatch.setattr("app.middleware.chat_stream_limit.acquire_chat_stream_slot", lambda: True)
    monkeypatch.setattr(
        "app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: releases.append(True)
    )
    response = await chat_routes.ai_unified_chat_stream(
        actor.request,
        chat_routes.XcagiCompatChatBody(
            message="observe",
            context={"turn_id": "scope-failed", "conversation_id": "auth-session"},
        ),
    )
    assert response.status_code == 503
    assert starts == [] and releases == [True]
    assert not replay.lease_alive(
        "scope-failed", owner=str(actor.user_id), tenant=str(actor.tenant_id)
    )


def test_limited_local_page_does_not_visit_unrequested_tail(monkeypatch):
    for i in range(40):
        replay.append("bounded-page", {"i": i})
    key = replay.scope_key("bounded-page", "", "")

    class BoundedPage(list):
        def __iter__(self):
            raise AssertionError("a limited local read scanned the whole stream")

        def __getitem__(self, index):
            assert isinstance(index, int) and index < 5
            return super().__getitem__(index)

    monkeypatch.setitem(replay._events, key, BoundedPage(replay._events[key]))
    first = replay.events_after("bounded-page", limit=1)
    assert [item["seq"] for item in first] == [1]
    assert [item["seq"] for item in replay.events_after("bounded-page", "2", limit=2)] == [3, 4]


@pytest.mark.parametrize("mode", ["done", "revoked", "unavailable"])
async def test_follower_reads_do_not_block_event_loop(monkeypatch, mode):
    loop_thread = threading.get_ident()
    calls = []
    auth_calls = 0

    async def authorize():
        nonlocal auth_calls
        auth_calls += 1
        return mode != "revoked" or auth_calls == 1

    def events_after(turn, cursor, *, owner, tenant):
        calls.append(("events", threading.get_ident(), turn, owner, tenant, cursor))
        if mode == "unavailable":
            raise replay.ReplayBackendUnavailable("offline")
        if cursor == "1-0":
            return [{"seq": "2-0", "payload": {"type": "token", "text": "kept"}}]
        return []

    def finish_status(turn, *, owner, tenant):
        calls.append(("finish", threading.get_ident(), turn, owner, tenant, None))
        return "done"

    monkeypatch.setattr(replay, "events_after", events_after)
    monkeypatch.setattr(replay, "finish_status", finish_status)
    chunks = [
        chunk
        async for chunk in chat_routes._follow_replay(
            "turn-read", "1-0", owner="7", tenant="2", authorize=authorize
        )
    ]
    assert calls and all(call[1] != loop_thread for call in calls)
    assert all(call[2:5] == ("turn-read", "7", "2") for call in calls)
    if mode == "done":
        assert [call[0] for call in calls] == ["events", "finish", "events"]
        assert calls[-1][-1] == "2-0"
        assert auth_calls == 2
        assert len(chunks) == 1 and b"kept" in chunks[0]
    elif mode == "revoked":
        assert len(chunks) == 1 and b"STREAM_ACCESS_REVOKED" in chunks[0]
        assert b"kept" not in chunks[0] and len(calls) == 1
    else:
        assert len(chunks) == 1 and b"REPLAY_UNAVAILABLE" in chunks[0]
        assert len(calls) == 1


async def test_resume_preflight_reads_run_in_thread_pool(monkeypatch):
    loop_thread = threading.get_ident()
    calls = []

    def has_replay(turn, *, owner, tenant):
        calls.append(("has", threading.get_ident(), turn, owner, tenant))
        return False

    def finish_status(turn, *, owner, tenant):
        calls.append(("finish", threading.get_ident(), turn, owner, tenant))
        return None

    monkeypatch.setattr(replay, "has_replay", has_replay)
    monkeypatch.setattr(replay, "finish_status", finish_status)
    monkeypatch.setattr(
        "app.infrastructure.auth.agent_principal.require_agent_principal",
        lambda request, x_user_id=None: AgentPrincipal(user_id="7", tenant_id="2"),
    )
    with pytest.raises(HTTPException) as exc_info:
        await chat_routes.ai_chat_stream_resume(_http_request(), turn_id="missing", after="0")
    assert exc_info.value.status_code == 404
    assert [call[0] for call in calls] == ["has", "finish"]
    assert all(call[1] != loop_thread and call[2:] == ("missing", "7", "2") for call in calls)

async def test_generation_replaced_after_worker_reply_cannot_release_event(trusted_actor, monkeypatch):
    actor = trusted_actor()
    turn = "scope-continuation"
    _start_scoped_replay(actor, turn)
    identity = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    replay.append(turn, {"type": "token", "text": "original pending"}, **identity)
    original = chat_routes.run_in_threadpool
    proofs = 0

    async def replaced_before_resume(call, *args, **kwargs):
        nonlocal proofs
        result = await original(call, *args, **kwargs)
        if call.__name__ == "original_at_source":
            proofs += 1
            if proofs == 4:
                replay.mark_finished(turn, **identity)
                _start_scoped_replay(actor, turn)
                replay.append(turn, {"type": "token", "text": "replacement"}, **identity)
                replay.mark_finished(turn, **identity)
        return result
    monkeypatch.setattr(chat_routes, "run_in_threadpool", replaced_before_resume)
    response = await chat_routes.ai_chat_stream_resume(actor.request, turn_id=turn, after="0")
    content = b"".join([chunk async for chunk in response.body_iterator])
    assert proofs == 4
    assert b"original pending" not in content and b"replacement" not in content
    assert b"STREAM_ACCESS_REVOKED" in content


async def test_twenty_scoped_resumes_use_real_redis_off_loop(trusted_actor, redis_client, monkeypatch, record_property):
    import statistics
    import time
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    actor = trusted_actor()
    turn = uuid.uuid4().hex
    prefix = "scoped-replay-test:" + uuid.uuid4().hex + ":"
    monkeypatch.setattr(rc_mod, "_redis_cache_instance", RedisCache(redis_client, prefix=prefix))
    identity = {"owner": str(actor.user_id), "tenant": str(actor.tenant_id)}
    _start_scoped_replay(actor, turn)
    original_runner = replay.runner_for(turn, **identity)
    replay.append(turn, {"type": "token", "text": "same original receipt"}, runner=original_runner, **identity)
    replay.mark_finished(turn, runner=original_runner, **identity)
    loop_thread = threading.get_ident()
    reader_threads = set()
    xrange = redis_client.xrange

    def slow_read(*args, **kwargs):
        reader_threads.add(threading.get_ident())
        time.sleep(0.010)
        return xrange(*args, **kwargs)
    monkeypatch.setattr(redis_client, "xrange", slow_read)
    app = FastAPI()
    app.include_router(chat_routes.router)

    @app.get("/health")
    async def health():
        return True

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:
        async def resume():
            response = await client.get("/ai/chat/stream/resume", params={"turn_id": turn}, headers=actor.headers)
            assert response.status_code == 200, response.text
            assert response.text.count("same original receipt") == 1, response.text
        batch = asyncio.gather(*(resume() for _ in range(20)))
        while not reader_threads and not batch.done():
            await asyncio.sleep(0.002)
        assert (await client.get("/health")).json() is True
        delays = []
        while not batch.done():
            due = time.perf_counter() + 0.005
            await asyncio.sleep(0.005)
            delays.append(max(0, time.perf_counter() - due) * 1000)
        await batch
    if delays:
        record_property("heartbeat_samples", len(delays))
        record_property("heartbeat_lag_p50_ms", round(statistics.median(delays), 3))
        record_property("heartbeat_lag_p95_ms", round(sorted(delays)[int(len(delays) * .95)], 3))
    record_property("reader_threads", len(reader_threads))
    assert 1 <= len(reader_threads) <= 40 and loop_thread not in reader_threads
    stream, status, lease = replay._redis_keys(replay.scope_key(turn, **identity), prefix)
    redis_client.delete(stream, status, lease)


async def test_cancelled_scope_publication_releases_original_slot_and_does_not_start_work(
    trusted_actor, monkeypatch
):
    actor = trusted_actor()
    started, proceed = threading.Event(), threading.Event()
    published, released = [], []
    loop_thread = threading.get_ident()
    original = replay.append
    def delayed(*args, **kwargs):
        started.set()
        assert proceed.wait(5)
        published.append(threading.get_ident())
        return original(*args, **kwargs)
    monkeypatch.setattr(replay, "append", delayed)
    monkeypatch.setattr(chat_routes, "assert_p2_elevated_claim_or_raise", lambda request: None)
    monkeypatch.setattr(chat_routes, "resolve_ai_tier", lambda request: "p1")
    monkeypatch.setattr("app.middleware.chat_stream_limit.acquire_chat_stream_slot", lambda: True)
    monkeypatch.setattr("app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: released.append(True))
    monkeypatch.setattr(chat_routes, "compat_chat_stream_async", lambda *a, **kw: pytest.fail("started business"))
    caller = asyncio.create_task(chat_routes.ai_unified_chat_stream(actor.request,
        chat_routes.XcagiCompatChatBody(message="observe", context={"turn_id": "cancel-marker", "conversation_id": "auth-session"})))
    assert await asyncio.to_thread(started.wait, 5)
    caller.cancel()
    await asyncio.sleep(0)
    caller.cancel()
    assert not released
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert released == [True] and len(published) == 1 and published[0] != loop_thread
    assert not replay.lease_alive("cancel-marker", owner=str(actor.user_id), tenant=str(actor.tenant_id))


async def test_real_redis_replacement_rejects_cancelled_original_write(redis_client, monkeypatch):
    turn = uuid.uuid4().hex
    owner = {"owner": "37", "tenant": "8"}
    prefix = "fenced-write-test:" + uuid.uuid4().hex + ":"
    monkeypatch.setattr(rc_mod, "_redis_cache_instance", RedisCache(redis_client, prefix=prefix))
    claimed, original = replay.claim_runner_with_token(turn, **owner)
    assert claimed and original is not None
    entered, advance = threading.Event(), threading.Event()

    def delayed():
        entered.set()
        assert advance.wait(5)
        replay.append(turn, {"type": "token", "text": "stale write"}, runner=original, **owner)
    pending = asyncio.create_task(chat_routes._replay_write(delayed, skip_before_start=True))
    assert await asyncio.to_thread(entered.wait, 5)
    pending.cancel()
    replay.release_runner(turn, runner=original, **owner)
    claimed, replacement = replay.claim_runner_with_token(turn, **owner)
    assert claimed and replacement is not None
    replay.append(turn, {"type": "token", "text": "new owner"}, runner=replacement, **owner)
    advance.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    replay.mark_finished(turn, runner=replacement, **owner)
    assert [r["payload"]["text"] for r in replay.events_after(turn, **owner)] == ["new owner"]
    redis_client.delete(*replay._redis_keys(replay.scope_key(turn, **owner), prefix))


async def test_online_preparation_failure_keeps_first_receipt_and_original_turn(monkeypatch):
    from app.application.ai_chat.compat import entry

    turn = "startup-evidence"
    scope = {"owner": "7", "tenant": "2"}
    assert replay.claim_runner(turn, **scope)
    body = chat_routes.XcagiCompatChatBody(
        message="read only", mode="online", context={"turn_id": turn}
    )
    monkeypatch.setattr(entry, "_prepare_compat_chat_body", lambda request, body: body)
    monkeypatch.setattr(entry, "assert_p2_elevated_claim_or_raise", lambda request: None)
    monkeypatch.setattr(entry, "_settle_dialogue_turn", lambda *args: None)
    monkeypatch.setattr("app.middleware.chat_stream_limit.release_chat_stream_slot", lambda: None)
    before_failure = []

    async def unavailable(body):
        before_failure.extend(replay.events_after(turn, **scope))
        raise RuntimeError("private startup failure")

    monkeypatch.setattr(entry, "_with_attachment_evidence", unavailable)
    await chat_routes._produce_replay(_http_request(), body, ai_tier="p1", turn_id=turn, **scope)
    assert len(before_failure) == 1
    first = before_failure[0]["payload"]
    assert (first["type"], first["phase"], first["turn_id"]) == ("tool_progress", "accepted", turn)
    assert "run_id" not in first and "result" not in first
    tail = replay.events_after(turn, before_failure[0]["seq"], **scope)
    assert len(tail) == 1
    failure = tail[0]["payload"]
    assert (failure["type"], failure["turn_id"]) == ("error", turn)
    assert failure["requires_reconciliation"] is True
    assert "private" not in failure["message"]
    assert replay.finish_status(turn, **scope) == "error"


@pytest.mark.parametrize("explicit_error", [False, True])
async def test_heartbeat_renewal_loss_cancels_original_producer(monkeypatch, explicit_error):
    from unittest.mock import Mock

    producer = asyncio.create_task(asyncio.Event().wait())
    runner = Mock()
    runner.reacquire.return_value = False
    if explicit_error:
        runner.reacquire.side_effect = replay.ReplayBackendUnavailable("expired")
    monkeypatch.setattr(chat_routes.asyncio, "sleep", AsyncMock())
    try:
        await asyncio.wait_for(chat_routes._renew_replay_lease(runner, producer), timeout=3)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(producer), timeout=1)
        runner.reacquire.assert_called_once_with()
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
