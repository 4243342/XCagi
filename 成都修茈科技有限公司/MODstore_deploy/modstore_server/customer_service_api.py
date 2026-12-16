# mypy: disable-error-code="arg-type, assignment"
# isort: skip_file
# ruff: noqa: E402
"""独立 AI 客服平台 API。"""

from __future__ import annotations

from modstore_server.operational_errors import RECOVERABLE_ERRORS

import logging
from datetime import datetime
from typing import Annotated, Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from modstore_server.api.deps import get_current_user, get_db, require_admin
from modstore_server.customer_service_orchestrator import (
    action_payload,
    decision_payload,
    handle_customer_message,
    session_payload,
    ticket_payload,
)
from modstore_server.customer_service_api_helpers import (
    _publish_customer_ticket_incident as _publish_customer_ticket_incident,
    _schedule_customer_ticket_incident,
    IntegrationBody,
    TicketTitleBody,
    TicketReplyBody,
    reply_to_ticket,
    correct_ticket_metadata,
    StandardBody,
    close_ticket_with_evidence,
    audit_payload as _audit_payload,
    integration_payload as _integration_payload,
    own_session_or_404 as _own_session_or_404,
    standard_payload as _standard_payload,
    update_expected_completion as _update_expected_completion,
    visible_ticket_or_404 as _visible_ticket_or_404,
)
from modstore_server import customer_service_customer_view as customer_view
from modstore_server.customer_service_transcript import (
    MAX_MESSAGE_METADATA_LENGTH,
    conversation_messages,
    read_message_page,
    read_message_screenshot,
)
from modstore_server.customer_service_tools import json_dumps
from modstore_server.customer_service_orchestrator_merged import (
    InactiveTicketConversation,
    intake_report_for_message,
)
from modstore_server.customer_ticket_intake_review import (
    NegativeIntakeConfirmation,
    intake_dispatch_block_reason,
    review_report_async,
)
from modstore_server.customer_service_triage import (
    TICKET_DOMAINS,
    TICKET_SOURCES,
    TICKET_TYPE_INTENTS,
)
from modstore_server.models import User
from modstore_server.customer_ticket_reader import (
    TicketReader,
    reader_ticket,
    reader_detail,
)
from modstore_server.models_cs import (
    CustomerServiceAction,
    CustomerServiceAuditLog,
    CustomerServiceDecision,
    CustomerServiceIntegration,
    CustomerServiceMessage,
    CustomerServiceSession,
    CustomerServiceStandard,
    CustomerServiceTicket,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/customer-service", tags=["customer-service"])

_get_current_user = get_current_user
_require_admin = require_admin


def _evidence_markers(key: str, value: str) -> list:
    """evidence_json 是文本列；按序列化常见写法匹配，供管理端派生分类筛选。"""
    return [
        func.coalesce(CustomerServiceTicket.evidence_json, "{}").like(f'%"{key}": "{value}"%'),
        func.coalesce(CustomerServiceTicket.evidence_json, "{}").like(f'%"{key}":"{value}"%'),
    ]


def _github_self_heal_condition():
    return or_(*_evidence_markers("source", "github_self_heal"))


class CustomerServiceChatBody(BaseModel):
    message: str = Field(default="", max_length=8000)
    session_id: Optional[int] = None
    context: Dict[str, Any] = Field(default_factory=dict)
    intake_confirmation: NegativeIntakeConfirmation | None = None
    # data:image/...;base64,... 压缩后截图，用于补充材料
    image_data_url: Optional[str] = Field(
        default=None, max_length=customer_view.MAX_SCREENSHOT_DATA_LENGTH
    )


class CustomerTicketEtaBody(BaseModel):
    expected_completion_at: Optional[datetime]


class AdminTicketCloseBody(BaseModel, extra="forbid"):
    disposition: Literal["resolved", "expired"] = "resolved"
    request_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    note: str = Field(min_length=8, max_length=2000)
    verification: str = Field(min_length=20, max_length=4000)


def _configuration_values(body: BaseModel) -> Dict[str, Any]:
    values = body.model_dump()
    for name, value in tuple(values.items()):
        if isinstance(value, str):
            values[name] = value.strip()
        elif name in {"rules", "action_policy", "config"}:
            values[name + "_json"] = json_dumps(values.pop(name))
    for name, default in (
        ("scenario", "general"),
        ("risk_level", "low"),
        ("integration_type", "openapi"),
    ):
        if name in values:
            values[name] = values[name] or default
    return values


@router.post("/chat")
async def customer_service_chat(
    body: CustomerServiceChatBody,
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    message = str(body.message or "").strip()
    image = str(body.image_data_url or "").strip()
    if not image:
        image = str((body.context or {}).get("image_data_url") or "").strip()
    if not message and not image:
        raise HTTPException(status_code=400, detail="请输入文字或上传图片")
    if len(image) > customer_view.MAX_SCREENSHOT_DATA_LENGTH:
        raise HTTPException(status_code=400, detail="图片过大，请压缩后再传")
    if image and customer_view.decode_screenshot(image) is None:
        raise HTTPException(status_code=400, detail="图片格式无效，请上传 png/jpg/webp 等")
    ctx = dict(body.context or {})
    ctx.pop("image_data_url", None)
    if len(json_dumps(ctx)) > MAX_MESSAGE_METADATA_LENGTH // 2:
        raise HTTPException(413, "会话附加信息过大，请减少附加信息")
    if image:
        ctx["image_data_url"] = image
        ctx["has_image"] = True
    target_ticket_id = ctx.pop("ticket_id", None)
    if target_ticket_id is not None and (
        type(target_ticket_id) is not int or target_ticket_id <= 0 or not body.session_id
    ):
        raise HTTPException(status_code=422, detail="原工单和会话编号无效")
    report = review = None
    if body.intake_confirmation is None:
        report, review = intake_report_for_message(
            db,
            user=user,
            message=message,
            session_id=body.session_id,
            target_ticket_id=target_ticket_id,
        )
        if review is None and report is not None:
            review = await review_report_async(report)
    try:
        result = handle_customer_message(
            db,
            user=user,
            message=message or "[用户补充了图片资料]",
            session_id=body.session_id,
            context=ctx,
            reviewed_report=report,
            intake_review=review,
            target_ticket_id=target_ticket_id,
            intake_confirmation=body.intake_confirmation,
        )
    except InactiveTicketConversation as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    t = result.get("ticket") if isinstance(result.get("ticket"), dict) else {}
    skip_dispatch = result.pop("_skip_issue_dispatch", False)
    dispatch_event = ""
    if t and not skip_dispatch:
        from modstore_server.customer_corp_download_case import bind_submitted_corp_download_report
        from modstore_server.customer_issue_intake import enqueue_issue

        ticket = db.get(CustomerServiceTicket, int(t.get("id") or 0))
        if ticket is not None and not intake_dispatch_block_reason(ticket):
            bind_submitted_corp_download_report(
                db, ticket, owner_id=int(user.id), submitted_text=message, reviewed_report=report
            )
            import hashlib

            revision = hashlib.sha256(
                json_dumps({"message": message, "evidence": t.get("evidence")}).encode()
            ).hexdigest()[:24]
            dispatch_event = enqueue_issue(db, ticket, revision=revision)
            result["ticket"] = ticket_payload(ticket)
    db.commit()
    if dispatch_event:
        _schedule_customer_ticket_incident({"ticket_id": int(t.get("id") or 0)})
    return result if user.is_admin else customer_view.customer_chat_result(result)


@router.get("/sessions")
async def list_sessions(
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    rows = (
        db.query(
            CustomerServiceSession.id,
            CustomerServiceSession.user_id,
            CustomerServiceSession.channel,
            CustomerServiceSession.status,
            CustomerServiceSession.title,
            CustomerServiceSession.intent,
            case(
                (
                    func.length(CustomerServiceSession.context_json) <= MAX_MESSAGE_METADATA_LENGTH,
                    CustomerServiceSession.context_json,
                )
            ).label("context_json"),
            CustomerServiceSession.last_message,
            CustomerServiceSession.created_at,
            CustomerServiceSession.updated_at,
        )
        .filter(CustomerServiceSession.user_id == user.id)
        .order_by(CustomerServiceSession.updated_at.desc(), CustomerServiceSession.id.desc())
        .limit(limit)
        .all()
    )
    return {"items": [session_payload(r) for r in rows]}


@router.get("/sessions/{session_id}")
async def session_detail(
    session_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
    transcript_before_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
    transcript_image_message_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
):
    if isinstance(user, TicketReader):
        raise HTTPException(403, "工单读取授权不包含会话内容")
    session = _own_session_or_404(db, user, session_id)
    messages = conversation_messages(db, session.id, session.user_id)
    if transcript_image_message_id is not None:
        return read_message_screenshot(messages, transcript_image_message_id)
    return {
        "session": session_payload(session),
        **read_message_page(
            messages,
            transcript_before_id,
            customer_visible=not user.is_admin,
            inline_small_images=True,
        ),
    }


@router.get("/tickets")
async def list_tickets(
    status: str = "",
    intent: str = Query("", max_length=64),
    submitter_type: str = Query("", max_length=16),
    ticket_type: str = Query("", max_length=24),
    ticket_domain: str = Query("", max_length=24),
    ticket_source: str = Query("", max_length=24),
    account_id: int = Query(0, ge=0),
    search: str = Query("", max_length=200),
    source_ref: str = Query("", max_length=128),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    q = db.query(CustomerServiceTicket)
    if isinstance(user, TicketReader):
        q = q.filter(CustomerServiceTicket.user_id.in_(user.owner_ids))
    elif not user.is_admin:
        q = q.filter(CustomerServiceTicket.user_id == user.id)
    if source_ref:
        from modstore_server.customer_issue_intake import request_identity

        if isinstance(user, TicketReader):
            raise HTTPException(403, "工单受理回查需要提交账号身份")
        q = q.filter(
            CustomerServiceTicket.user_id == user.id,
            CustomerServiceTicket.ticket_no
            == request_identity(user.id, "customer_feedback", source_ref),
        )
    if user.is_admin and account_id:
        q = q.filter(CustomerServiceTicket.user_id == account_id)
    if status:
        q = q.filter(CustomerServiceTicket.status == status)
    # 分类筛选只对管理端启用；客户仍只能读取自己的工单。
    if user.is_admin and intent.strip():
        q = q.filter(CustomerServiceTicket.intent == intent.strip().lower())
    # 客户侧仍只按本人 user_id 查询；身份筛选只开放给管理端，不能扩大客户可见范围。
    if user.is_admin and submitter_type.strip():
        kind = submitter_type.strip().lower()
        if kind not in {"admin", "customer", "unknown"}:
            raise HTTPException(status_code=422, detail="提交人身份筛选条件无效")
        q = q.filter(CustomerServiceTicket.submitter_type == kind)
    if user.is_admin and ticket_type.strip():
        kind = ticket_type.strip().lower()
        if kind == "incident":
            q = q.filter(_github_self_heal_condition())
        elif kind in TICKET_TYPE_INTENTS:
            q = q.filter(
                ~_github_self_heal_condition(),
                CustomerServiceTicket.intent.in_(TICKET_TYPE_INTENTS[kind]),
            )
        else:
            raise HTTPException(status_code=422, detail="工单类型筛选条件无效")
    if user.is_admin and ticket_domain.strip():
        kind = ticket_domain.strip().lower()
        if kind not in TICKET_DOMAINS:
            raise HTTPException(status_code=422, detail="业务域筛选条件无效")
        domain_filter = or_(*_evidence_markers("issue_domain", kind))
        q = q.filter(
            or_(domain_filter, CustomerServiceTicket.intent == "custom_delivery")
            if kind == "custom"
            else domain_filter
        )
    if user.is_admin and ticket_source.strip():
        kind = ticket_source.strip().lower()
        if kind not in TICKET_SOURCES:
            raise HTTPException(status_code=422, detail="来源筛选条件无效")
        if kind == "github_self_heal":
            q = q.filter(_github_self_heal_condition())
        else:
            q = q.filter(
                ~_github_self_heal_condition(),
                CustomerServiceTicket.submitter_type
                == {
                    "admin_created": "admin",
                    "customer_chat": "customer",
                }[kind],
            )
    term = search.strip()
    if term:
        matches = [
            column.contains(term, autoescape=True)
            for column in (
                CustomerServiceTicket.ticket_no,
                CustomerServiceTicket.title,
                CustomerServiceTicket.summary,
            )
        ]
        if term.isascii() and term.isdigit() and len(term) <= 18:
            matches.append(CustomerServiceTicket.id == int(term))
        q = q.filter(or_(*matches))
    total = q.count()
    rows = (
        q.order_by(CustomerServiceTicket.updated_at.desc(), CustomerServiceTicket.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    view = ticket_payload if user.is_admin else customer_view.customer_ticket_row
    payload = {
        "items": [
            reader_ticket(db, r) if isinstance(user, TicketReader) else view(r) for r in rows
        ],
        "total": total,
        "offset": offset,
    }
    if isinstance(user, TicketReader):
        payload.update(scope=user.scope(), limit=limit, has_more=offset + len(rows) < total)
    return payload


@router.put("/tickets/{ticket_id}/title")
async def correct_ticket_title(
    ticket_id: int,
    body: TicketTitleBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    return correct_ticket_metadata(db, user, ticket_id, body)


@router.post("/tickets/{ticket_id}/reply")
async def reply_to_ticket_as_admin(
    ticket_id: int,
    body: TicketReplyBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    return reply_to_ticket(db, user, ticket_id, body)


class LoopApprovalBody(BaseModel):
    approval_id: str = Field(min_length=4, max_length=64)


class TicketSupplementBody(BaseModel):
    note: str = Field(min_length=4, max_length=2000)
    attachment_name: str = Field(default="", max_length=120)


@router.post("/tickets/{ticket_id}/loop/resume")
async def resume_ticket_assignment(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    from modstore_server.customer_ticket_loop import resume_ticket_loop

    ticket = _visible_ticket_or_404(db, user, ticket_id)
    result = resume_ticket_loop(db, ticket, user)
    if result.get("reason") == "still_offline":
        raise HTTPException(409, "负责员工仍不可用，未再次派单")
    if not result.get("ok"):
        raise HTTPException(409, "当前工单不在待派单")
    db.commit()
    return {"ticket": ticket_payload(ticket), **result}


@router.post("/tickets/{ticket_id}/loop/approve")
async def approve_ticket_change(
    ticket_id: int,
    body: LoopApprovalBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    from modstore_server.customer_ticket_loop import approve_ticket_loop

    ticket = _visible_ticket_or_404(db, user, ticket_id)
    result = approve_ticket_loop(db, ticket, user, body.approval_id)
    db.commit()
    return {"ticket": ticket_payload(ticket), **result}


@router.post("/tickets/{ticket_id}/supplement")
async def supplement_ticket(
    ticket_id: int,
    body: TicketSupplementBody,
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    from modstore_server.customer_ticket_loop import record_supplement

    ticket = _visible_ticket_or_404(db, user, ticket_id)
    if ticket.user_id != user.id:
        raise HTTPException(403, "只能补充自己的工单")
    result = record_supplement(db, ticket, user, body.note, body.attachment_name)
    if not result.get("ok"):
        raise HTTPException(422, "补充内容无效")
    db.commit()
    view = ticket_payload if user.is_admin else customer_view.customer_ticket_row
    return {"ticket": view(ticket), **result}


@router.get("/tickets/{ticket_id}/audit")
async def export_ticket_audit_log(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    from modstore_server.customer_ticket_loop import export_ticket_audit

    ticket = _visible_ticket_or_404(db, user, ticket_id)
    return export_ticket_audit(db, ticket)


@router.post("/tickets/{ticket_id}/close")
async def close_ticket_as_admin(
    ticket_id: int,
    body: AdminTicketCloseBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    return close_ticket_with_evidence(db, user, ticket_id, body.model_dump())


def _ticket_transcript(
    db: Session,
    user: User,
    ticket: CustomerServiceTicket,
    before_id: int | None,
    image_message_id: int | None,
):
    session_id = (
        db.query(CustomerServiceSession.id)
        .filter_by(id=ticket.session_id, user_id=ticket.user_id)
        .scalar()
    )
    if session_id is None:
        raise HTTPException(404, "原客服会话不存在")
    is_owner = user.id == ticket.user_id
    selected = CustomerServiceMessage.ticket_id == ticket.id
    # Only the session owner can see context that predates a ticket.
    if is_owner:
        selected = or_(selected, CustomerServiceMessage.ticket_id.is_(None))
    messages = conversation_messages(db, session_id, ticket.user_id).filter(selected)
    if image_message_id is not None:
        return read_message_screenshot(messages, image_message_id)
    return {
        "ticket": customer_view.customer_ticket_row(ticket, include_acceptance=is_owner),
        "session_id": session_id,
        "can_reply": is_owner,
        **read_message_page(messages, before_id, customer_visible=True),
    }


@router.get("/tickets/{ticket_id}")
async def ticket_detail(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
    include_transcript: bool = False,
    transcript_before_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
    transcript_image_message_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
):
    transcript_requested = include_transcript or transcript_image_message_id is not None
    if transcript_requested and isinstance(user, TicketReader):
        raise HTTPException(403, "工单读取授权不包含会话内容")
    ticket = _visible_ticket_or_404(db, user, ticket_id)
    if transcript_requested:
        return _ticket_transcript(
            db, user, ticket, transcript_before_id, transcript_image_message_id
        )
    if isinstance(user, TicketReader):
        return reader_detail(db, ticket, user)

    delivery: Dict[str, Any] = {}
    if user.is_admin and ticket.intent == "custom_delivery":
        from modstore_server.customer_service_delivery_api import _custom_delivery_payload

        from modstore_server.customer_delivery_failure import reconcile_runtime_failures
        from modstore_server.customer_service_delivery_payment_api import (
            reconcile_custom_delivery_payment,
        )

        changed = reconcile_runtime_failures(db, ticket)
        changed = await reconcile_custom_delivery_payment(db, ticket) or changed
        if changed:
            db.commit()
            db.refresh(ticket)
        payload = await _custom_delivery_payload(ticket)
        delivery["custom_delivery"] = payload.get("custom_delivery") or {}

    def related(model: Any, descending: bool = False) -> list[Any]:
        order = model.id.desc() if descending else model.id.asc()
        return list(db.query(model).filter(model.ticket_id == ticket.id).order_by(order).all())

    decisions = [decision_payload(d) for d in related(CustomerServiceDecision, True)]
    actions = [action_payload(a) for a in related(CustomerServiceAction)]
    from modstore_server.customer_ticket_execution import ticket_execution_overview

    return {
        **({"execution_overview": ticket_execution_overview(db, ticket)} if user.is_admin else {}),
        **delivery,
        "ticket": (
            ticket_payload(ticket) if user.is_admin else customer_view.customer_ticket_row(ticket)
        ),
        "decisions": (
            decisions if user.is_admin else [customer_view.customer_decision(d) for d in decisions]
        ),
        "actions": actions if user.is_admin else customer_view.customer_actions(actions),
        "audit_logs": (
            [_audit_payload(a) for a in related(CustomerServiceAuditLog)] if user.is_admin else []
        ),
    }


@router.patch("/tickets/{ticket_id}/expected-completion", dependencies=[Depends(_require_admin)])
async def update_ticket_expected_completion(
    ticket_id: int,
    body: CustomerTicketEtaBody,
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    ticket = _update_expected_completion(db, ticket_id, user, body.expected_completion_at)
    return {"ticket": ticket_payload(ticket)}


@router.get("/actions")
async def list_actions(
    ticket_id: Optional[int] = None,
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    q = db.query(CustomerServiceAction)
    if ticket_id:
        ticket = _visible_ticket_or_404(db, user, ticket_id)
        q = q.filter(CustomerServiceAction.ticket_id == ticket.id)
    elif not user.is_admin:
        q = q.join(
            CustomerServiceTicket,
            CustomerServiceAction.ticket_id == CustomerServiceTicket.id,
        ).filter(CustomerServiceTicket.user_id == user.id)
    rows = [action_payload(r) for r in q.order_by(CustomerServiceAction.id.desc()).limit(limit)]
    return {"items": rows if user.is_admin else customer_view.customer_actions(rows)}


@router.get("/standards")
async def list_standards(
    db: Session = Depends(get_db),
    user: User = Depends(_get_current_user),
):
    rows = db.query(CustomerServiceStandard).order_by(CustomerServiceStandard.priority.asc()).all()
    # SSOT 四种默认标准：库空时自愈补种（避免发布/迁库后后台空白）
    if not rows:
        try:
            from modstore_server.models_cs import (
                init_default_customer_service_standards,
            )

            init_default_customer_service_standards()
            rows = (
                db.query(CustomerServiceStandard)
                .order_by(CustomerServiceStandard.priority.asc())
                .all()
            )
        except RECOVERABLE_ERRORS:
            rows = []
    return {"items": [_standard_payload(r, include_policy=user.is_admin) for r in rows]}


@router.post("/standards")
async def create_standard(
    body: StandardBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    row = CustomerServiceStandard(**_configuration_values(body), created_by=user.id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _standard_payload(row, include_policy=True)


@router.put("/standards/{standard_id}")
async def update_standard(
    standard_id: int,
    body: StandardBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    row = (
        db.query(CustomerServiceStandard).filter(CustomerServiceStandard.id == standard_id).first()
    )
    if not row:
        raise HTTPException(404, "审核标准不存在")
    for key, value in _configuration_values(body).items():
        setattr(row, key, value)
    db.commit()
    db.refresh(row)
    return _standard_payload(row, include_policy=True)


@router.get("/integrations")
async def list_integrations(
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    rows = db.query(CustomerServiceIntegration).order_by(CustomerServiceIntegration.id.desc()).all()
    return {"items": [_integration_payload(r) for r in rows]}


@router.post("/integrations")
async def create_integration(
    body: IntegrationBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    row = CustomerServiceIntegration(**_configuration_values(body), created_by=user.id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _integration_payload(row)


@router.put("/integrations/{integration_id}")
async def update_integration(
    integration_id: int,
    body: IntegrationBody,
    db: Session = Depends(get_db),
    user: User = Depends(_require_admin),
):
    row = (
        db.query(CustomerServiceIntegration)
        .filter(CustomerServiceIntegration.id == integration_id)
        .first()
    )
    if not row:
        raise HTTPException(404, "集成配置不存在")
    for key, value in _configuration_values(body).items():
        setattr(row, key, value)
    db.commit()
    db.refresh(row)
    return _integration_payload(row)


from modstore_server.customer_service_delivery_api import (  # noqa: F401
    _custom_delivery_evidence as _custom_delivery_evidence,
    router as custom_delivery_router,
)
from modstore_server.customer_service_delivery_crm_api import (
    router as custom_delivery_crm_router,
)
from modstore_server.customer_service_delivery_create_api import (
    router as custom_delivery_create_router,
)
from modstore_server.customer_service_delivery_payment_api import (
    router as custom_delivery_payment_router,
)

router.include_router(custom_delivery_router)
router.include_router(custom_delivery_crm_router)
router.include_router(custom_delivery_create_router)
router.include_router(custom_delivery_payment_router)

from modstore_server.customer_issue_api import router as customer_issue_router

router.include_router(customer_issue_router)

from modstore_server.customer_service_human_api import router as customer_human_router

router.include_router(customer_human_router)

from modstore_server.customer_ticket_github import router as ticket_github_router

router.include_router(ticket_github_router)
