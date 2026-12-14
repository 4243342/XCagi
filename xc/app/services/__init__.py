from __future__ import annotations

from typing import TYPE_CHECKING

"""
服务层模块

提供业务逻辑服务，包括：
- 意图识别服务
- AI 对话服务
- 客户管理服务
- 产品管理服务
- 发货单服务
- 微信服务

注意：此模块已完全迁移到 DDD 分层架构。
- 工具服务在 app/utils/
- 基础设施在 app/infrastructure/
- 应用服务在 app/application/
- AI 引擎在 app/ai_engines/
- 领域服务在 app/domain/services/

此文件保留为统一导出入口。
"""

from app.ai_engines.deepseek.intent_service import DeepseekIntentClassifier
from app.ai_engines.rasa.nlu_service import RasaNLUService, get_rasa_nlu_service
from app.bootstrap import (
    get_ai_product_parser,
    get_extract_log_service,
    get_materials_service,
    get_product_import_service,
    get_products_service,
    get_unified_intent_recognizer,
)
from app.domain.shared_services.unified_intent_recognizer import (
    UnifiedIntentRecognizer,
)
from app.infrastructure.session.session_manager import SessionManager, get_session_manager
from app.domain.shared_services.conversation import (
    AIConversationService,
    get_ai_conversation_service,
    init_ai_conversation_service,
)
from app.domain.shared_services.auth_service import AuthService, get_auth_service
from app.domain.shared_services.extract_log_service import ExtractLogService

# Intent services - prefer domain layer; these are kept for backward compatibility.
# NOTE: printer_service is imported later to avoid circular import with application/print_app_service
from app.domain.shared_services.hybrid_intent_service import (
    HybridIntentService,
    get_hybrid_intent_service,
    hybrid_recognize_intents,
    hybrid_recognize_intents_sync,
)
from app.domain.shared_services.intent_confirmation_service import (
    IntentConfirmationService,
    get_confirmation_service,
)
from app.domain.shared_services.intent_service import (
    get_tool_key_with_negation_check,
    recognize_intents,
)

# Lazy imports for services that cause circular dependencies with application layer
# These are only imported when their getter functions are called
from app.domain.shared_services.user_service import UserService, get_user_service
from app.domain.shared_services.database_service import get_database_service
from app.utils.async_task.task_context import TaskContextService, get_task_context_service


from app.domain.shared_services.ai_product_parser import AIProductParser
from app.domain.shared_services.conversation_service import (
    ConversationService,
    get_conversation_service,
)
from app.domain.shared_services.session_service import SessionService, get_session_service
from app.domain.shared_services.system_service import SystemService, get_system_service
from app.domain.shared_services.tts_service import synthesize_to_data_uri
from app.domain.shared_services.user_preference_service import (
    UserPreferenceService,
    get_user_preference_service,
)

# Submodule-compat (debt19): `from app.services import user_memory_service`
from app.domain.shared_services import user_memory_service as user_memory_service
from app.domain.shared_services import printer_service as printer_service
from app.domain.shared_services import tools_workflow_common as tools_workflow_common
from app.domain.shared_services import kitten_ai_document as kitten_ai_document
from app.domain.shared_services import document_templates as document_templates_service

if TYPE_CHECKING:
    from app.ai_engines.bert import BertIntentClassifier
    from app.domain.shared_services.materials_service import MaterialsService
    from app.domain.shared_services.printer_service import PrinterService
    from app.domain.shared_services.product_import_service import ProductImportService
    from app.domain.shared_services.user_memory_service import (
        UserMemoryService,
        get_user_memory_service,
    )


from app.infrastructure.skills import execute_skill, get_skill_registry


def __dir__() -> list[str]:
    return sorted(set(globals()) | {"BertIntentClassifier"})


def __getattr__(name: str):
    """Expose migrated modules through legacy ``app.services`` imports (debt19)."""
    import sys
    from importlib import import_module

    if name == "BertIntentClassifier":
        # Keep optional BERT dependencies out of ordinary workflow tool imports.
        try:
            from app.ai_engines.bert import BertIntentClassifier
        except ModuleNotFoundError:
            return None
        return BertIntentClassifier
    if name == "UserMemoryService":
        from app.domain.shared_services.user_memory_service import UserMemoryService

        return UserMemoryService
    if name == "get_user_memory_service":
        from app.domain.shared_services.user_memory_service import get_user_memory_service

        return get_user_memory_service
    if name == "private_mod_delivery":
        from app.application import private_mod_delivery_app

        return private_mod_delivery_app

    # Explicit renames after debt19 splits / moves.
    aliases = {
        "work_order_ssot": "app.domain.shared_services.ssot",
        "work_order_gate": "app.domain.shared_services.gate",
    }
    candidates = []
    if name in aliases:
        candidates.append(aliases[name])
    candidates.extend(
        (
            f"app.domain.shared_services.{name}",
            f"app.domain.app_pure.{name}",
            f"app.application.{name}",
            f"app.mod_sdk.{name}",
        )
    )
    for target in candidates:
        try:
            mod = import_module(target)
        except ModuleNotFoundError:
            continue
        sys.modules[f"{__name__}.{name}"] = mod
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_printer_service() -> PrinterService:
    """获取打印机服务单例 (lazy to avoid circular imports)"""
    from app.domain.shared_services.printer_service import PrinterService

    return PrinterService()


from app.domain.shared_services.products_service import ProductsService


__all__ = [
    "recognize_intents",
    "get_tool_key_with_negation_check",
    "RasaNLUService",
    "get_rasa_nlu_service",
    "HybridIntentService",
    "get_hybrid_intent_service",
    "hybrid_recognize_intents",
    "hybrid_recognize_intents_sync",
    "get_ai_conversation_service",
    "init_ai_conversation_service",
    "AIConversationService",
    "get_task_context_service",
    "TaskContextService",
    "get_database_service",
    "get_system_service",
    "get_user_memory_service",
    "user_memory_service",
    "printer_service",
    "tools_workflow_common",
    "kitten_ai_document",
    "UserMemoryService",
    "ProductImportService",
    "get_product_import_service",
    "ExtractLogService",
    "get_extract_log_service",
    "IntentConfirmationService",
    "get_confirmation_service",
    "UnifiedIntentRecognizer",
    "get_unified_intent_recognizer",
    "BertIntentClassifier",
    "DeepseekIntentClassifier",
    "SessionManager",
    "get_session_manager",
    "ProductsService",
    "get_products_service",
    # PrinterService symbols provided by lazy functions below
    "get_printer_service",
    "get_label_printer",
    "get_document_printer",
    "get_printers",
    "OCRService",
    "get_ocr_service",
    "MaterialsService",
    "get_materials_service",
    "UserService",
    "get_user_service",
    "AuthService",
    "get_auth_service",
    "ConversationService",
    "get_conversation_service",
    "SessionService",
    "get_session_service",
    "SystemService",
    "get_system_service",
    "UserPreferenceService",
    "get_user_preference_service",
    "AIProductParser",
    "get_ai_product_parser",
    "get_skill_registry",
    "execute_skill",
    "synthesize_to_data_uri",
    "private_mod_delivery",
]
