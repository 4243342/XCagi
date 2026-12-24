"""
应用服务层测试

测试应用服务的功能
"""

import os
import sys
from unittest.mock import MagicMock, Mock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

try:
    from app.domain.conversation.intent_recognition_service import IntentRecognitionService
except ModuleNotFoundError:
    # Legacy tuple-returning service removed; superseded by UnifiedIntentRecognizer (dict API).
    IntentRecognitionService = None

from app.application.customer_app_service import CustomerApplicationService
from app.application.extract_log_app_service import ExtractLogApplicationService
from app.application.material_app_service import MaterialApplicationService
from app.application.product_app_service import ProductApplicationService
from app.application.shipment_app_service import ShipmentApplicationService


class TestProductApplicationService:
    """测试产品应用服务"""

    def test_get_products(self):
        """测试获取产品列表"""
        mock_products_service = Mock()
        mock_products_service.get_products.return_value = {"success": True, "data": [], "total": 0}

        service = ProductApplicationService(products_service=mock_products_service)
        result = service.get_products()

        assert result["success"] is True
        mock_products_service.get_products.assert_called_once()

    def test_create_product_validation(self):
        """测试创建产品验证"""
        mock_products_service = Mock()
        service = ProductApplicationService(products_service=mock_products_service)

        result = service.create_product({"name": ""})
        assert result["success"] is False
        assert "不能为空" in result["message"]

    def test_get_product_statistics(self):
        """测试获取产品统计"""
        mock_products_service = Mock()
        mock_products_service.get_products.return_value = {"total": 10}

        service = ProductApplicationService(products_service=mock_products_service)
        result = service.get_product_statistics()

        assert result["success"] is True
        assert result["data"]["total_products"] == 10


class TestMaterialApplicationService:
    """测试原材料应用服务"""

    def test_get_materials(self):
        """测试获取原材料列表"""
        mock_repository = Mock()
        mock_repository.find_all.return_value = {"success": True, "data": [], "total": 0}

        service = MaterialApplicationService(repository=mock_repository)
        result = service.get_materials()

        assert result["success"] is True
        mock_repository.find_all.assert_called_once()

    def test_create_material_validation(self):
        """测试创建原材料验证"""
        mock_repository = Mock()
        service = MaterialApplicationService(repository=mock_repository)

        result = service.create_material({"name": ""})
        assert result["success"] is False
        assert "不能为空" in result["message"]

    def test_create_material_negative_price(self):
        """测试创建原材料负数价格验证"""
        mock_repository = Mock()
        service = MaterialApplicationService(repository=mock_repository)

        result = service.create_material({"name": "测试", "price": -100})
        assert result["success"] is False
        assert "负数" in result["message"]

    def test_get_material_not_found(self):
        """测试获取不存在的原材料"""
        mock_repository = Mock()
        mock_repository.find_by_id.return_value = None

        service = MaterialApplicationService(repository=mock_repository)
        result = service.get_material(999)

        assert result["success"] is False
        assert "不存在" in result["message"]

    def test_delete_material_success(self):
        """测试删除原材料成功"""
        mock_repository = Mock()
        mock_repository.delete.return_value = True

        service = MaterialApplicationService(repository=mock_repository)
        result = service.delete_material(1)

        assert result["success"] is True
        assert "成功" in result["message"]

    def test_delete_material_failure(self):
        """测试删除原材料失败"""
        mock_repository = Mock()
        mock_repository.delete.return_value = False

        service = MaterialApplicationService(repository=mock_repository)
        result = service.delete_material(1)

        assert result["success"] is False
        assert "失败" in result["message"]

    def test_batch_delete_materials(self):
        """测试批量删除原材料"""
        mock_repository = Mock()
        mock_repository.batch_delete.return_value = 3

        service = MaterialApplicationService(repository=mock_repository)
        result = service.batch_delete_materials([1, 2, 3])

        assert result["success"] is True
        assert result["deleted_count"] == 3

    def test_get_low_stock_materials(self):
        """测试获取低库存原材料"""
        mock_repository = Mock()
        mock_repository.find_low_stock.return_value = [{"name": "原材料A", "quantity": 5}]

        service = MaterialApplicationService(repository=mock_repository)
        result = service.get_low_stock_materials(threshold=10)

        assert result["success"] is True
        assert len(result["data"]) == 1


