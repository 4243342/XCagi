"""
产品库服务模块（性能优化版）

提供产品 CRUD 等业务逻辑，集成：
- 多级缓存（Redis + 本地）
- 查询优化
- 请求去重
- 性能监控
- 异步批量操作
"""

import logging
import time
from typing import Any, cast

from app.domain.product.ports import ProductRepository
from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

PRODUCT_CACHE_TTL = int(__import__("os").environ.get("XCAGI_PRODUCT_CACHE_TTL", "300"))
PRODUCT_LIST_CACHE_TTL = int(__import__("os").environ.get("XCAGI_PRODUCT_LIST_CACHE_TTL", "60"))


class ProductsService(NeuroEventPublisherMixin):
    """产品库服务类（性能优化版）"""

    def __init__(self, repository: ProductRepository | None = None):
        if repository is None:
            from app.infrastructure.repositories.product_repository_impl import (
                SQLAlchemyProductRepository,
            )

            repository = cast("ProductRepository", SQLAlchemyProductRepository())
        self._repository = repository

        self._cache = None
        self._query_optimizer = None
        self._deduplicator = None
        self._monitor = None

        try:
            from app.utils.performance.performance_initializer import get_performance_optimizer

            optimizer = get_performance_optimizer()

            if optimizer.redis_cache:
                self._cache = optimizer.redis_cache
            if optimizer.query_optimizer:
                self._query_optimizer = optimizer.query_optimizer
            if optimizer.request_deduplicator:
                self._deduplicator = optimizer.request_deduplicator
            if optimizer.performance_monitor:
                self._monitor = optimizer.performance_monitor
        except RECOVERABLE_ERRORS as e:
            logger.debug("性能优化组件加载失败: %s", e)

    def set_repository(self, repository: ProductRepository):
        self._repository = repository
        self._invalidate_product_cache()

    @staticmethod
    def _normalize_find_all_result(repo_result: Any) -> tuple[list[Any], int]:
        """Preserve the tuple, mapping and list contracts of deployed repositories."""
        if isinstance(repo_result, tuple) and len(repo_result) >= 2:
            return list(repo_result[0] or []), int(repo_result[1] or 0)
        if isinstance(repo_result, dict):
            products = list(repo_result.get("data") or [])
            total = repo_result.get("total")
            return products, int(repo_result.get("count", len(products)) if total is None else total)
        return (repo_result, len(repo_result)) if isinstance(repo_result, list) else ([], 0)

    def get_products(
        self,
        unit_name: str | None = None,
        model_number: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        per_page: int = 20,
        *, exact_models: tuple[str, ...] | None = None, fresh: bool = False,
    ) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化", "data": [], "total": 0}

        start_time = time.perf_counter()
        cache_key = None
        if self._cache and not fresh and exact_models is None and ((page == 1 and not model_number) or keyword is None):
            from app.domain.context.current_request import current_tenant_id, owned_tenant_id
            from app.request_active_mod_ctx import get_request_active_mod_id

            cache_key = (
                f"products:list:{current_tenant_id()}:{get_request_active_mod_id()}:"
                f"owned={owned_tenant_id() is not None}:{unit_name}:{model_number}:{keyword}:{page}:{per_page}"
            )
            if (cached := self._cache.get(cache_key)) is not None:
                return cast("dict[str, Any]", cached)
        result_page = self._repository.find_all(
            unit_name=unit_name, model_number=model_number, keyword=keyword, page=page, per_page=per_page,
            **({"exact_models": exact_models} if exact_models is not None else {}),
        )
        products, total = self._normalize_find_all_result(result_page)
        result = {
            "success": True, "total": total, "count": len(products), "_cached": False,
            "data": [p.to_dict() if hasattr(p, "to_dict") else p for p in products],
        }
        if self._monitor:
            self._monitor.record_metric(
                "get_products", (time.perf_counter() - start_time) * 1000, success=True, page=page, total=total
            )
        if cache_key:
            self._cache.set(cache_key, result, ttl=PRODUCT_LIST_CACHE_TTL)
            result["_cached"] = True
        return result

    def get_product_units(self) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化", "data": [], "count": 0}

        cache_key = "product_units:all"

        if self._cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cast("dict[str, Any]", cached)

        units = self._repository.find_product_units()
        result = {"success": True, "data": units, "count": len(units)}

        if self._cache:
            self._cache.set(cache_key, result, ttl=PRODUCT_CACHE_TTL * 2)

        return result

    def get_product(self, product_id: int) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化", "data": None}

        cache_key = f"product:{product_id}"

        if self._cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cast("dict[str, Any]", cached)

        result = self._repository.find_by_id(product_id)
        if result is None:
            return {"success": False, "message": "产品不存在", "data": None}

        response = {"success": True, "data": result}

        if self._cache:
            self._cache.set(cache_key, response, ttl=PRODUCT_CACHE_TTL)

        return response

    def create_product(self, data: dict[str, Any]) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化"}

        try:
            payload = dict(data or {})
            if "product_name" not in payload and payload.get("name"):
                payload["product_name"] = payload.get("name")
            if "price" not in payload and "unit_price" in payload:
                payload["price"] = payload.get("unit_price")
            if "model_number" not in payload and payload.get("product_code"):
                payload["model_number"] = payload.get("product_code")
            if "unit" not in payload:
                payload["unit"] = "个"

            result = self._repository.create(payload)

            self._invalidate_product_cache()

            if isinstance(result, dict):
                if not result.get("success", False):
                    return result
                normalized = {
                    "success": True,
                    "data": result.get("data", result),
                }
                if result.get("message"):
                    normalized["message"] = result["message"]
                if result.get("product_id") is not None:
                    normalized["product_id"] = result["product_id"]
                return normalized
            return {
                "success": True,
                "data": result.to_dict() if hasattr(result, "to_dict") else result,
            }
        except RECOVERABLE_ERRORS:
            logger.exception("创建产品失败")
            return {"success": False, "message": "产品创建失败，请稍后重试"}

    def update_product(self, product_id: int, data: dict[str, Any]) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化"}

        result = self._repository.update(product_id, data)
        self._invalidate_single_product_cache(product_id)
        return result

    def delete_product(self, product_id: int) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化"}
        success = self._repository.delete(product_id)

        if success:
            self._invalidate_single_product_cache(product_id)
            return {"success": True, "message": "产品删除成功"}
        return {"success": False, "message": "删除失败"}

    def batch_add_products(self, products_data: list[dict[str, Any]]) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化"}

        start_time = time.perf_counter()

        try:
            result = self._repository.batch_create(products_data)
            self._invalidate_product_cache()

            # Preserve the legacy optimized response as a projection of the
            # authoritative repository receipt, never a second write path.
            if self._query_optimizer and len(products_data) > 10:
                duration_ms = (time.perf_counter() - start_time) * 1000
                if "success_count" in result and "failed_count" in result:
                    result = {
                        **result,
                        "data": {
                            "success_count": result["success_count"],
                            "failed_count": result["failed_count"],
                            "errors": [
                                f"项目 {item['index'] + 1} 处理失败: {item['reason']}"
                                for item in result.get("failed_products", [])[:10]
                            ],
                            "duration_ms": round(duration_ms, 2),
                        },
                    }
            return result

        except RECOVERABLE_ERRORS:
            logger.exception("批量添加产品失败")
            return {"success": False, "message": "批量添加失败，请稍后重试"}

    def batch_delete_products(self, product_ids: list[int]) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化"}

        start_time = time.perf_counter()
        result = self._repository.batch_delete(product_ids)

        self._invalidate_product_caches(product_ids)

        duration_ms = (time.perf_counter() - start_time) * 1000
        if self._monitor:
            self._monitor.record_metric(
                "batch_delete_products", duration_ms, count=len(product_ids)
            )

        return result

    def _product_exists(self, product_id: int) -> bool:
        if self._repository is None:
            return False
        return self._repository.exists(product_id)

    def get_product_names(self, keyword: str | None = None) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {"success": False, "message": "服务未正确初始化", "data": [], "count": 0}

        cache_key = f"product_names:{keyword or 'all'}"

        if self._cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cast("dict[str, Any]", cached)

        names = self._repository.find_names(keyword)
        result = {"success": True, "data": names, "count": len(names)}

        if self._cache:
            self._cache.set(cache_key, result, ttl=PRODUCT_CACHE_TTL // 2)

        return result

    def export_to_excel(
        self,
        unit_name: str | None = None,
        keyword: str | None = None,
        template_id: str | None = None,
    ) -> dict[str, Any]:
        if self._repository is None:
            logger.error("ProductRepository 未注入")
            return {
                "success": False,
                "message": "服务未正确初始化",
                "file_path": None,
                "filename": None,
            }

        start_time = time.perf_counter()
        result = self._repository.export_to_excel(
            unit_name=unit_name, keyword=keyword, template_id=template_id
        )

        duration_ms = (time.perf_counter() - start_time) * 1000
        if self._monitor:
            self._monitor.record_metric(
                "export_to_excel", duration_ms, success=result.get("success", False)
            )

        return result

    def _invalidate_product_cache(self):
        """清除所有产品相关缓存"""
        if not self._cache:
            return

        try:
            patterns = [
                "products:list:*",
                "product_units:*",
                "product_names:*",
            ]

            for pattern in patterns:
                self._cache.clear_pattern(pattern)

            logger.debug("产品列表缓存已清除")

        except RECOVERABLE_ERRORS as e:
            logger.warning("清除产品缓存失败: %s", e)

    def _invalidate_single_product_cache(self, product_id: int):
        """清除单个产品的缓存"""
        self._invalidate_product_caches([product_id])

    def _invalidate_product_caches(self, product_ids: list[int]) -> None:
        if not self._cache:
            return
        for start in range(0, len(product_ids), 100):
            batch = product_ids[start : start + 100]
            try:
                self._cache.delete(*(f"product:{product_id}" for product_id in batch))
            except RECOVERABLE_ERRORS as e:
                logger.warning("清除产品缓存失败 [%s]: %s", batch, e)


from app.neuro_bus.neuro_service_instrumentation import instrument_service_layer_class

instrument_service_layer_class(ProductsService, "app.domain.shared_services.products_service")
