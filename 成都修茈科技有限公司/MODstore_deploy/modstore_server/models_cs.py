from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column

from modstore_server.db.db_base import Base, get_session_factory


class CustomerServiceSession(Base):
    """独立 AI 客服会话，不与工作台本地对话混用。"""

    __tablename__ = "customer_service_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    channel = Column(String(32), default="web", index=True)
    status = Column(String(24), default="open", index=True)
    title = Column(String(256), default="")
    intent = Column(String(64), default="", index=True)
    context_json = Column(Text, default="{}")
    last_message = Column(Text, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class CustomerServiceTicket(Base):
    """客服工单：承载业务对象、状态机、自动化决策和审计关联。"""

    __tablename__ = "customer_service_tickets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(
        Integer, ForeignKey("customer_service_sessions.id"), nullable=False, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # 建单时固化身份，不能在管理统计时再按当前账号角色猜测。
    submitter_type = Column(String(16), default="unknown", nullable=False, index=True)
    ticket_no = Column(String(64), unique=True, nullable=False, index=True)
    title = Column(String(256), default="")
    intent = Column(String(64), default="", index=True)
    subject_type = Column(String(64), default="", index=True)
    subject_id = Column(String(128), default="", index=True)
    status = Column(String(24), default="open", index=True)
    priority = Column(String(16), default="normal", index=True)
    evidence_json = Column(Text, default="{}")
    summary = Column(Text, default="")
    decision_status = Column(String(24), default="pending", index=True)
    automation_level = Column(String(24), default="auto", index=True)
    assigned_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    expected_completion_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    closed_at = Column(DateTime, nullable=True)
    # 同一状态的并发写入也要失败一次，不能只靠 status 做比较后互相覆盖。
    lock_version = Column(Integer, nullable=False, default=0, server_default="0")


@event.listens_for(CustomerServiceTicket, "before_insert")
def _snapshot_ticket_submitter_type(_mapper, connection, target) -> None:
    """在所有建单入口统一固化提交人身份。"""
    if str(target.submitter_type or "").strip():
        return
    from modstore_server.db.identity import User

    is_admin = connection.execute(
        select(User.is_admin).where(User.id == target.user_id)
    ).scalar_one_or_none()
    target.submitter_type = (
        "admin" if is_admin is True else "customer" if is_admin is False else "unknown"
    )


class CustomerServiceMessage(Base):
    __tablename__ = "customer_service_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(
        Integer, ForeignKey("customer_service_sessions.id"), nullable=False, index=True
    )
    ticket_id = Column(
        Integer, ForeignKey("customer_service_tickets.id"), nullable=True, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String(32), nullable=False, index=True)
    content = Column(Text, default="")
    payload_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)


class CustomerServiceStandard(Base):
    """可配置审核标准，用于自动审批、拒绝或升级处理。"""

    __tablename__ = "customer_service_standards"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), nullable=False, index=True)
    scenario = Column(String(64), default="general", index=True)
    description = Column(Text, default="")
    rules_json = Column(Text, default="{}")
    action_policy_json = Column(Text, default="{}")
    auto_enabled = Column(Boolean, default=True, index=True)
    risk_level = Column(String(16), default="low", index=True)
    priority = Column(Integer, default=100, index=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class CustomerServiceDecision(Base):
    __tablename__ = "customer_service_decisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(
        Integer, ForeignKey("customer_service_tickets.id"), nullable=False, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    standard_id = Column(
        Integer, ForeignKey("customer_service_standards.id"), nullable=True, index=True
    )
    intent = Column(String(64), default="", index=True)
    decision = Column(String(32), default="needs_more_info", index=True)
    risk_level = Column(String(16), default="low", index=True)
    confidence = Column(Float, default=0.0)
    rationale = Column(Text, default="")
    extracted_json = Column(Text, default="{}")
    criteria_json = Column(Text, default="[]")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)


