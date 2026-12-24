"""
XCAGI 前端兼容 API（FastAPI APIRouter）— 聚合入口。

子路由由 ``domains/<domain>/`` 实现；本文件仅聚合 router，无 legacy shim 依赖。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter

from app.fastapi_routes.domains.conversation.chat_routes import router as chat_router
from app.fastapi_routes.domains.conversation.history_routes import (
    router as conversation_extra_router,
)
from app.fastapi_routes.domains.customer.customer_routes import router as customer_router
from app.fastapi_routes.domains.misc.misc_routes import router as misc_router
from app.fastapi_routes.domains.product.catalog_routes import router as product_compat_router
from app.fastapi_routes.domains.template.template_routes import router as template_router
from app.neuro_bus.bus import get_neuro_bus
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["xcagi-compat"])

router.include_router(product_compat_router)

router.include_router(customer_router)
router.include_router(chat_router)
router.include_router(conversation_extra_router)
router.include_router(template_router)
router.include_router(misc_router)


def _register_router_events():
    # Startup diagnostics only — must never crash route registration, so this
    # boundary intentionally swallows any error from the bus probe.
    try:
        bus = get_neuro_bus()
        logger.info(
            "[XCAGICompat] 路由已注册到 NeuroBus，当前订阅者: %s",
            bus.get_stats().get("handlers", 0),
        )
    except RECOVERABLE_ERRORS as e:
        logger.debug("[XCAGICompat] NeuroBus 注册跳过: %s", e)


_register_router_events()
