"""MobileReadModels: explicit collaborators for one mobile capability."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from typing import Any

from app.application.mobile_extensions.protocols import (
    DatabaseCall,
)


@dataclass(frozen=True)
class MobileReadModelsPorts:
    database: DatabaseCall


class MobileReadModels:
    def __init__(self, ports: MobileReadModelsPorts) -> None:
        self.ports = ports

        def _ai_conversation_changes(user: object, limit: int = 100) -> list[dict[str, Any]]:
            """查询当前用户最近的 AI 对话消息，供移动端增量同步。"""
            uid = int(getattr(user, "id", 0) or 0)
            if uid <= 0:
                return []
            from app.db.models.ai import AIConversation, AIConversationSession
            from app.domain.conversation.message_visibility import public_messages
            from app.domain.conversation.storage_scope import storage_scope

            with ports.database() as db:
                rows = (
                    db.query(AIConversation, AIConversationSession.public_session_id)
                    .join(
                        AIConversationSession,
                        AIConversation.session_id == AIConversationSession.session_id,
                    )
                    .filter(
                        # The session owns the transcript; legacy message owner
                        # fields cannot grant or revoke access to that session.
                        storage_scope(db, uid).matches(),
                        AIConversationSession.deleted_at.is_(None),
                        public_messages(db),
                    )
                    .order_by(AIConversation.id.desc())
                    .limit(limit)
                    .all()
                )
                return [
                    {
                        "id": r.id,
                        "session_id": public_id,
                        "role": r.role,
                        "content": r.content,
                        "intent": r.intent or "",
                        "created_at": r.created_at.isoformat() if r.created_at else "",
                    }
                    for r, public_id in reversed(rows)
                ]

        self._ai_conversation_changes = _ai_conversation_changes

    @staticmethod
    def worklist_scope(user: object, permission: str | None = None) -> tuple[int, int] | None:
        from app.application.auth_app_service import get_auth_app_service
        from app.db.models.user import User
        from app.db.session import get_host_db

        tenant = getattr(user, "tenant_id", None)
        uid = getattr(user, "id", None)
        if type(tenant) is not int or tenant <= 0 or type(uid) is not int or uid <= 0:
            return None
        with get_host_db() as host:
            actor = host.get(User, uid)
            if actor is None or not actor.is_active or actor.tenant_id != tenant:
                return None
            if permission and not get_auth_app_service().has_permission(actor, permission):
                return None
        return uid, tenant

    def approval_rows(
        self, scope: tuple[int, int], status: str | None = None
    ) -> Generator[dict[str, Any], None, None]:
        from sqlalchemy import or_
        from sqlalchemy.orm import joinedload

        from app.application.approval_workspace.access import (
            can_review_workflow,
            is_workflow_request,
            node_has_reviewer,
        )
        from app.application.approval_workspace.repository import general_approval_scope
        from app.db.models.approval import ApprovalRequest, ApprovalStatus
        from app.infrastructure.tenant_scope import owned_tenant_scope

        uid, tenant = scope
        with owned_tenant_scope(tenant), self.ports.database() as db:
            active_statuses = (ApprovalStatus.PENDING.value, ApprovalStatus.IN_PROGRESS.value)
            query = (
                db.query(ApprovalRequest)
                .options(joinedload(ApprovalRequest.current_node))
                .filter(
                    ApprovalRequest.tenant_id == tenant,
                    general_approval_scope(ApprovalRequest),
                    or_(
                        ApprovalRequest.applicant_id == uid,
                        ApprovalRequest.status.in_(active_statuses),
                    ),
                )
            )
            if status:
                query = query.filter(ApprovalRequest.status == status)
            query = query.order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
            for row in query.yield_per(100):
                active = row.status in active_statuses
                if row.applicant_id == uid or (
                    active
                    and (
                        node_has_reviewer(row.current_node, uid)
                        or (
                            row.current_node is None
                            and is_workflow_request(row)
                            and can_review_workflow(db, row, uid)
                        )
                    )
                ):
                    yield {
                        "id": row.id,
                        "title": row.title,
                        "status": row.status,
                        "request_no": row.request_no,
                        "applicant_id": row.applicant_id,
                    }

    def approval_page(
        self, scope: tuple[int, int], status: str | None, offset: int, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        from app.application.approval_workspace.access import FINAL_STATUSES

        if status not in FINAL_STATUSES:
            items = []
            total = 0
            with closing(self.approval_rows(scope, status)) as rows:
                for row in rows:
                    if offset <= total < offset + limit:
                        items.append(row)
                    total += 1
            return items, total

        from sqlalchemy import func, true

        from app.application.approval_workspace.repository import general_approval_scope
        from app.db.models.approval import ApprovalRequest
        from app.infrastructure.tenant_scope import owned_tenant_scope

        uid, tenant = scope
        with owned_tenant_scope(tenant), self.ports.database() as db:
            # A terminal request is visible only to its applicant. Keep count and
            # page in one SQL statement, including when the page is empty.
            query = db.query(ApprovalRequest).filter(
                ApprovalRequest.tenant_id == tenant,
                general_approval_scope(ApprovalRequest),
                ApprovalRequest.applicant_id == uid,
                ApprovalRequest.status == status,
            )
            count = query.with_entities(func.count(ApprovalRequest.id).label("total")).subquery()
            page = (
                query.with_entities(
                    ApprovalRequest.id,
                    ApprovalRequest.title,
                    ApprovalRequest.status,
                    ApprovalRequest.request_no,
                    ApprovalRequest.applicant_id,
                    ApprovalRequest.created_at,
                )
                .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
                .offset(min(offset, 2**63 - 1))
                .limit(limit)
                .subquery()
            )
            rows = (
                db.query(count.c.total, page)
                .select_from(count)
                .outerjoin(page, true())
                .order_by(page.c.created_at.desc(), page.c.id.desc())
                .all()
            )
            return [
                {
                    "id": row.id,
                    "title": row.title,
                    "status": row.status,
                    "request_no": row.request_no,
                    "applicant_id": row.applicant_id,
                }
                for row in rows
                if row.id is not None
            ], rows[0].total

    def _approval_items(self, user: object, limit: int = 100) -> list[dict[str, Any]]:
        scope = self.worklist_scope(user)
        if scope is None:
            return []
        with closing(self.approval_rows(scope)) as rows:
            return [
                {k: v for k, v in row.items() if k != "applicant_id"} for row in islice(rows, limit)
            ]

    def shipment_page(
        self, tenant: int, offset: int, limit: int, *, count_total: bool = True
    ) -> tuple[list[dict[str, Any]], int]:
        from app.db.models.shipment import ShipmentRecord
        from app.infrastructure.tenant_scope import owned_tenant_scope

        with owned_tenant_scope(tenant), self.ports.database() as db:
            query = db.query(ShipmentRecord).filter(ShipmentRecord.tenant_id == tenant)
            total = query.count() if count_total else 0
            rows = (
                query.order_by(ShipmentRecord.id.desc())
                .offset(min(offset, 2**63 - 1))
                .limit(limit)
                .all()
            )
            return [
                {
                    "id": row.id,
                    "order_number": getattr(row, "order_number", None)
                    or getattr(row, "shipment_no", None),
                    "status": row.status,
                }
                for row in rows
            ], total

    def _shipment_items(self, user: object, limit: int = 100) -> list[dict[str, Any]]:
        scope = self.worklist_scope(user, "shipment.view")
        if scope is None:
            return []
        items, _ = self.shipment_page(scope[1], 0, limit, count_total=False)
        return items