class CustomerServiceAction(Base):
    __tablename__ = "customer_service_actions"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_customer_service_action_idempotency"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(
        Integer, ForeignKey("customer_service_tickets.id"), nullable=False, index=True
    )
    decision_id = Column(
        Integer, ForeignKey("customer_service_decisions.id"), nullable=True, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    action_type = Column(String(64), nullable=False, index=True)
    target_type = Column(String(64), default="", index=True)
    target_id = Column(String(128), default="", index=True)
    status = Column(String(24), default="pending", index=True)
    lock_version = Column(Integer, nullable=False, default=0, server_default="0")
    request_json = Column(Text, default="{}")
    result_json = Column(Text, default="{}")
    error = Column(Text, default="")
    idempotency_key = Column(String(128), nullable=False, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class CustomerServiceIntegration(Base):
    __tablename__ = "customer_service_integrations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), nullable=False, index=True)
    integration_type = Column(String(32), default="openapi", index=True)
    connector_id = Column(Integer, ForeignKey("openapi_connectors.id"), nullable=True, index=True)
    workflow_id = Column(Integer, ForeignKey("workflows.id"), nullable=True, index=True)
    scenario = Column(String(64), default="general", index=True)
    config_json = Column(Text, default="{}")
    enabled = Column(Boolean, default=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class CustomerServiceAuditLog(Base):
    __tablename__ = "customer_service_audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(
        Integer, ForeignKey("customer_service_tickets.id"), nullable=True, index=True
    )
    session_id = Column(
        Integer, ForeignKey("customer_service_sessions.id"), nullable=True, index=True
    )
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    actor_type = Column(String(32), default="system", index=True)
    event_type = Column(String(64), nullable=False, index=True)
    detail_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), index=True)


class XiaoCDeliveryFollowup(Base):
    __tablename__ = "xiaoc_delivery_followups"
    __table_args__ = (Index("ix_xiaoc_delivery_followups_due", "following", "next_check_at"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    ticket_id: Mapped[int] = mapped_column(
        ForeignKey("customer_service_tickets.id"), primary_key=True
    )
    following: Mapped[bool] = mapped_column(default=True)
    last_observed: Mapped[str] = mapped_column(String(64), default="")
    next_check_at: Mapped[datetime]
    version: Mapped[int] = mapped_column(default=0)


DEFAULT_CUSTOMER_SERVICE_STANDARDS = (
    {
        "name": "订单退款自动处理",
        "scenario": "refund",
        "description": "识别订单退款诉求，低风险且证据完整时自动创建退款工单。",
        "rules_json": '{"required_fields":["order_no","reason"],"max_auto_amount":100,"deny_if":["order_not_paid","duplicate_refund"]}',
        "action_policy_json": '{"auto_actions":["refund.apply"],"high_risk_actions":["refund.approve"],"requires_audit_log":true}',
        "risk_level": "medium",
        "priority": 10,
    },
    {
        "name": "商品投诉与合规审核",
        "scenario": "catalog_complaint",
        "description": "处理抄袭、侵权、授权争议、无法下载等市场商品问题。",
        "rules_json": '{"required_fields":["catalog_id","complaint_type","reason"],"evidence_recommended":true}',
        "action_policy_json": '{"auto_actions":["catalog.complaint.create"],"high_risk_actions":["catalog.compliance.update"],"requires_audit_log":true}',
        "risk_level": "medium",
        "priority": 20,
    },
    {
        "name": "上架合规审核",
        "scenario": "catalog_review",
        "description": "根据素材来源、授权范围、IP 风险与收费策略进行上架合规判断。",
        "rules_json": '{"required_fields":["catalog_id"],"reject_if":["paid_without_commercial_license","high_ip_risk_paid"]}',
        "action_policy_json": '{"auto_actions":["catalog.compliance.review"],"requires_audit_log":true}',
        "risk_level": "high",
        "priority": 30,
    },
    {
        "name": "账号权益与使用咨询",
        "scenario": "account_support",
        "description": "回答账号、会员、下载、额度和权益问题，必要时生成客服工单。",
        "rules_json": '{"required_fields":[],"knowledge_first":true}',
        "action_policy_json": '{"auto_actions":["ticket.note"],"requires_audit_log":true}',
        "risk_level": "low",
        "priority": 40,
    },
)


def init_default_customer_service_standards() -> None:
    """初始化 AI 客服默认审核标准，管理员可在后台继续调整。"""

    defaults = DEFAULT_CUSTOMER_SERVICE_STANDARDS
    sf = get_session_factory()
    with sf() as session:
        for row in defaults:
            exists = (
                session.query(CustomerServiceStandard)
                .filter(CustomerServiceStandard.scenario == row["scenario"])
                .first()
            )
            if exists:
                exists.name = row["name"]
                exists.description = row["description"]
                exists.rules_json = row["rules_json"]
                exists.action_policy_json = row["action_policy_json"]
                exists.risk_level = row["risk_level"]
                exists.priority = row["priority"]
                exists.auto_enabled = True
                continue
            session.add(CustomerServiceStandard(**row))
        session.commit()
