from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.application.excel_export_limits import (
    MAX_EXPORT_COLUMNS,
    MAX_EXPORT_ROWS,
)
from app.domain.browser_contract import BROWSER_INPUT_SCHEMAS
from app.domain.enterprise_cognition.contracts import ENTERPRISE_INPUT_SCHEMAS
from app.domain.excel import EXCEL_HEADER_ROW
from app.domain.office_draft import DRAFT, DRAFT_SCHEMA
from app.domain.shared_services.kellai_tool_contract import KELLAI_INPUT_SCHEMAS
from app.domain.shared_services.tools_workflow_business_db import (
    BUSINESS_READ_FIELDS,
    BUSINESS_READ_ID_LIMIT,
)
from app.domain.task_lifecycle.subtask_contract import EmployeeAssignment

from .report_input_schemas import REPORT_INPUT_SCHEMAS


def _object_schema(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "required": required, "properties": properties}


_BUSINESS_ENTITIES = ["customers", "products", "materials", "shipment_records"]
_ELT_FILE_PATHS = {
    "type": "array",
    "items": {"type": "string"},
    "minItems": 1,
    "maxItems": 50,
    "description": "逐项列出本轮指定的文件名或上传 ID（最多 50 个）",
}
_ELT_PREVIEW_REVISION = {
    "type": "string",
    "pattern": "^[0-9a-f]{64}$",
    "description": "引用已有预演执行时必须提供用户核对的精确版本；请先读取 elt_import.preview",
}

_SHIPMENT_PRODUCTS_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "required": ["unit_price"],
        "allOf": [
            {"anyOf": [{"required": ["product_name"]}, {"required": ["name"]}]},
            {
                "anyOf": [
                    {"required": ["quantity_kg"]},
                    {
                        "required": ["quantity", "unit"],
                        "properties": {
                            "unit": {"pattern": "^(?:[kK][gG]|公斤|千克)$", "type": "string"}
                        },
                    },
                    {
                        "required": ["quantity", "quantity_unit"],
                        "properties": {
                            "quantity_unit": {
                                "pattern": "^(?:[kK][gG]|公斤|千克)$",
                                "type": "string",
                            }
                        },
                    },
                    {
                        "allOf": [
                            {
                                "anyOf": [
                                    {"required": ["quantity_tins"]},
                                    {"required": ["quantity", "unit"]},
                                    {"required": ["quantity", "quantity_unit"]},
                                ]
                            },
                            {
                                "anyOf": [
                                    {"required": ["tin_spec"]},
                                    {"required": ["spec_per_tin"]},
                                    {"required": ["spec"]},
                                    {"required": ["weight_per_unit"]},
                                ]
                            },
                        ]
                    },
                ]
            },
        ],
    },
}

_PRODUCTS_DELETE_INPUT = _object_schema(["id"], {"id": {"type": "integer"}})

_PRINT_TEST_INPUT = _object_schema(["printer_name"], {"printer_name": {"type": "string"}})

_SYSTEM_MAINTENANCE_DELETE_DATABASE_BACKUP_INPUT = _object_schema(
    ["backup_file"], {"backup_file": {"type": "string"}}
)

_EXCEL_TOOLKIT_VIEW_INPUT = _object_schema(
    ["file_path"],
    {
        "file_path": {"type": "string"},
        "sheet_name": {"type": "string"},
        "max_rows": {"type": "integer"},
    },
)

_EXCEL_TOOLKIT_MERGED_INPUT = _object_schema(
    ["file_path"], {"file_path": {"type": "string"}, "sheet_name": {"type": "string"}}
)

_DOCUMENT_TEMPLATE_INGEST_INPUT = _object_schema(
    [],
    {
        "file_path": {"type": "string"},
        "original_file_path": {"type": "string"},
        "filename": {"type": "string"},
        "template_name": {"type": "string"},
        "name": {"type": "string"},
        "template_scope": {"type": "string"},
        "business_scope": {"type": "string"},
        "source": {"type": "string"},
    },
)

_SALES_QUOTE_INPUT = {
    "type": "object",
    "required": ["items"],
    "anyOf": [{"required": ["customer_id"]}, {"required": ["customer_name"]}],
    "properties": {
        "customer_id": {"type": "integer", "title": "客户编号"},
        "customer_name": {"type": "string", "title": "客户名称"},
        "items": {
            "type": "array",
            "title": "报价明细",
            "items": _object_schema(
                ["quantity", "unit_price"],
                {
                    "product_id": {"type": "integer"},
                    "model_number": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit_price": {"type": "number"},
                },
            ),
        },
    },
}

_MEMORY_V2_REJECT_INPUT = _object_schema(
    ["memory_id"],
    {
        "memory_id": {"type": "string"},
        "reason": {"type": "string"},
    },
) | {"additionalProperties": False}

_OCR_RECOGNIZE_INPUT = _object_schema(["file_path"], {"file_path": {"type": "string"}})

_OCR_EXTRACT_INPUT = _object_schema(["text"], {"text": {"type": "string"}})


