from __future__ import annotations

from datetime import datetime
from typing import Optional, TypedDict

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Table
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.db_base import Base
from app.utils.time import utc_now_naive

# License ceiling for account_tier=personal, including pre-existing enterprise roles.
PERSONAL_PLAN_PERMISSIONS = ("memory_v2.write",)

role_permissions = Table(
    "role_permissions",
    Base.metadata,
    Column("role_id", Integer, ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
    Column(
        "permission_id", Integer, ForeignKey("permissions.id", ondelete="CASCADE"), primary_key=True
    ),
)


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String, default="")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=utc_now_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, default=utc_now_naive, onupdate=utc_now_naive
    )

    permissions: Mapped[list[Permission]] = relationship(
        "Permission", secondary=role_permissions, back_populates="roles", lazy="joined"
    )


class Permission(Base):
    __tablename__ = "permissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    code: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String, default="")
    module: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=utc_now_naive)

    roles: Mapped[list[Role]] = relationship(
        "Role", secondary=role_permissions, back_populates="permissions", lazy="joined"
    )


class _PermissionSeed(TypedDict):
    name: str
    code: str
    module: str


class _RoleSeed(TypedDict):
    name: str
    description: str
    permissions: list[str]


MES_PERMISSIONS = {
    "mes.view": "查看生产工单及物料需求",
    "mes.create_order": "创建生产工单",
    "mes.confirm_order": "下达生产工单",
    "mes.consume": "生产领料过账",
    "mes.finish": "生产完工入库",
    "mes.report": "登记生产工序报工",
}

OFFICE_DOCUMENT_PERMISSIONS = (
    ("tool.generate_office_document.execute", "生成办公文档"),
    ("tool.excel_import.office_stage", "暂存 Excel 导入数据"),
    ("tool.excel_import.import_records", "导入 Excel 业务记录"),
    ("tool.excel_toolkit.view", "读取 Excel 单元格内容"),
    ("tool.excel_toolkit.structure", "读取 Excel 表结构"),
    ("tool.excel_toolkit.merged", "读取 Excel 合并单元格"),
    ("tool.excel_toolkit.styles", "读取 Excel 样式"),
    ("tool.excel_analyzer.analyze", "分析 Excel 表格"),
    ("tool.ocr.analyze", "OCR 图像文字分析"),
    ("tool.ocr.extract", "OCR 字段提取"),
    ("tool.ocr.recognize", "OCR 文字识别"),
    ("tool.ocr.recognize_and_extract", "OCR 识别并提取"),
    ("tool.template_extract.extract", "提取模板字段"),
    ("tool.template_extract.view", "查看模板提取结构"),
)
_OFFICE_DOCUMENT_CODES = [code for code, _ in OFFICE_DOCUMENT_PERMISSIONS]


DEFAULT_PERMISSIONS: list[_PermissionSeed] = [
    {"name": "查看供应链补货计划", "code": "scm.plan.view", "module": "scm"},
    {"name": "查看采购订单", "code": "tool.purchase.query_orders", "module": "purchase"},
    {"name": "创建采购订单", "code": "tool.purchase.create_order", "module": "purchase"},
    *[{"name": name, "code": code, "module": "mes"} for code, name in MES_PERMISSIONS.items()],
    {"name": "退款本人所属订单", "code": "model_payment.refund", "module": "payment"},
    {"name": "查看项目工作台", "code": "project.view", "module": "project"},
    {"name": "更新项目与验收记录", "code": "project.edit", "module": "project"},
    {"name": "查看客户", "code": "customer.view", "module": "customer"},
    {"name": "编辑客户", "code": "customer.edit", "module": "customer"},
    {"name": "查看质量检验", "code": "qms.view", "module": "qms"},
    {"name": "办理质量检验与整改", "code": "qms.edit", "module": "qms"},
    {"name": "查看产品", "code": "product.view", "module": "product"},
    {"name": "编辑产品", "code": "product.edit", "module": "product"},
    {"name": "查看出货单", "code": "shipment.view", "module": "shipment"},
    {"name": "创建出货单", "code": "shipment.create", "module": "shipment"},
    {"name": "编辑出货单", "code": "shipment.edit", "module": "shipment"},
    {"name": "审批出货单", "code": "shipment.approve", "module": "shipment"},
    {"name": "标签打印", "code": "print.label", "module": "print"},
    {"name": "查看物料", "code": "material.view", "module": "material"},
    {"name": "编辑物料", "code": "material.edit", "module": "material"},
    {"name": "管理用户", "code": "admin.manage_users", "module": "admin"},
    {"name": "管理本企业角色", "code": "tenant.manage_roles", "module": "tenant"},
    {"name": "管理本人记忆", "code": "memory_v2.write", "module": "memory"},
    {"name": "查询销售订单", "code": "tool.sales.query", "module": "sales"},
    {"name": "导出报表", "code": "tool.reports.export", "module": "reports"},
    {"name": "查询销售汇总", "code": "tool.reports.sales_summary", "module": "reports"},
    {"name": "查看员工", "code": "employee.list", "module": "employee"},
    {"name": "执行员工任务", "code": "employee.execute", "module": "employee"},
    {"name": "读取表格", "code": "tool.excel_analysis.read", "module": "reports"},
    {"name": "导出 Excel 表格", "code": "tool.excel_analysis.export", "module": "reports"},
    {"name": "系统配置", "code": "admin.system_config", "module": "admin"},
    {"name": "查看企业知识", "code": "dataset.read", "module": "knowledge"},
    {"name": "管理企业知识", "code": "dataset.write", "module": "knowledge"},
    {"name": "跨租户管理知识", "code": "dataset.admin", "module": "knowledge"},
    {"name": "查看数据对接", "code": "elt.read", "module": "elt"},
    {"name": "管理 ELT 模板", "code": "elt.template.manage", "module": "elt"},
    {"name": "执行 ELT", "code": "elt.execute", "module": "elt"},
    {"name": "撤销 ELT", "code": "elt.rollback", "module": "elt"},
    {"name": "管理 ELT 目标", "code": "elt.target.manage", "module": "elt"},
    {"name": "审批 AI 工作流", "code": "approval.workflow", "module": "approval"},
    {"name": "创建销售订单", "code": "tool.sales.create_order", "module": "sales"},
    {"name": "销售出库", "code": "tool.inventory.stock_out", "module": "inventory"},
    {"name": "确认库存盘点", "code": "tool.inventory.inventory_count", "module": "inventory"},
    {"name": "查询库存流水", "code": "tool.inventory.query_transactions", "module": "inventory"},
    {"name": "登记财务流水", "code": "tool.finance.create_transaction", "module": "finance"},
    {"name": "查看财务流水", "code": "tool.finance.ledger_query", "module": "finance"},
    *[
        {"name": name, "code": code, "module": "office"}
        for code, name in OFFICE_DOCUMENT_PERMISSIONS
    ],
]

