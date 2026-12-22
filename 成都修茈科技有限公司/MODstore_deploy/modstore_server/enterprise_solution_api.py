"""Approve a received enterprise requirement and hand its confirmed scope to XiaoC."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.orm import Session

from modstore_server import solution_advisor_catalog
from modstore_server.account_license_plans import PERSONAL_PLAN_ID
from modstore_server.account_lifecycle import lifecycle_for_user
from modstore_server.api.deps import get_current_user, get_db, require_admin
from modstore_server.auth_service import verified_email_digest
from modstore_server.customer_service_tools import begin_immediate_write
from modstore_server.db.enterprise_solutions import EnterpriseSolution
from modstore_server.db.identity import LandingContactSubmission, User
from modstore_server.db.work_orders import WorkOrderEvent
from modstore_server.enterprise_solution_manifest import (
    ReadyItem,
    SolutionManifest,
    WorkspaceReport,
    workspace_package_rights,
)
from modstore_server.operational_errors import RECOVERABLE_ERRORS
from modstore_server.production_line_business import (
    BusinessScope,
    MissingEvidence,
    accepted_prospect_quote,
    matches_solution_contact,
)
from modstore_server.public_contact_payloads import format_contact_audit_code
from modstore_server.solution_customer_followup import router as customer_followup_router
from modstore_server.solution_manifest import WorkflowTooLarge
from modstore_server.solution_reception import review_questionnaire, verified_solution_reception
from modstore_server.work_order_api import _append_event
from modstore_server.work_order_core import derive_wo_id

logger = logging.getLogger(__name__)


def _private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/enterprise-solutions",
    tags=["market"],
    dependencies=[Depends(_private_response)],
)

router.include_router(customer_followup_router)

MarketDB = Annotated[Session, Depends(get_db)]
Admin = Annotated[User, Depends(require_admin)]
Customer = Annotated[User, Depends(get_current_user)]


class Approve(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    approved: StrictBool
    market_user_id: int = Field(gt=0)
    enterprise_subject_id: str = Field(min_length=4, max_length=128)
    summary: str = Field(min_length=1, max_length=3000)
    delivery_scope: str = Field(min_length=1, max_length=3000)
    quote_ticket_id: int | None = Field(default=None, gt=0)
    manifest: SolutionManifest | None = None
    expected_approval_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Accept(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accepted: StrictBool
    approval_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    replace_code: StrictBool = False


class Redeem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^MXE1-[A-Za-z0-9_-]{43}$")
    workspace_life_id: UUID


def _now() -> datetime:
    # The market's SQLite/PostgreSQL business tables store UTC without an offset.
    return datetime.now(UTC).replace(tzinfo=None)


def _time(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if value else None


def _state(plan: EnterpriseSolution) -> str:
    if plan.redeemed_at:
        return "redeemed"
    if plan.revoked_at:
        return "revoked"
    if plan.code_hash:
        return "expired" if plan.expires_at is None or plan.expires_at <= _now() else "issued"
    return "authorized" if plan.authorized_at else "approved"


def _stored_evidence(plan: EnterpriseSolution) -> dict:
    try:
        value = json.loads(plan.reception_evidence)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _manifest_draft(db: Session, requirements: str, owner_id: int | None) -> dict:
    value = solution_advisor_catalog.build_solution_manifest(db, requirements, owner_id=owner_id)
    return SolutionManifest.model_validate(value).model_dump()


def _reports(plan: EnterpriseSolution):
    return select(WorkOrderEvent).where(
        WorkOrderEvent.wo_id == plan.work_order_no,
        WorkOrderEvent.event == "config_report",
        WorkOrderEvent.source == "enterprise_solution_desktop",
    )


def _report_view(event: WorkOrderEvent) -> dict:
    return {**json.loads(event.ref), "recorded_at": _time(event.at)}


def _current_access(db: Session, plan: EnterpriseSolution, manifest: SolutionManifest) -> dict:
    try:
        return workspace_package_rights(db, plan.market_user_id, manifest)
    except RECOVERABLE_ERRORS:
        # No installation authority while current publication or account rights are unavailable.
        return {"package_access": {}, "package_install_modes": {}}


def _view(db: Session, plan: EnterpriseSolution, *, for_update=False, with_access=False) -> dict:
    snapshot = _stored_evidence(plan)
    review = snapshot.get("review")
    acceptance = review.get("acceptance") if isinstance(review, dict) else None
    valid_review = isinstance(acceptance, str) and bool(acceptance.strip())
    price = {"pricing_status": "pending_quote"}
    state = _state(plan)
    recorded = snapshot.get("approved_quote")
    if not valid_review or "approved_quote" in snapshot:
        current = None
        if (
            isinstance(recorded, dict)
            and type(recorded.get("ticket_id")) is int
            and recorded["ticket_id"] > 0
        ):
            scope = BusinessScope(
                landing_contact_id=plan.landing_contact_id,
                customer_user_id=plan.market_user_id,
                ticket_id=recorded["ticket_id"],
            )
            try:
                current = accepted_prospect_quote(db, scope, for_update=for_update)
            except MissingEvidence:
                pass
        if valid_review and current is not None and current == recorded:
            price = {"pricing_status": "verified_quote", "pricing_summary": current["summary"]}
        else:
            price = {"pricing_status": "quote_changed"}
            if state != "redeemed":
                state = "awaiting_quote_review"
    latest_report = None
    if plan.redeemed_at and snapshot.get("manifest"):
        latest_report = db.scalar(_reports(plan).order_by(WorkOrderEvent.id.desc()).limit(1))
    current_access = {}
    if with_access and snapshot.get("manifest"):
        current_access = _current_access(
            db, plan, SolutionManifest.model_validate(snapshot["manifest"])
        )
    return {
        **current_access,
        "manifest": snapshot.get("manifest"),
        "configuration_receipt": _report_view(latest_report) if latest_report else None,
        "landing_contact_id": plan.landing_contact_id,
        "work_order_no": plan.work_order_no,
        "market_user_id": plan.market_user_id,
        "enterprise_subject_id": plan.enterprise_subject_id,
        "summary": plan.summary,
        "delivery_scope": plan.delivery_scope,
        **price,
        "acceptance_criteria": acceptance if valid_review else "",
        "approval_digest": plan.approval_digest,
        "status": state,
        "approved_at": _time(plan.approved_at),
        "accepted_at": _time(plan.accepted_at),
        "expires_at": _time(plan.expires_at),
        "redeemed_at": _time(plan.redeemed_at),
        "workspace_life_id": plan.workspace_life_id,
    }


def _locked_plan(db: Session, sid: int, owner_id: int | None = None) -> EnterpriseSolution:
    begin_immediate_write(db)
    query = select(EnterpriseSolution).where(EnterpriseSolution.landing_contact_id == sid)
    if owner_id is not None:
        query = query.where(EnterpriseSolution.market_user_id == owner_id)
    row = db.scalar(query.with_for_update())
    if row is None:
        raise HTTPException(404, "未找到此账号可操作的企业方案")
    return row


def _eligible(db: Session, user: User | None, subject: str) -> bool:
    if (
        user is None
        or user.deleted_at
        or user.is_admin
        or user.account_state in {"disabled", "deleted", "suspended", "blocked"}
        or not subject
        or user.enterprise_subject_id != subject
        or not user.enterprise_verified_at
        or not user.enterprise_verification_sha256
    ):
        return False
    license = lifecycle_for_user(db, user)
    return license.desktop_access and license.active_plan_id != PERSONAL_PLAN_ID


def _check_target(db: Session, owner_id: int, subject: str) -> User:
    target = db.scalar(select(User).where(User.id == owner_id).with_for_update())
    if target is None or not _eligible(db, target, subject):
        raise HTTPException(403, "目标账号需要已核验的同一企业主体和有效企业桌面权益")
    return target


@router.get("/queue/{before}")
def reception_queue(before: int, db: MarketDB, admin: Admin):
    """List open solution cases without exposing the customer's contact details."""
    if before < 0:
        raise HTTPException(422, "无效的分页位置")
    query = (
        select(LandingContactSubmission, EnterpriseSolution)
        .outerjoin(
            EnterpriseSolution, EnterpriseSolution.landing_contact_id == LandingContactSubmission.id
        )
        .where(
            LandingContactSubmission.source.in_(("solutions", "cs_intake")),
            EnterpriseSolution.redeemed_at.is_(None),
        )
    )
    if before:
        query = query.where(LandingContactSubmission.id < before)
    rows = db.execute(query.order_by(LandingContactSubmission.id.desc()).limit(51)).all()
    pending = []
    for lead, plan in rows[:50]:
        try:
            meta = json.loads(lead.meta_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("privacy_agreed") is not True or not lead.message:
            continue
        if lead.source == "cs_intake" and meta.get("solution_origin") is not True:
            continue
        order = derive_wo_id(f"landing-contact:{lead.id}")
        plan_stage = ""
        if plan is not None:
            plan_stage = _view(db, plan)["status"]
            if plan_stage not in {"approved", "awaiting_quote_review"}:
                continue
        pending.append((lead.id, order, plan_stage))
    events: dict[str, set[str]] = {}
    if pending:
        for order, event in db.execute(
            select(WorkOrderEvent.wo_id, WorkOrderEvent.event).where(
                WorkOrderEvent.wo_id.in_([order for _, order, _ in pending]),
                WorkOrderEvent.source == "solution_reception_host",
            )
        ):
            events.setdefault(order, set()).add(event)
    items = []
    for sid, order, plan_stage in pending:
        recorded = events.get(order, set())
        stage = "received"
        for event, name in (
            ("host_claim", "assigned"),
            ("service_read", "service_reviewed"),
            ("partner_read", "assessed"),
        ):
            if event in recorded:
                stage = name
        items.append({"audit_code": format_contact_audit_code(sid), "stage": plan_stage or stage})
    return {"items": items, "next": rows[49][0].id if len(rows) > 50 else 0}


@router.get("/admin/{sid}")
def admin_solution(sid: int, db: MarketDB, admin: Admin):
    lead = db.get(LandingContactSubmission, sid)
    if lead is None:
        raise HTTPException(404, "找不到原始需求")
    try:
        reception = {"status": "assessed", **verified_solution_reception(db, sid)}
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        reception = {"status": "waiting", "message": exc.detail}
    reception["requirements"] = lead.message
    reception["confirmed_questionnaire"] = review_questionnaire(db, lead)
    owner = json.loads(lead.meta_json or "{}").get("authenticated_solution_owner")
    candidates = db.scalars(
        select(User).where(
            User.id == owner
            if owner and not lead.email
            else User.verified_email_sha256 == verified_email_digest(lead.email)
        )
    ).all()
    target = None
    if len(candidates) == 1:
        candidate = candidates[0]
        if matches_solution_contact(lead, candidate):
            target = {
                "market_user_id": candidate.id,
                "enterprise_subject_id": candidate.enterprise_subject_id,
                "enterprise_legal_name": candidate.enterprise_legal_name,
            }
    plan = db.get(EnterpriseSolution, sid)
    draft_owner_id = None
    if target and _eligible(db, candidate, candidate.enterprise_subject_id or ""):
        bound_id = json.loads(lead.meta_json or "{}").get("market_user_id")
        if not bound_id or bound_id == candidate.id:
            draft_owner_id = candidate.id
    draft: dict | None
    try:
        draft = _manifest_draft(db, lead.message or "", draft_owner_id)
        draft_error = ""
    except (WorkflowTooLarge, solution_advisor_catalog.CatalogLookupUnavailable) as exc:
        draft = None
        if isinstance(exc, WorkflowTooLarge):
            reason = "solution_scope_review_required"
            draft_error = "方案草稿暂不可用，请核对需求范围或分阶段规划。"
        else:
            reason = "solution_catalog_unavailable"
            draft_error = "商品目录暂不可用，请稍后重试。"
        logger.warning(
            "Enterprise solution draft unavailable",
            extra={
                "submission_id": sid,
                "reason_code": reason,
                "exception_type": type(exc).__name__,
            },
        )
    return {
        "manifest_draft": draft,
        "manifest_draft_error": draft_error,
        "ok": True,
        "plan": _view(db, plan) if plan else None,
        "reception": reception,
        "target": target,
    }


@router.post("/admin/{sid}/approve")
def approve(
    sid: int,
    body: Approve,
    db: MarketDB,
    admin: Admin,
):
    if not body.approved:
        raise HTTPException(422, "请明确批准已复核的方案及交付范围")
    begin_immediate_write(db)
    lead = db.scalar(
        select(LandingContactSubmission).where(LandingContactSubmission.id == sid).with_for_update()
    )
    if lead is None:
        raise HTTPException(404, "找不到原始需求")
    receipt = verified_solution_reception(db, sid)
    plan = db.get(EnterpriseSolution, sid, with_for_update=True)
    target = _check_target(db, body.market_user_id, body.enterprise_subject_id)
    if not matches_solution_contact(lead, target):
        raise HTTPException(409, "目标市场账号与原需求的已验证联系邮箱或账号绑定不一致")
    if body.expected_approval_digest and (
        plan is None or plan.approval_digest != body.expected_approval_digest
    ):
        raise HTTPException(409, "方案版本已更新，请重新载入并复核。")
    old_snapshot = _stored_evidence(plan) if plan else {}
    old_manifest = old_snapshot.get("manifest")
    if plan is None or body.manifest is not None:
        try:
            draft = _manifest_draft(db, lead.message or "", target.id)
        except WorkflowTooLarge as exc:
            raise HTTPException(422, str(exc)) from exc
        except solution_advisor_catalog.CatalogLookupUnavailable as exc:
            raise HTTPException(503, "暂时无法核实配置清单，请稍后再试。") from exc
        if body.manifest is not None and body.manifest.model_dump() != draft:
            raise HTTPException(409, "原需求对应的目录、版本或配置步骤已变化，请重新载入并复核。")
        receipt["manifest"] = draft
    elif old_manifest is not None:
        receipt["manifest"] = old_manifest
    manifest_changed = plan is not None and old_manifest != receipt.get("manifest")
    quote_ticket_id = body.quote_ticket_id
    if (
        manifest_changed
        and quote_ticket_id is None
        and "quote_ticket_id" not in body.model_fields_set
    ):
        old_quote = old_snapshot.get("approved_quote")
        if isinstance(old_quote, dict):
            quote_ticket_id = old_quote.get("ticket_id")
    if quote_ticket_id is not None:
        scope = BusinessScope(
            landing_contact_id=sid, customer_user_id=target.id, ticket_id=quote_ticket_id
        )
        try:
            receipt["approved_quote"] = accepted_prospect_quote(db, scope, for_update=True)
        except MissingEvidence as exc:
            raise HTTPException(409, "未核实同一客户、同一需求下已确认的原定制工单报价。") from exc
    content = json.dumps(
        [
            receipt,
            body.market_user_id,
            body.enterprise_subject_id,
            body.summary,
            body.delivery_scope,
            "verified_quote" if quote_ticket_id else "pending_quote",
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    digest = hashlib.sha256(content.encode()).hexdigest()
    if plan is None:
        plan = EnterpriseSolution(
            landing_contact_id=sid,
            work_order_no=receipt["work_order_id"],
            market_user_id=target.id,
            enterprise_subject_id=body.enterprise_subject_id,
        )
        db.add(plan)
    else:
        previous = _view(db, plan, for_update=True)
        if (
            previous["status"] != "awaiting_quote_review"
            and old_snapshot.get("terms_sha256", plan.approval_digest) == digest
        ):
            return {"ok": True, "plan": previous}
        quote_added = previous["pricing_status"] == "pending_quote" and quote_ticket_id is not None
        if manifest_changed and body.expected_approval_digest != plan.approval_digest:
            raise HTTPException(409, "修订配置清单前须确认原方案版本。")
        if (
            not (previous["status"] == "awaiting_quote_review" or quote_added or manifest_changed)
            or plan.market_user_id != target.id
            or plan.enterprise_subject_id != body.enterprise_subject_id
            or plan.redeemed_at
            or plan.summary != body.summary
            or plan.delivery_scope != body.delivery_scope
        ):
            raise HTTPException(409, "该原始需求已有不同的正式方案，请核对")
        old_quote = old_snapshot.get("approved_quote")
        old_quote_hash = old_quote.get("quote_sha256") if isinstance(old_quote, dict) else None
        # Returning to identical terms in a later revision still needs fresh consent.
        receipt["terms_sha256"] = digest
        digest = hashlib.sha256(f"{plan.approval_digest}:{digest}".encode()).hexdigest()
        _append_event(
            db,
            commit=False,
            event={
                "wo_id": plan.work_order_no,
                "event": "manifest_revised" if manifest_changed else "quote_revised",
                "source": "enterprise_solution",
                "dedup_key": plan.approval_digest,
                "ref": {
                    "previous_digest": plan.approval_digest,
                    "new_digest": digest,
                    "approved_by": plan.approved_by,
                    "approved_at": _time(plan.approved_at),
                    "accepted_at": _time(plan.accepted_at),
                    "previous_quote_sha256": (
                        old_quote_hash
                        if isinstance(old_quote_hash, str)
                        and re.fullmatch(r"[a-f0-9]{64}", old_quote_hash)
                        else None
                    ),
                },
            },
        )
        plan.authorized_by = plan.authorized_at = plan.revoked_by = plan.revoked_at = None
        plan.code_hash = plan.expires_at = plan.accepted_at = None
    plan.summary = body.summary
    plan.delivery_scope = body.delivery_scope
    plan.reception_evidence = json.dumps(receipt, sort_keys=True, ensure_ascii=False)
    plan.approval_digest = digest
    plan.approved_by = admin.id
    plan.approved_at = _now()
    db.commit()
    return {"ok": True, "plan": _view(db, plan)}


@router.post("/admin/{sid}/invite")
def authorize_invite(sid: int, db: MarketDB, admin: Admin):
    plan = _locked_plan(db, sid)
    _check_target(db, plan.market_user_id, plan.enterprise_subject_id)
    if _view(db, plan, for_update=True)["status"] == "awaiting_quote_review":
        raise HTTPException(409, "原报价已变更，请先重新审批方案。")
    if _state(plan) == "redeemed":
        raise HTTPException(409, "方案已经在小C工作区核销")
    if _state(plan) in {"approved", "revoked", "expired"}:
        plan.authorized_by = admin.id
        plan.authorized_at = _now()
        plan.revoked_at = plan.revoked_by = None
        plan.code_hash = plan.expires_at = plan.accepted_at = None
        db.commit()
    return {"ok": True, "plan": _view(db, plan)}


@router.post("/admin/{sid}/revoke")
def revoke_invite(sid: int, db: MarketDB, admin: Admin):
    plan = _locked_plan(db, sid)
    if _state(plan) == "redeemed":
        raise HTTPException(409, "已核销的邀请码不能撤回")
    if not plan.revoked_at:
        plan.revoked_by = admin.id
        plan.revoked_at = _now()
        plan.code_hash = None
        db.commit()
    return {"ok": True, "plan": _view(db, plan)}


def _own_plans(db: Session, user_id: int, *, redeemed: bool, workspace: str | None = None) -> list:
    target = db.get(User, user_id)
    if not target or not _eligible(db, target, target.enterprise_subject_id or ""):
        return []
    query = select(EnterpriseSolution).where(
        EnterpriseSolution.market_user_id == user_id,
        EnterpriseSolution.enterprise_subject_id == target.enterprise_subject_id,
        EnterpriseSolution.authorized_at.is_not(None),
    )
    if redeemed:
        query = query.where(EnterpriseSolution.redeemed_at.is_not(None))
    if workspace:
        query = query.where(EnterpriseSolution.workspace_life_id == workspace)
    return [
        _view(db, plan, with_access=True)
        for plan in db.scalars(query.order_by(EnterpriseSolution.approved_at.desc()))
    ]


@router.get("/offers")
def offers(db: MarketDB, user: Customer):
    return {"ok": True, "plans": _own_plans(db, user.id, redeemed=False)}


@router.post("/{sid}/accept")
def accept(sid: int, body: Accept, db: MarketDB, user: Customer):
    plan = _locked_plan(db, sid, user.id)
    _check_target(db, user.id, plan.enterprise_subject_id)
    if _view(db, plan, for_update=True)["status"] == "awaiting_quote_review":
        raise HTTPException(409, "原报价已变更，等待顾问重新审批后再确认。")
    if not body.accepted or body.approval_digest != plan.approval_digest:
        raise HTTPException(409, "请重新核对并确认当前版本的企业方案")
    state = _state(plan)
    if state not in {"authorized", "issued", "expired"}:
        raise HTTPException(409, "方案尚未开放领取或已经终止")
    if state in {"issued", "expired"} and not body.replace_code:
        raise HTTPException(409, "已签发邀请码。如需换码，请明确确认替换原码")
    code = "MXE1-" + secrets.token_urlsafe(32)
    plan.code_hash = hashlib.sha256(code.encode()).hexdigest()
    now = _now()
    plan.accepted_at = now
    plan.expires_at = now + timedelta(days=7)
    db.commit()
    return {
        "ok": True,
        "code": code,
        "expires_at": _time(plan.expires_at),
        "plan": _view(db, plan, with_access=True),
    }


@router.post("/redeem")
def redeem(body: Redeem, db: MarketDB, user: Customer):
    begin_immediate_write(db)
    digest = hashlib.sha256(body.code.encode()).hexdigest()
    plan = db.scalar(
        select(EnterpriseSolution)
        .where(EnterpriseSolution.code_hash == digest, EnterpriseSolution.market_user_id == user.id)
        .with_for_update()
    )
    if plan is None or _state(plan) != "issued":
        raise HTTPException(409, "邀请码无效、已过期或已使用")
    _check_target(db, user.id, plan.enterprise_subject_id)
    if _view(db, plan, for_update=True)["status"] == "awaiting_quote_review":
        raise HTTPException(409, "原报价已变更，请等待重新审批并重新领取邀请码。")
    # The locked, approved manifest is the only source of free workspace grants.
    # Never grant paid, private, pending or customer-supplied dependency IDs.
    from modstore_server.db.catalog import UserMod
    from modstore_server.enterprise_entitlements import enterprise_assignable_mod_ids

    snapshot = _stored_evidence(plan).get("manifest")
    if snapshot:
        manifest = SolutionManifest.model_validate(snapshot)
        rights = workspace_package_rights(db, user.id, manifest)
        assignable = enterprise_assignable_mod_ids()
        grants = {
            item.package_id
            for step in manifest.steps
            for item in step.items
            if isinstance(item, ReadyItem)
            and item.kind in {"system", "industry"}
            and item.package_id in assignable
            and rights["package_access"].get(item.package_id) is True
            and rights["package_install_modes"].get(item.package_id) == "workspace"
        }
        existing = db.scalars(select(UserMod.mod_id).where(UserMod.user_id == user.id))
        db.add_all(
            UserMod(user_id=user.id, mod_id=mid) for mid in sorted(grants.difference(existing))
        )
    plan.redeemed_at = _now()
    plan.workspace_life_id = str(body.workspace_life_id)
    plan.code_hash = None
    db.commit()
    return {"ok": True, "plan": _view(db, plan, with_access=True)}


@router.get("/mine")
def mine(workspace_life_id: UUID, db: MarketDB, user: Customer):
    return {
        "ok": True,
        "plans": _own_plans(db, user.id, redeemed=True, workspace=str(workspace_life_id)),
    }


@router.post("/{sid}/receipt")
def record_configuration(sid: int, body: WorkspaceReport, db: MarketDB, user: Customer):
    """Record the owner's desktop observations against the exact redeemed offer."""
    plan = _locked_plan(db, sid, user.id)
    _check_target(db, user.id, plan.enterprise_subject_id)
    if (
        not plan.redeemed_at
        or plan.workspace_life_id != str(body.workspace_life_id)
        or plan.approval_digest != body.approval_digest
    ):
        raise HTTPException(409, "工作区或已核销方案版本不一致。")
    manifest = _stored_evidence(plan).get("manifest")
    parsed_manifest = SolutionManifest.model_validate(manifest) if manifest else None
    if not parsed_manifest or not body.matches(parsed_manifest):
        raise HTTPException(422, "回执须按方案逐项核对。尚未指定制品的项目需保留待确认状态。")
    snapshot = body.model_dump(mode="json")
    key = str(body.receipt_id)
    existing = db.scalar(_reports(plan).where(WorkOrderEvent.dedup_key == key))
    if existing:
        if json.loads(existing.ref) != snapshot:
            raise HTTPException(409, "该回执编号已关联不同的配置结果。")
        return {"ok": True, "receipt": _report_view(existing)}
    latest = db.scalar(_reports(plan).order_by(WorkOrderEvent.id.desc()).limit(1))
    prior_id = str(body.previous_receipt_id) if body.previous_receipt_id else None
    if prior_id != (latest.dedup_key if latest else None):
        raise HTTPException(409, "已有新的配置回执，请重新读取本机状态再回传。")
    verified_ids: set[str] = set()
    for item in body.items:
        if item.status != "verified":
            continue
        manifest_item = parsed_manifest.steps[item.step_index].items[item.item_index]
        if not isinstance(manifest_item, ReadyItem):
            raise HTTPException(422, "尚未指定制品的项目需保留待确认状态。")
        verified_ids.add(manifest_item.package_id)
    if verified_ids:
        rights = _current_access(db, plan, parsed_manifest)
        if not all(
            rights["package_access"].get(mid)
            and rights["package_install_modes"].get(mid) == "workspace"
            for mid in verified_ids
        ):
            raise HTTPException(
                409, "有配置项的版本、权益或安装方式不允许本工作区直接配置，请重新核对。"
            )
    _append_event(
        db,
        commit=False,
        event={
            "wo_id": plan.work_order_no,
            "event": "config_report",
            "source": "enterprise_solution_desktop",
            "dedup_key": key,
            "ref": snapshot,
        },
    )
    db.commit()
    recorded = db.scalar(_reports(plan).where(WorkOrderEvent.dedup_key == key))
    return {"ok": True, "receipt": _report_view(recorded)}