_SPECIAL_INPUT_SCHEMAS: dict[tuple[str, str], dict[str, Any]] = {
    **BROWSER_INPUT_SCHEMAS,
    **REPORT_INPUT_SCHEMAS,
    **KELLAI_INPUT_SCHEMAS,
    ("conversation_history", "read"): {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "before_id": {
                "type": "integer",
                "minimum": 1,
                "description": "读取该原始消息编号之前的消息，与after_id/message_id互斥",
            },
            "after_id": {
                "type": "integer",
                "minimum": 0,
                "description": "读取该原始消息编号之后的消息，与before_id/message_id互斥",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "消息数量上限，默认10",
            },
            "message_id": {
                "type": "integer",
                "minimum": 1,
                "description": "精确读取当前会话内的SQL消息编号",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "单条消息正文字符偏移，默认0；使用上次next_offset继续",
            },
            "max_chars": {
                "type": "integer",
                "minimum": 1,
                "maximum": 12000,
                "description": "单次返回正文总字符预算，默认6000；非全文片段会注明total_chars/next_offset",
            },
        },
    },
    ("business_db", "read"): {
        "type": "object",
        "required": ["entity"],
        "additionalProperties": False,
        "dependentSchemas": {"ids": {"maxProperties": 2}},
        "properties": {
            **{
                field: {"type": "string"}
                for field in sorted(set.union(*BUSINESS_READ_FIELDS.values()) - {"page", "per_page", "customer_id", "id"})
            },
            "page": {"type": "integer", "minimum": 1},
            "per_page": {"type": "integer", "minimum": 1},
            "customer_id": {"type": ["integer", "string"]},
            "entity": {"type": "string", "enum": _BUSINESS_ENTITIES},
            "ids": {
                "type": "array", "x-exact-array": True, "minItems": 1, "maxItems": BUSINESS_READ_ID_LIMIT,
                "items": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
                "uniqueItems": True,
                "description": "仅与 entity 一起使用。按输入顺序读取指定 ID，未命中的记录省略。",
            },
            "id": {"type": "integer", "minimum": 1},
        },
    },
    ("business_db", "write"): _object_schema(
        ["entity", "operation", "payload"],
        {
            "entity": {
                "type": "string",
                "enum": ["customers", "products", "materials", "shipment_records"],
            },
            "operation": {
                "type": "string",
                "enum": ["create", "ensure_exists", "upsert", "update", "delete", "batch_delete"],
            },
            "payload": {"type": "object"},
        },
    ),
    ("customers", "create"): _object_schema(
        ["unit_name"],
        {
            "unit_name": {"type": "string"},
            "customer_name": {"type": "string"},
            "name": {"type": "string"},
            "contact_person": {"type": "string"},
            "contact_phone": {"type": "string"},
            "contact_address": {"type": "string"},
            "address": {"type": "string"},
        },
    ),
    ("customers", "update"): _object_schema(
        ["id"],
        {
            "id": {"type": "integer"},
            "customer_id": {"type": "integer"},
            "unit_name": {"type": "string"},
            "customer_name": {"type": "string"},
            "name": {"type": "string"},
            "contact_person": {"type": "string"},
            "contact_phone": {"type": "string"},
            "contact_address": {"type": "string"},
            "address": {"type": "string"},
            "expected_version": {"type": "integer"},
        },
    ),
    ("customers", "delete"): _object_schema(
        ["id"],
        {
            "id": {"type": "integer"},
            "customer_id": {"type": "integer"},
            "force": {
                "type": "boolean",
                "description": "级联删除关联产品和发货记录，须有效登录及跨域编辑权限；不是仅忽略关联检查",
            },
        },
    ),
    ("customers", "batch_delete"): _object_schema(
        ["ids"],
        {
            "ids": {"type": "array"},
            "customer_ids": {"type": "array"},
            "force": {
                "type": "boolean",
                "description": "级联删除关联产品和发货记录，须有效登录及跨域编辑权限；不是仅忽略关联检查",
            },
        },
    ),
    ("customers", "clear"): _object_schema([], {}),
    ("products", "create"): _object_schema(
        ["name_or_model"],
        {
            "name_or_model": {"type": "string"},
            "unit_name": {"type": "string"},
            "product_name": {"type": "string"},
            "name": {"type": "string"},
            "model_number": {"type": "string"},
            "product_code": {"type": "string"},
            "specification": {"type": "string"},
            "unit_price": {"type": "number"},
            "price": {"type": "number"},
            "unit": {"type": "string"},
        },
    ),
    ("products", "update"): _object_schema(
        ["id"],
        {
            "id": {"type": "integer"},
            "product_name": {"type": "string"},
            "name": {"type": "string"},
            "model_number": {"type": "string"},
            "product_code": {"type": "string"},
            "specification": {"type": "string"},
            "unit_price": {"type": "number"},
            "price": {"type": "number"},
            "unit": {"type": "string"},
            "quantity": {"type": "number"},
        },
    ),
    ("products", "delete"): _PRODUCTS_DELETE_INPUT,
    ("products", "batch_create"): _object_schema(["products"], {"products": {"type": "array"}}),
    ("products", "batch_delete"): _object_schema(
        ["ids"], {"ids": {"type": "array"}, "product_ids": {"type": "array"}}
    ),
    ("products", "clear"): _object_schema([], {}),
    ("materials", "create"): _object_schema(
        ["name"],
        {
            "name": {"type": "string"},
            "material_name": {"type": "string"},
            "material_code": {"type": "string"},
            "category": {"type": "string"},
            "unit": {"type": "string"},
            "quantity": {"type": "number"},
            "min_stock": {"type": "number"},
            "min_quantity": {"type": "number"},
        },
    ),
    ("materials", "update"): _object_schema(
        ["id"],
        {
            "id": {"type": "integer"},
            "name": {"type": "string"},
            "category": {"type": "string"},
            "unit": {"type": "string"},
            "quantity": {"type": "number"},
            "min_stock": {"type": "number"},
        },
    ),
    ("materials", "delete"): _PRODUCTS_DELETE_INPUT,
    ("materials", "batch_delete"): _object_schema(
        [], {"ids": {"type": "array"}, "material_ids": {"type": "array"}}
    ),
    ("materials", "clear"): _object_schema([], {}),
    ("inventory", "create_storage_location"): _object_schema(
        [],
        {
            "warehouse_id": {},
            "code": {"type": "string"},
            "name": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("inventory", "update_storage_location"): _object_schema(
        ["location_id"],
        {
            "location_id": {"type": "integer"},
            "warehouse_id": {},
            "code": {"type": "string"},
            "name": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("inventory", "create_warehouse"): _object_schema(
        [],
        {
            "code": {"type": "string"},
            "name": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("inventory", "update_warehouse"): _object_schema(
        ["warehouse_id"],
        {
            "warehouse_id": {"type": "integer"},
            "code": {"type": "string"},
            "name": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("inventory", "delete_warehouse"): _object_schema(
        ["warehouse_id"], {"warehouse_id": {"type": "integer"}}
    ),
    ("inventory", "stock_in"): {
        "type": "object",
        "required": ["quantity"],
        "allOf": [
            {"anyOf": [{"required": ["product_id"]}, {"required": ["model_number"]}]},
            {"anyOf": [{"required": ["warehouse_id"]}, {"required": ["warehouse_name"]}]},
        ],
        "properties": {
            "model_number": {"type": "string", "title": "产品型号"},
            "warehouse_name": {"type": "string", "title": "入库仓库名称"},
            "product_id": {},
            "warehouse_id": {},
            "quantity": {"type": "number"},
            "batch_no": {"type": "string"},
            "location_id": {},
            "unit_price": {"type": "number"},
            "reference_type": {"type": "string"},
            "reference_id": {},
            "operator": {"type": "string"},
            "remark": {"type": "string"},
        },
    },
    ("inventory", "stock_out"): _object_schema(
        ["product_id", "warehouse_id", "quantity"],
        {
            "product_id": {"not": {"type": "null"}},
            "warehouse_id": {"not": {"type": "null"}},
            "quantity": {"type": "number"},
            "batch_no": {"type": "string"},
            "location_id": {},
            "unit_price": {"type": "number"},
            "reference_type": {"type": "string"},
            "reference_id": {},
            "operator": {"type": "string"},
            "remark": {"type": "string"},
        },
    ),
    ("inventory", "transfer"): _object_schema(
        ["product_id", "from_warehouse_id", "to_warehouse_id", "quantity"],
        {
            "product_id": {"not": {"type": "null"}},
            "from_warehouse_id": {"not": {"type": "null"}},
            "to_warehouse_id": {"not": {"type": "null"}},
            "quantity": {"type": "number"},
            "batch_no": {"type": "string"},
            "from_location_id": {},
            "to_location_id": {},
            "operator": {"type": "string"},
            "remark": {"type": "string"},
        },
    ),
    ("purchase", "create_supplier"): _object_schema(
        [],
        {
            "name": {"type": "string"},
            "contact_person": {"type": "string"},
            "contact_phone": {"type": "string"},
            "address": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("purchase", "update_supplier"): _object_schema(
        ["supplier_id"],
        {
            "supplier_id": {"type": "integer"},
            "name": {"type": "string"},
            "contact_person": {"type": "string"},
            "contact_phone": {"type": "string"},
            "address": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("purchase", "delete_supplier"): _object_schema(
        ["supplier_id"], {"supplier_id": {"type": "integer"}}
    ),
    ("purchase", "create_order"): _object_schema(
        [],
        {
            "supplier_id": {},
            "items": {"type": "array"},
            "order_date": {"type": "string"},
            "expected_date": {"type": "string"},
            "remark": {"type": "string"},
        },
    ),
    ("purchase", "update_order"): _object_schema(
        ["order_id"],
        {
            "order_id": {"type": "integer"},
            "supplier_id": {},
            "items": {"type": "array"},
            "status": {"type": "string"},
            "remark": {"type": "string"},
        },
    ),
    ("purchase", "approve_order"): _object_schema(
        ["order_id"], {"order_id": {"type": "integer"}, "approver": {"type": "string"}}
    ),
    ("purchase", "cancel_order"): _object_schema(["order_id"], {"order_id": {"type": "integer"}}),
    ("purchase", "create_inbound"): _object_schema(
        [],
        {
            "supplier_id": {},
            "order_id": {},
            "items": {"type": "array"},
            "inbound_date": {"type": "string"},
            "operator": {"type": "string"},
            "remark": {"type": "string"},
        },
    ),
    ("purchase", "post_return"): _object_schema(
        ["return_no", "inbound_id", "approval_request_id", "items"],
        {
            "return_no": {"type": "string", "minLength": 1, "maxLength": 50},
            "inbound_id": {"type": "integer", "minimum": 1},
            "approval_request_id": {"type": "integer", "minimum": 1},
            "items": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["inbound_item_id", "quantity"],
                    "additionalProperties": False,
                    "properties": {
                        "inbound_item_id": {"type": "integer", "minimum": 1},
                        "quantity": {"type": ["string", "number"]},
                    },
                },
            },
        },
    ),
    ("finance", "create_transaction"): _object_schema(
        ["transaction_type", "amount"],
        {
            "transaction_type": {
                "type": "string",
                "enum": [
                    "revenue",
                    "expense",
                    "receivable",
                    "payable",
                    "receipt",
                    "payment",
                    "adjustment",
                ],
            },
            "amount": {"type": "number"},
            "currency": {"type": "string"},
            "description": {"type": "string"},
            "reference_type": {"type": "string"},
            "reference_id": {"type": "string"},
            "transaction_date": {"type": "string"},
            "due_date": {"type": "string"},
            "status": {"type": "string"},
            "counterparty_name": {"type": "string"},
            "counterparty_id": {},
            "created_by": {"type": "string"},
        },
    ),
    ("finance", "update_transaction"): _object_schema(
        ["transaction_id"],
        {
            "transaction_id": {"type": "integer"},
            "amount": {"type": "number"},
            "currency": {"type": "string"},
            "description": {"type": "string"},
            "reference_type": {"type": "string"},
            "reference_id": {"type": "string"},
            "transaction_date": {"type": "string"},
            "due_date": {"type": "string"},
            "status": {"type": "string"},
            "counterparty_name": {"type": "string"},
            "counterparty_id": {},
        },
    ),
    ("finance", "delete_transaction"): _object_schema(
        ["transaction_id"], {"transaction_id": {"type": "integer"}}
    ),
    ("employee", "execute"): _object_schema(
        ["task"],
        {
            "employee_id": {
                "type": "string",
                "description": "员工包ID（如 xc-smart-accountant，可通过 capability_search 或 employee.list 查询）；也可填已安装员工包的精确名称（如 XC智能会计）",
            },
            "pack_id": {"type": "string"},
            "task": {"type": "string"},
            "input": {
                "type": "object",
                "properties": {
                    "user_request": {"type": "string"},
                    "assignments": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 256,
                        "items": EmployeeAssignment.model_json_schema(),
                        "description": "将任务自主拆分为独立任务提案；task_id 仅是本次提案内的局部标识，depends_on 和 {{task_id.field}} 引用前置任务。同一员工可承担多个任务，所有任务仍须通过原权限、审批与独立验收。",
                    },
                    "table_json": {
                        "type": "object",
                        "properties": {
                            "columns": {"type": "array", "items": {"type": "string"}},
                            "rows": {"type": "array", "items": {"type": "object"}},
                        },
                    },
                },
            },
        },
    ),
    ("employee", "context"): _object_schema(
        ["task"],
        {
            "employee_id": {"type": "string"},
            "pack_id": {"type": "string"},
            "task": {"type": "string"},
            "input": {"type": "object"},
        },
    ),
    ("business_event", "print_label"): _object_schema(
        ["document_name"],
        {
            "job_id": {"type": "string"},
            "document_name": {"type": "string"},
            "printer_id": {"type": "string"},
            "copies": {"type": "integer"},
        },
    ),
    ("business_event", "inventory_update"): _object_schema(
        ["product_id"],
        {
            "product_id": {"type": "string"},
            "warehouse_id": {"type": "string"},
            "delta": {"type": "integer"},
            "reason": {"type": "string"},
            "new_quantity": {"type": "integer"},
        },
    ),
    ("business_event", "shipment_create"): _object_schema(
        ["unit_name"],
        {
            "unit_name": {"type": "string"},
            "items": {"type": "array"},
            "contact_person": {"type": "string"},
            "contact_phone": {"type": "string"},
        },
    ),
    ("shipment_records", "create"): {
        "type": "object",
        "required": [],
        "allOf": [
            {"anyOf": [{"required": ["unit_name"]}, {"required": ["purchase_unit"]}]},
            {"anyOf": [{"required": ["products"]}, {"required": ["items"]}]},
        ],
        "properties": {
            "unit_name": {"type": "string"},
            "purchase_unit": {"type": "string"},
            "products": deepcopy(_SHIPMENT_PRODUCTS_SCHEMA),
            "items": deepcopy(_SHIPMENT_PRODUCTS_SCHEMA),
            "contact_person": {"type": "string"},
            "contact_phone": {"type": "string"},
        },
    },
    ("shipment_records", "update"): _object_schema(
        ["id"],
        {
            "id": {"type": "integer"},
            "unit_name": {"type": "string"},
            "purchase_unit": {"type": "string"},
            "products": {"type": "array"},
            "items": {"type": "array"},
            "date": {"type": "string"},
            "status": {"type": "string"},
        },
    ),
    ("shipment_records", "delete"): _PRODUCTS_DELETE_INPUT,
    ("shipment_records", "clear"): _object_schema([], {}),
    ("shipment_orders", "generate"): _object_schema(
        ["unit_name", "products"],
        {
            "unit_name": {"type": "string"},
            "purchase_unit": {"type": "string"},
            "products": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "product_name": {"type": "string"},
                        "model_number": {"type": "string"},
                        "quantity_tins": {"type": "number"},
                        "tin_spec": {"type": "number"},
                        "spec_per_tin": {"type": "number"},
                        "spec": {"type": "number"},
                        "weight_per_unit": {"type": "number"},
                        "quantity_kg": {"type": "number"},
                        "quantity": {"type": "number"},
                        "unit": {"type": "string"},
                        "quantity_unit": {"type": "string"},
                        "unit_price": {"type": "number"},
                    },
                },
            },
            "items": {"type": "array"},
            "date": {"type": "string"},
        },
    ),
    ("shipment_orders", "generate_batch"): _object_schema(
        ["shipments"], {"shipments": {"type": "array"}}
    ),
    ("shipment_orders", "print"): _object_schema(
        ["file_path"],
        {
            "file_path": {"type": "string"},
            "order_id": {},
            "printer_name": {"type": "string"},
        },
    ),
    ("shipment_orders", "clear_shipment"): _object_schema(
        ["purchase_unit"], {"purchase_unit": {"type": "string"}, "unit_name": {"type": "string"}}
    ),
    ("shipment_orders", "set_sequence"): _object_schema(
        ["sequence"], {"sequence": {"type": "integer"}}
    ),
    ("shipment_orders", "reset_sequence"): {"type": "object", "properties": {}},
    ("shipment_orders", "clear_all"): {"type": "object", "properties": {}},
    ("shipment_orders", "delete"): _object_schema(
        ["id"],
        {
            "id": {"type": "integer"},
            "shipment_id": {"type": "integer"},
            "order_id": {"type": "integer"},
            "order_number": {"type": "string"},
        },
    ),
    ("print", "print_document"): _object_schema(
        ["file_path"],
        {
            "file_path": {"type": "string"},
            "printer_name": {"type": "string"},
            "use_automation": {"type": "boolean"},
        },
    ),
    ("print", "print_label"): _object_schema(
        ["file_path"],
        {
            "file_path": {"type": "string"},
            "printer_name": {"type": "string"},
            "copies": {"type": "integer"},
        },
    ),
    ("print", "test"): _PRINT_TEST_INPUT,
    ("print", "save_printer_selection"): {
        "type": "object",
        "properties": {"document_printer": {"type": "string"}, "label_printer": {"type": "string"}},
    },
    ("print", "workflow_label_dispatch"): _object_schema(
        ["model_number"],
        {
            "model_number": {"type": "string"},
            "quantity": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    ),
    ("system_maintenance", "set_default_printer"): _PRINT_TEST_INPUT,
    ("system_maintenance", "enable_startup"): _object_schema([], {}),
    ("system_maintenance", "disable_startup"): _object_schema([], {}),
    ("system_maintenance", "backup_database"): _object_schema([], {}),
    (
        "system_maintenance",
        "delete_database_backup",
    ): _SYSTEM_MAINTENANCE_DELETE_DATABASE_BACKUP_INPUT,
    ("system_maintenance", "restore_database"): _SYSTEM_MAINTENANCE_DELETE_DATABASE_BACKUP_INPUT,
    ("system_maintenance", "clear_performance_cache"): _object_schema(
        [], {"pattern": {"type": "string"}}
    ),
    ("system_maintenance", "invalidate_performance_cache"): _object_schema(
        ["keys"], {"keys": {"type": "array", "minItems": 1}}
    ),
    ("system_maintenance", "reinitialize_performance"): _object_schema([], {}),
    ("excel_analysis", "export"): _object_schema(
        ["file_path", "rows"],
        {
            "file_path": {
                "type": "string",
                "pattern": r"[\s\S]*[^/\\]\.(?:[cC][sS][vV]|[xX][lL][sS][xX])$",
            },
            "rows": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_EXPORT_ROWS,
                "items": {"type": "object", "maxProperties": MAX_EXPORT_COLUMNS},
            },
        },
    ),
    ("excel_analysis", "query"): {
        **_object_schema(
            ["file_path"],
            {
                "file_path": {"type": "string"},
                "query_expression": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2048,
                    "pattern": r"[\s\S]*\S[\s\S]*",
                    "description": "根据用户问题与实际列名生成筛选表达式，如 count > 1 and item in ['paint']；仅支持列名、字面量、比较、布尔与算术运算，不接受函数调用或 Python 代码。",
                },
                "question": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "pattern": r"[\s\S]*\S[\s\S]*",
                    "description": "按真实列样本生成有界只读JSON查询计划；与query_expression互斥，不接受Python代码",
                },
                "sheet_name": {"type": "string"},
                "header_row": EXCEL_HEADER_ROW,
                "offset": {"type": "integer"},
                "max_rows": {"type": "integer"},
            },
        ),
        "oneOf": [
            {"required": ["question"]},
            {"required": ["query_expression"]},
        ],
    },
    ("elt_import", "preview"): _object_schema(
        [],
        {
            "run_id": {
                "type": "string",
                "description": "只读查看已有预演或回执；不会新建或执行导入",
            },
            "file_path": {
                "type": "string",
                "description": "已上传的单个文件名或上传记录 ID（不是本地目录路径）",
            },
            "file_paths": _ELT_FILE_PATHS,
            "valid_rows_only": {"type": "boolean"},
            "accept_suggested": {
                "type": "boolean",
                "description": "用户接受 AI 建议映射时传 true，映射置信度不再阻断预演",
            },
        },
    ),
    ("elt_import", "execute"): _object_schema(
        [],
        {
            "file_paths": _ELT_FILE_PATHS,
            "run_id": {"type": "string", "description": "单个预演编号"},
            "preview_revision": _ELT_PREVIEW_REVISION,
            "preview_revisions": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "description": "run_ids 中每个已有预演编号对应的精确已核对版本，不能遗漏",
            },
            "run_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 50,
                "description": "整批预演编号（最多 50 个），与 run_id 二选一",
            },
            "valid_rows_only": {"type": "boolean"},
            "accept_suggested": {
                "type": "boolean",
                "description": "用户明确接受 AI 建议映射时传 true，可免去逐字段确认",
            },
        },
    )
    | {"dependentRequired": {"run_id": ["preview_revision"], "run_ids": ["preview_revisions"]}},
    ("excel_import", "execute_import"): {
        "type": "object",
        "oneOf": [{"required": ["run_id"]}, {"required": ["pending_import_id"]}],
        "dependentRequired": {"run_id": ["preview_revision"]},
        "not": {
            "anyOf": [
                {"required": ["run_ids"]},
                {"required": ["file_paths"]},
                {"required": ["preview_revisions"]},
            ]
        },
        "properties": {
            "run_id": {
                "type": "string",
                "minLength": 1,
                "pattern": r"^[^,;，；\s]+$",
                "description": "elt_import.preview 返回的预演编号，按已核对预演执行导入",
            },
            "preview_revision": _ELT_PREVIEW_REVISION,
            "valid_rows_only": {"type": "boolean"},
            "pending_import_id": {"type": "string"},
        },
    },
    ("excel_import", "import_records"): _object_schema(
        ["records"], {"records": {"type": "array"}, "source": {"type": "string"}}
    ),
    ("excel_analyzer", "analyze"): _object_schema(
        ["file_path"],
        {
            "file_path": {"type": "string"},
            "sheet_name": {"type": "string"},
            "output_json": {"type": "string"},
        },
    ),
    ("excel_toolkit", "view"): _EXCEL_TOOLKIT_VIEW_INPUT,
    ("excel_toolkit", "merged"): _EXCEL_TOOLKIT_MERGED_INPUT,
    ("excel_toolkit", "styles"): _EXCEL_TOOLKIT_VIEW_INPUT,
    ("excel_toolkit", "structure"): _EXCEL_TOOLKIT_MERGED_INPUT,
    ("label_template_generator", "execute"): _object_schema(
        ["image_path"],
        {
            "image_path": {"type": "string"},
            "class_name": {"type": "string"},
            "output_file": {"type": "string"},
            "enable_ocr": {"type": "boolean"},
            "verbose": {"type": "boolean"},
        },
    ),
    ("document_template", "create"): _object_schema(
        [],
        {
            "name": {"type": "string"},
            "template_name": {"type": "string"},
            "template_type": {"type": "string"},
            "business_scope": {"type": "string"},
            "category": {"type": "string"},
            "source": {"type": "string"},
            "file_path": {"type": "string"},
            "original_file_path": {"type": "string"},
            "fields": {"type": "array"},
            "preview_data": {"type": "object"},
        },
    ),
    ("document_template", "update"): _object_schema(
        ["id"],
        {
            "id": {"not": {"type": "null"}},
            "name": {"type": "string"},
            "template_name": {"type": "string"},
            "template_type": {"type": "string"},
            "business_scope": {"type": "string"},
            "category": {"type": "string"},
            "source": {"type": "string"},
            "file_path": {"type": "string"},
            "original_file_path": {"type": "string"},
            "fields": {"type": "array"},
            "preview_data": {"type": "object"},
            "enforce_scope_match": {"type": "boolean"},
            "replace_mode": {"type": "boolean"},
        },
    ),
    ("document_template", "delete"): _object_schema(["id"], {"id": {"not": {"type": "null"}}}),
    ("document_template", "list"): _object_schema(
        [],
        {
            "query": {"type": "string"},
            "name": {"type": "string"},
            "category": {"type": "string"},
            "template_type": {"type": "string"},
            "business_scope": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
    ),
    ("document_template", "clear"): _object_schema([], {}),
    ("document_template", "ingest"): _DOCUMENT_TEMPLATE_INGEST_INPUT,
    ("document_template", "upload"): _DOCUMENT_TEMPLATE_INGEST_INPUT,
    ("dataset_rag", "query"): _object_schema(
        ["dataset_id", "query"],
        {
            "dataset_id": {"type": "string"},
            "query": {"type": "string"},
            "tenant_id": {"type": "string"},
            "top_k": {"type": "integer"},
            "version": {"type": "string"},
            "metadata_filter": {"type": "object"},
            "rerank": {"type": "boolean"},
            "include_answer": {"type": "boolean"},
        },
    ),
    ("dataset_rag", "ingest_document"): _object_schema(
        ["dataset_id"],
        {
            "dataset_id": {"type": "string"},
            "source": {"type": "string"},
            "text": {"type": "string"},
            "file_path": {"type": "string"},
            "document_id": {"type": "string"},
            "tenant_id": {"type": "string"},
            "version": {"type": "string"},
            "version_label": {"type": "string"},
            "chunk_strategy": {"type": "string", "enum": ["semantic", "fixed"]},
            "chunk_size": {"type": "integer"},
            "chunk_overlap": {"type": "integer"},
            "metadata": {"type": "object"},
            "access_context": {"type": "object"},
        },
    ),
    ("dataset_rag", "diff_versions"): _object_schema(
        ["dataset_id", "source", "from_version"],
        {
            "dataset_id": {"type": "string"},
            "source": {"type": "string"},
            "tenant_id": {"type": "string"},
            "from_version": {"type": "string"},
            "to_version": {"type": "string"},
            "access_context": {"type": "object"},
        },
    ),
    ("dataset_rag", "rollback_version"): _object_schema(
        ["dataset_id", "source", "target_version"],
        {
            "dataset_id": {"type": "string"},
            "source": {"type": "string"},
            "tenant_id": {"type": "string"},
            "target_version": {"type": "string"},
            "metadata": {"type": "object"},
            "access_context": {"type": "object"},
        },
    ),
    ("dataset_rag", "rebuild_index"): _object_schema(
        ["dataset_id"],
        {
            "dataset_id": {"type": "string"},
            "tenant_id": {"type": "string"},
            "metadata_filter": {"type": "object"},
            "background": {"type": "boolean"},
            "max_attempts": {"type": "integer"},
            "access_context": {"type": "object"},
        },
    ),
    ("dataset_rag", "cancel_rebuild"): _object_schema(
        ["dataset_id", "job_id"],
        {
            "dataset_id": {"type": "string"},
            "job_id": {"type": "string"},
            "access_context": {"type": "object"},
        },
    ),
    ("sales", "quote"): _SALES_QUOTE_INPUT,
    ("dataset_rag", "delete_document"): _object_schema(
        ["dataset_id", "document_id"],
        {
            "dataset_id": {"type": "string"},
            "document_id": {"type": "string"},
            "access_context": {"type": "object"},
        },
    ),
    ("dataset_rag", "update_document_acl"): _object_schema(
        ["dataset_id", "document_id", "acl"],
        {
            "dataset_id": {"type": "string"},
            "document_id": {"type": "string"},
            "acl": {"type": "object", "minProperties": 0},
            "access_context": {"type": "object"},
        },
    ),
    ("dataset_rag", "clear_dataset"): _object_schema(
        ["dataset_id"],
        {
            "dataset_id": {"type": "string"},
            "tenant_id": {"type": "string"},
            "access_context": {"type": "object"},
        },
    ),
    ("memory_v2", "propose_candidate"): _object_schema(
        ["memory_type", "key", "value"],
        {
            "memory_type": {"type": "string", "enum": ["preference", "entity", "episodic"]},
            "type": {"type": "string"},
            "key": {"type": "string"},
            "value": {},
            "source": {"type": "string"},
            "confidence": {"type": "number"},
            "evidence": {"type": "array"},
        },
    )
    | {"additionalProperties": False},
    ("memory_v2", "confirm"): _object_schema(
        ["memory_id"],
        {
            "memory_id": {"type": "string"},
            "correction": {"type": "object"},
        },
    )
    | {"additionalProperties": False},
    ("memory_v2", "reject"): _MEMORY_V2_REJECT_INPUT,
    ("memory_v2", "correct"): _object_schema(
        ["memory_id"],
        {
            "memory_id": {"type": "string"},
            "key": {"type": "string"},
            "value": {},
            "reason": {"type": "string"},
        },
    )
    | {"additionalProperties": False},
    ("memory_v2", "delete"): _MEMORY_V2_REJECT_INPUT,
    ("template_extract", "extract"): _object_schema(
        ["file_path"],
        {
            "file_path": {"type": "string"},
            "sheet_name": {"type": "string"},
            "template_name": {"type": "string"},
            "template_scope": {"type": "string"},
        },
    ),
    ("unit_products_import", "execute_import"): _object_schema(
        ["saved_name", "unit_name"],
        {
            "saved_name": {"type": "string"},
            "unit_name": {"type": "string"},
            "create_purchase_unit": {"type": "boolean"},
            "skip_duplicates": {"type": "boolean"},
        },
    ),
    ("excel_vector_index", "execute"): _object_schema(
        ["file_path"],
        {
            "file_path": {"type": "string"},
            "index_name": {"type": "string"},
            "index_id": {"type": "string"},
        },
    ),
    ("excel_vector_index", "query"): _object_schema(
        ["index_id", "query"],
        {
            "index_id": {"type": "string"},
            "query": {"type": "string"},
            "top_k": {"type": "integer"},
        },
    ),
    ("ocr", "recognize"): _OCR_RECOGNIZE_INPUT,
    ("ocr", "request"): _object_schema(
        ["request_id", "image_url"],
        {
            "request_id": {"type": "string"},
            "image_url": {"type": "string"},
            "ocr_type": {"type": "string"},
        },
    ),
    ("ocr", "extract"): _OCR_EXTRACT_INPUT,
    ("ocr", "analyze"): _OCR_EXTRACT_INPUT,
    ("ocr", "recognize_and_extract"): _OCR_RECOGNIZE_INPUT,
    ("generate_office_document", "execute"): _object_schema(
        [],
        {
            DRAFT: DRAFT_SCHEMA,
            "user_request": {
                "type": "string",
                "description": "无模板自由生成时的业务需求描述；传 rows/values 或模板参数时不强制",
            },
            "prompt": {"type": "string", "description": "同 user_request"},
            "request": {"type": "string", "description": "同 user_request"},
            "output_format": {
                "type": "string",
                "enum": ["docx", "xlsx"],
                "description": "输出格式；不传时按模板类型决定（Word 模板 docx，Excel 模板 xlsx），非模板 rows 默认 xlsx",
            },
            "template_id": {
                "type": "string",
                "description": "模板库模板 ID（先用 document_template.list 查询；按模板套打生产单/对账单必传）",
            },
            "template_name": {
                "type": "string",
                "description": "模板名称（如 客户欠款对账单模板、26年生产单模板）",
            },
            "template": {
                "type": "string",
                "description": "模板名称或 ID（template_id/template_name 的别名）",
            },
            "file_path": {"type": "string"},
            "source_file": {"type": "string"},
            "sheet_name": {"type": "string", "description": "Excel 模板工作表名（可选）"},
            "rows": {
                "type": "array",
                "items": {"type": "object"},
                "description": "明细行 {列名: 值} 列表；模板套打对应 Excel 明细表，非模板生成真实表格",
            },
            "values": {
                "type": "object",
                "additionalProperties": True,
                "description": "模板字段名到值的映射（套打填充字段）；非模板时生成键值汇总表",
            },
            "replacements": {"type": "object", "additionalProperties": True, "description": "模板占位符替换映射"},
            "field_mapping": {"type": "object", "additionalProperties": True, "description": "业务字段到模板列名的映射"},
            "output_name": {"type": "string", "description": "输出文件名（可含 .xlsx/.docx 后缀）"},
        },
    ),
    ("sales", "create_order"): _SALES_QUOTE_INPUT,
    **ENTERPRISE_INPUT_SCHEMAS,
}

# Computer Use stays in the existing desktop tool catalog; adapters validate the
# discriminated action contracts before issuing any input.
_COMPUTER_REQUEST = {"type": "string", "minLength": 1, "maxLength": 128}
_SPECIAL_INPUT_SCHEMAS[("desktop_automation", "computer_status")] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
_SPECIAL_INPUT_SCHEMAS[("desktop_automation", "computer_observe")] = {
    "type": "object",
    "properties": {
        "app_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "pattern": "^[a-z0-9][a-z0-9_-]{0,63}$",
            "description": "只观察此宿主登记应用。当前平台适配器无法证明窗口画面隔离，返回未支持；不回退主屏或生成执行快照。",
        },
        "include_controls": {
            "type": "boolean",
            "description": "可选。观察前台窗口的 Windows UI Automation 或 macOS 辅助功能控件。",
        },
        "grounding_query": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "要定位的控件名称或视觉描述。执行必须另行审批并绑定本次快照。",
        },
        "grounding_mode": {
            "type": "string",
            "enum": ["text", "visual"],
            "description": "默认 text 检查原生控件和本机 OCR。visual 需要 grounding_query，可用本地 UI-TARS 提供只读坐标建议。",
        },
    },
    "additionalProperties": False,
}
for _action in ("computer_result", "computer_stop"):
    _SPECIAL_INPUT_SCHEMAS[("desktop_automation", _action)] = {
        **_object_schema(["request_id"], {"request_id": _COMPUTER_REQUEST}),
        "additionalProperties": False,
    }