class TestExtractLogApplicationService:
    """测试提取日志应用服务"""

    def test_get_extract_logs(self):
        """测试获取提取日志列表"""
        mock_store = Mock()
        mock_store.find_all.return_value = {"success": True, "data": [], "total": 0}

        service = ExtractLogApplicationService(store=mock_store)
        result = service.get_extract_logs()

        assert result["success"] is True
        mock_store.find_all.assert_called_once()

    def test_get_extract_log_not_found(self):
        """测试获取不存在的日志"""
        mock_store = Mock()
        mock_store.find_by_id.return_value = None

        service = ExtractLogApplicationService(store=mock_store)
        result = service.get_extract_log(999)

        assert result["success"] is False
        assert "不存在" in result["message"]

    def test_create_extract_log(self):
        """测试创建提取日志"""
        mock_store = Mock()
        mock_store.create.return_value = {"success": True, "log_id": 1}

        service = ExtractLogApplicationService(store=mock_store)
        result = service.create_extract_log({"file_name": "test.xlsx"})

        assert result["success"] is True
        assert result["log_id"] == 1

    def test_delete_extract_log(self):
        """测试删除提取日志"""
        mock_store = Mock()
        mock_store.delete.return_value = {"success": True}

        service = ExtractLogApplicationService(store=mock_store)
        result = service.delete_extract_log(1)

        assert result["success"] is True

    def test_clear_old_logs(self):
        """测试清理旧日志"""
        mock_store = Mock()
        mock_store.clear_old.return_value = {"success": True, "deleted_count": 5}

        service = ExtractLogApplicationService(store=mock_store)
        result = service.clear_old_logs(days=30)

        assert result["success"] is True
        assert result["deleted_count"] == 5


class TestCustomerApplicationService:
    """测试客户应用服务"""

    def test_get_all_customers(self):
        """测试获取所有客户"""
        # 该服务已迁移为惰性 session（_get_session），不再有模块级 engine/SessionLocal；
        # 直接 patch 实例的 _get_session 即可隔离 DB。
        service = CustomerApplicationService()
        session_mock = MagicMock()
        query_mock = MagicMock()
        query_mock.count.return_value = 0
        query_mock.order_by.return_value = query_mock
        query_mock.offset.return_value = query_mock
        query_mock.limit.return_value = query_mock
        query_mock.all.return_value = []

        with patch.object(service, "_get_session", return_value=session_mock):
            session_mock.query.return_value = query_mock
            result = service.get_all()

            assert result["success"] is True


@pytest.mark.skipif(
    IntentRecognitionService is None,
    reason="legacy IntentRecognitionService removed; superseded by UnifiedIntentRecognizer (dict API)",
)
class TestIntentRecognitionService:
    """测试意图识别领域服务"""

    def test_recognize_shipment_intent(self):
        """测试识别发货意图"""
        service = IntentRecognitionService()
        intent, confidence, params = service.recognize("我想开一个发货单")

        assert intent.value == "shipment"
        assert confidence > 0

    def test_recognize_product_intent(self):
        """测试识别产品意图"""
        service = IntentRecognitionService()
        intent, confidence, params = service.recognize("产品型号")

        assert intent.value == "product"
        assert confidence > 0

    def test_recognize_unknown_intent(self):
        """测试识别未知意图"""
        service = IntentRecognitionService()
        intent, confidence, params = service.recognize("今天天气怎么样")

        assert intent.value == "unknown"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
