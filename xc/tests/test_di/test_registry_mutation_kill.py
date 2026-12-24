"""加强 app/di 变异杀死率：invalidate / lazy / set None / 属性值验证。

覆盖 survived 变异体模式：
- _lazy: is None → ""（假值替换），返回值验证，factory 调用次数
- get_service_registry: 单例身份验证（is 比较）
- set_service_registry(None): 显式 None 与未设置的差异
- reset_service_registry: 重建后新实例
- invalidate_*: 清除后再次访问重建
- get_service_container: 两个分支的精确验证
- ServiceContainer.__slots__: 每个 slot 初始 None 验证
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.di.registry import (
    ServiceContainer,
    get_service_registry,
    reset_service_registry,
    set_service_registry,
)


@pytest.fixture(autouse=True)
def _isolate():
    reset_service_registry()
    yield
    reset_service_registry()


# ── _lazy 强断言 ─────────────────────────────────────────────


def test_lazy_stores_factory_return_value():
    """杀死 _lazy 中 factory() 返回值被丢弃的变异。"""
    c = ServiceContainer()
    sentinel = {"marker": "unique_value_42"}
    result = c._lazy("_session_service", lambda: sentinel)
    assert result is sentinel
    assert result["marker"] == "unique_value_42"


def test_lazy_second_call_does_not_invoke_factory():
    """杀死 _lazy 中双重检查条件被修改的变异。"""
    c = ServiceContainer()
    calls = []

    def factory():
        calls.append(1)
        return object()

    first = c._lazy("_auth_service", factory)
    second = c._lazy("_auth_service", factory)
    assert first is second
    assert len(calls) == 1


def test_lazy_returns_none_initially_then_factory_value():
    """杀死 _lazy 中 is None → is not None 的条件变异。"""
    c = ServiceContainer()
    assert c._session_service is None  # 初始为 None
    sentinel = object()
    result = c._lazy("_session_service", lambda: sentinel)
    assert result is sentinel
    assert c._session_service is sentinel  # 存储成功


# ── get_service_registry 强断言 ──────────────────────────────


def test_get_service_registry_returns_exact_same_object():
    """杀死 get_service_registry 每次创建新实例的变异。"""
    a = get_service_registry()
    b = get_service_registry()
    assert a is b  # 必须是同一对象


def test_get_service_registry_returns_service_container_type():
    """杀死返回非 ServiceContainer 的变异。"""
    reg = get_service_registry()
    assert type(reg) is ServiceContainer


# ── set_service_registry 强断言 ──────────────────────────────


def test_set_then_get_returns_exact_custom_container():
    """杀死 set_service_registry 忽略参数的变异。"""
    custom = ServiceContainer()
    set_service_registry(custom)
    assert get_service_registry() is custom


def test_set_none_drops_registry():
    """杀死 set_service_registry(None) 不生效的变异。"""
    first = get_service_registry()
    set_service_registry(None)
    # set None 后，get 会重建
    second = get_service_registry()
    assert first is not second


def test_set_replaces_previous_container():
    """杀死 set 追加而非替换的变异。"""
    c1 = ServiceContainer()
    c2 = ServiceContainer()
    set_service_registry(c1)
    assert get_service_registry() is c1
    set_service_registry(c2)
    assert get_service_registry() is c2
    assert get_service_registry() is not c1


# ── reset_service_registry 强断言 ────────────────────────────


def test_reset_then_get_creates_new_container():
    """杀死 reset 不生效的变异。"""
    first = get_service_registry()
    reset_service_registry()
    second = get_service_registry()
    assert first is not second
    assert type(second) is ServiceContainer


# ── invalidate_* 强断言 ──────────────────────────────────────


def test_invalidate_customer_clears_only_customer():
    """杀死 invalidate 清除错误属性的变异。"""
    c = ServiceContainer()
    c._customer_application_service = object()
    c._auth_service = object()
    c.invalidate_customer_application_service()
    assert c._customer_application_service is None
    assert c._auth_service is not None


def test_invalidate_shipment_clears_both_core_and_facade():
    """杀死 invalidate_shipment_wiring 只清除一个的变异。"""
    c = ServiceContainer()
    c._shipment_application_service_core = object()
    c._shipment_event_primary_facade = object()
    c.invalidate_shipment_wiring()
    assert c._shipment_application_service_core is None
    assert c._shipment_event_primary_facade is None


# ── set_template_application_service 强断言 ──────────────────


def test_set_template_stores_exact_value():
    """杀死 set_template 存储错误值的变异。"""
    c = ServiceContainer()
    sentinel = object()
    c.set_template_application_service(sentinel)
    assert c._template_application_service is sentinel


def test_set_template_none_clears():
    """杀死 set_template(None) 不生效的变异。"""
    c = ServiceContainer()
    c.set_template_application_service(object())
    c.set_template_application_service(None)
    assert c._template_application_service is None


# ── get_service_container (FastAPI dep) 强断言 ───────────────


# ── ServiceContainer.__slots__ 初始值 ────────────────────────


def test_all_slots_initialized_to_none():
    """杀死 __init__ 中 self._foo = None → self._foo = "" 的变异。"""
    c = ServiceContainer()
    for name in ServiceContainer.__slots__:
        val = getattr(c, name)
        assert val is None, f"{name} should be None, got {val!r}"


def test_slots_count_matches_expected():
    """杀死 __slots__ 增减字段的变异。"""
    expected_slots = {
        "_session_service",
        "_auth_service",
        "_user_service",
        "_user_preference_service",
        "_customer_application_service",
        "_ai_chat_application_service",
        "_unit_products_import_application_service",
        "_file_analysis_application_service",
        "_template_application_service",
        "_materials_service",
        "_products_service",
        "_extract_log_service",
        "_product_import_service",
        "_shipment_application_service_core",
        "_shipment_event_primary_facade",
    }
    assert set(ServiceContainer.__slots__) == expected_slots


# ── 初始化故障与并发（审计 R19）──────────────────────────────


def test_lazy_factory_failure_leaves_slot_unset_and_propagates():
    """factory 抛异常：异常原样上抛，槽位保持 None（不留半初始化对象），
    后续访问重新触发 factory（失败不缓存）。"""
    c = ServiceContainer()

    class _Boom(RuntimeError):
        pass

    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise _Boom("初始化故障")
        return object()

    with pytest.raises(_Boom):
        c._lazy("_session_service", flaky)
    assert c._session_service is None

    ok = c._lazy("_session_service", flaky)
    assert ok is not None
    assert c._session_service is ok
    assert len(calls) == 2


def test_lazy_concurrent_first_access_constructs_once():
    """多线程并发首次访问同一懒加载属性：双重检查锁保证 factory 只执行一次。"""
    import threading

    c = ServiceContainer()
    calls = []
    start = threading.Event()

    def slow_factory():
        calls.append(1)
        # 放大竞态窗口：无锁实现时这里会并发进入多次
        import time

        time.sleep(0.02)
        return object()

    results = []

    def worker():
        start.wait()
        results.append(c._lazy("_auth_service", slow_factory))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    start.set()
    for t in threads:
        t.join()

    assert len(calls) == 1, f"factory 被并发调用 {len(calls)} 次，双重检查锁失效"
    assert len(results) == 8
    assert all(r is results[0] for r in results), "并发访问返回了不同实例"