_SPECIAL_INPUT_SCHEMAS[("desktop_automation", "computer_execute")] = {
    **_object_schema(
        ["request_id", "target", "steps"],
        {
            "request_id": _COMPUTER_REQUEST,
            "target": {"type": "string", "enum": ["browser", "desktop"]},
            "snapshot_id": {
                "type": "string",
                "description": "desktop 必须使用 computer_observe 最新返回的 snapshot_id，120秒内且仅用一次",
            },
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {"action": {"type": "string"}},
                },
                "description": 'browser: navigate(url), click(target), hover(target) 展开悬停菜单，dblclick(target) 双击表格单元格等控件，fill(target,text), press(target,key), select(target,value), check(target,checked); target 如 {"role":"button","name":"保存"}、{"label":"姓名"}、{"test_id":"save"} 或 {"selector":"#save"}。desktop: click(x,y), move(x,y), drag(x,y,to_x,to_y), type(text), press(keys), scroll(x,y,clicks)；唯一文字目标可单步 click_text(text)，使用同一文字查询的快照；目标移动时检查 recovery.snapshot_id 并发起新的审批。Windows 和 macOS 可对原生控件快照中的唯一按钮单步 invoke_button(automation_id)。本地视觉模型给出候选点后，可单步 click_visual(query,x,y)，提交原查询和已审核的输入坐标；界面变化后需要重新观察和审批。Windows 和 Linux X11 的另存为对话框可在已聚焦且支持绝对路径的文件名框中执行 type_output_path()、press(["enter"])，同时声明 output_file。macOS 先用 computer_observe(include_controls=true) 确认 native_controls.native_save_panel 为 true；保持原生保存面板的文件名框聚焦，用相同步骤和 output_file 存入任务目录。坐标使用截图返回的 input_width/input_height。',
            },
            "verification": {
                "type": "object",
                "description": 'browser 后置回读 {"kind":"text|value|url|visible|checked","target":{...},"expected":...}，url 不带 target，visible/checked 的 expected 为布尔值。desktop 为 {"pixels":[{"x":0,"y":0,"rgb":[0,0,0],"tolerance":0}]}，像素为截图物理坐标，仅证明视觉条件。也可独立声明 {"sales_order_state":{"order_id":42,"from":"quote","to":"confirmed"}}，按当前租户和销售权限核对指定订单的前后状态。文件后置条件 {"output_file":{"name":"report.csv","size_bytes":42,"sha256":"<64位小写十六进制>"}} 核对 1 字节至 1 MiB 的新 TXT 或 CSV，并归档到本任务。未提供时任务保持未核验。',
            },
        },
    ),
    "additionalProperties": False,
}


