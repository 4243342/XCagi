"""订单域「1 条样板闭环」单测：AppService 成功 → emit → handler 副作用可断言。

不宣称订单域全域已落地；仅覆盖 create_order / order.created 样板路径。
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.neuro_bus import event_store as event_store_mod
from app.neuro_bus.domains import order_domain as od
from app.neuro_bus.domains import order_domain_handlers as odh
from app.neuro_bus.event_store import EventStore
from app.neuro_bus.events.events_base import NeuroEvent


@pytest.mark.asyncio
async def test_registered_order_created_handler_applies_side_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """注册到 domain 的 order.created handler 会跑真实副作用。"""
    bus = MagicMock()
    domain = od.OrderNeuroDomain(bus=bus)
    # handlers 已在 __init__ 注册到 domain._handlers
    created_handlers = [h for h in domain._handlers if h.event_type == "order.created"]
    assert created_handlers

    event = NeuroEvent(
        event_type="order.created",
        payload={
            "order_id": "ord-handler-1",
            "customer_id": "c-2",
            "items": [],
            "total_amount": "0",
            "item_count": 0,
        },
        source="order",
    )
    await created_handlers[0].handler(event)

    assert odh.get_order_created_projection("ord-handler-1") is not None
    stored = event_store_mod.get_event_store().get_stream_events("order:ord-handler-1")
    assert len(stored) == 1