DEFAULT_ROLES: list[_RoleSeed] = [
    {
        "name": "user",
        "description": "普通业务用户（默认角色，含基础业务与 ELT 操作）",
        "permissions": [
            "customer.view",
            "customer.edit",
            "product.view",
            "product.edit",
            "shipment.view",
            "shipment.create",
            "shipment.edit",
            "material.view",
            "material.edit",
            "print.label",
            "memory_v2.write",
            "tool.sales.query",
            "tool.reports.export",
            "tool.reports.sales_summary",
            "employee.list",
            "employee.execute",
            "tool.excel_analysis.read",
            "dataset.read",
            "dataset.write",
            "elt.read",
            "elt.template.manage",
            "elt.execute",
            "approval.workflow",
            "tool.sales.create_order",
            "tool.inventory.stock_out",
            "tool.inventory.query_transactions",
            "tool.finance.create_transaction",
            "tool.excel_analysis.export",
            *_OFFICE_DOCUMENT_CODES,
        ],
    },
    {
        "name": "viewer",
        "description": "只读用户",
        "permissions": [
            "customer.view",
            "product.view",
            "shipment.view",
            "material.view",
            "dataset.read",
            "elt.read",
        ],
    },
    {
        "name": "operator",
        "description": "操作员",
        "permissions": [
            "customer.view",
            "customer.edit",
            "product.view",
            "product.edit",
            "shipment.view",
            "shipment.create",
            "shipment.edit",
            "material.view",
            "material.edit",
            "print.label",
            "memory_v2.write",
            "tool.sales.query",
            "tool.reports.export",
            "tool.reports.sales_summary",
            "employee.list",
            "employee.execute",
            "tool.excel_analysis.read",
            "dataset.read",
            "dataset.write",
            "elt.read",
            "elt.template.manage",
            "elt.execute",
            "approval.workflow",
            "tool.sales.create_order",
            "tool.inventory.stock_out",
            "tool.inventory.query_transactions",
            "tool.finance.create_transaction",
            *_OFFICE_DOCUMENT_CODES,
        ],
    },
    {
        "name": "admin",
        "description": "管理员",
        "permissions": [
            "scm.plan.view",
            "customer.view",
            "customer.edit",
            "product.view",
            "product.edit",
            "qms.view",
            "qms.edit",
            "shipment.view",
            "shipment.create",
            "shipment.edit",
            "shipment.approve",
            "material.view",
            "material.edit",
            "print.label",
            "memory_v2.write",
            "tool.sales.query",
            "tool.reports.export",
            "tool.reports.sales_summary",
            "employee.list",
            "employee.execute",
            "tool.excel_analysis.read",
            "admin.manage_users",
            "admin.system_config",
            "dataset.read",
            "dataset.write",
            "dataset.admin",
            "elt.read",
            "elt.template.manage",
            "elt.execute",
            "elt.rollback",
            "elt.target.manage",
            "approval.workflow",
            "tool.sales.create_order",
            "tool.inventory.stock_out",
            "tool.inventory.query_transactions",
            "tool.finance.create_transaction",
            *_OFFICE_DOCUMENT_CODES,
        ],
    },
]