def _workbook_input_schema(name: str, required: list[str]) -> dict[str, Any]:
    from app.application.tools.workflow_tools.catalog_excel import excel_tool_specs

    function = next(
        tool["function"] for tool in excel_tool_specs() if tool["function"]["name"] == name
    )
    schema: dict[str, Any] = deepcopy(function["parameters"])
    schema["properties"].pop("action", None)
    schema["required"] = required
    return schema


def workbook_input_schemas() -> dict[tuple[str, str], dict[str, Any]]:
    """Reuse the public catalog after ToolSpec initialization, without eager tool imports."""
    from app.domain.workbook_write_contract import (
        WORKBOOK_READER,
        WORKBOOK_WRITE_INPUT,
        WORKBOOK_WRITER,
    )

    schemas = {
        ("excel_analysis", "read"): _workbook_input_schema("excel_analysis", []),
        ("excel_analysis", "structure"): _workbook_input_schema("excel_analysis", ["file_path"]),
        ("excel_analysis", "aggregate"): _workbook_input_schema(
            "excel_analysis", ["file_path", "metrics"]
        ),
        ("excel_join_compare", "join"): _workbook_input_schema(
            "excel_join_compare", ["file_paths", "join_keys"]
        ),
        ("excel_join_compare", "diff"): _workbook_input_schema(
            "excel_join_compare", ["file_path_a", "file_path_b", "key_columns"]
        ),
    }
    schemas[("excel_analysis", "read")]["anyOf"] = [
        {"required": ["file_path"]},
        {"required": ["file_paths"]},
    ]
    native_fields = (
        "view",
        "table_id",
        "expected_sha256",
        "cursor",
        "row_range",
        "native_columns",
        "column_types",
        "offset",
        "max_rows",
    )
    for action in ("query", "statistics"):
        schema = deepcopy(_SPECIAL_INPUT_SCHEMAS[("excel_analysis", action)])
        # Keep query's oneOf and expression restrictions, and statistics'
        # existing verification fields; the public catalog owns native inputs.
        schema["properties"].update(
            {
                field: deepcopy(schemas[("excel_analysis", "read")]["properties"][field])
                for field in native_fields
            }
        )
        if action == "statistics":
            schema["properties"]["query_expression"] = deepcopy(
                _SPECIAL_INPUT_SCHEMAS[("excel_analysis", "query")]["properties"][
                    "query_expression"
                ]
            )
        schemas[("excel_analysis", action)] = schema
    schemas[("excel_join_compare", "join")]["properties"]["file_paths"].update(
        minItems=2, maxItems=2
    )
    for action, key in (("join", "join_keys"), ("diff", "key_columns")):
        schemas[("excel_join_compare", action)]["properties"][key]["minItems"] = 1
    employee = deepcopy(_SPECIAL_INPUT_SCHEMAS[("employee", "execute")])
    employee["allOf"] = [
        {
            "if": {
                "anyOf": [
                    {"required": [key], "properties": {key: {"const": WORKBOOK_WRITER}}}
                    for key in ("employee_id", "pack_id", "tool_name", "id")
                ]
            },
            "then": {"required": ["input"], "properties": {"input": WORKBOOK_WRITE_INPUT}},
        },
        {
            "if": {
                "anyOf": [
                    {"required": [key], "properties": {key: {"const": WORKBOOK_READER}}}
                    for key in ("employee_id", "pack_id", "tool_name", "id")
                ]
            },
            "then": {
                "required": ["input"],
                "properties": {
                    "input": {
                        "type": "object",
                        "anyOf": [
                            {
                                "required": [key],
                                "properties": {key: {"type": "string", "minLength": 1}},
                            }
                            for key in ("upload_id", "file_path", "path", "excel_path")
                        ],
                    }
                },
            },
        },
    ]
    schemas[("employee", "execute")] = employee
    return schemas
