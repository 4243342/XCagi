"""Classify and route confirmed product defects reported in client chat."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import platform
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from app.application.private_mod_delivery_artifacts import custom_delivery_remote_json
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_MARKET_RECEIPT_STATES = {
    "pending_review": "PENDING_REVIEW",
    "terminal": "TERMINAL",
    "revoked": "DISPATCH_REVOKED",
}
_MARKET_TICKET_FOLLOWUP_MESSAGES = {
    "PENDING_REVIEW": "已登记原始反馈，市场工单 {ticket_no}。处理范围待管理员核实。",
    "TERMINAL": "原市场工单 {ticket_no} 已结束，请在原工单中查看处理记录。",
    "DISPATCH_REVOKED": "原市场工单 {ticket_no} 已停止自动派发，仍可在原工单补充材料。",
}

_REPORT_RE = re.compile(
    r"(?i)(问题|故障|缺陷|报错|失败|不能用(?![^。！？\n]{0,40}(?:代替|替代))|没反应|异常|crash|bug)"
)
_EXPLICIT_INTAKE_RE = re.compile(
    r"(提交|上报|反馈|建|创).{0,24}(产品|软件|功能|缺陷).{0,12}(问题|工单|故障|缺陷)"
)
_PLAIN_INTAKE_RE = re.compile(
    r"(?:提交|上报|反馈|建立?|创建|提|登记|报|记)(?:一?[个张条项]|一下)?(?:客服|问题|反馈|故障)?工单"
    # 「继续提交原来的工单」是客户最常见的续办说法：提交与工单之间会插入
    # 之前/原来/上次 等指代词，不能因此判成「没提出产品问题」。
    r"|(?:继续|重新|再)?(?:提交|上报|反馈|补交|补报|建立?|创建)(?:一下)?"
    r"(?:(?:之前|原来|上次|刚才|上面|上述)(?:那个|这个)?|那个|这个)的?工单"
    r"|(?:刚才|刚|上面|这个|这项|那个).{0,12}(?:记|登记)一?单"
    r"|(?:也给我|也帮我)开一张(?:吧|[。！!\s])*$"
)
_SOFTWARE_CONTEXT_RE = re.compile(
    r"软件|页面|界面|后台|客户端|桌面|功能|模块|交付中心|每日摘要|客服|菜单|侧栏|样式|显示|跨端|审计|自动化|审批|看板|图谱|管理端|市场总览"
)
# 客户描述界面观感时未必出现「问题/报错」，但续办工单需要把这些原话带上。
_UI_SYMPTOM_RE = re.compile(
    r"不明显|看不清|看不见|错位|遮挡|找不到|点不动|太丑|不好看|按钮|按键|字体|图标|主页|首页|入口"
)
_IMAGE_DATA_URL = re.compile(r"(?i)^data:image/[\w.+-]+;base64,")
_LOG_DATA_URL = re.compile(r"(?i)^data:(?:text/plain|application/octet-stream|text/x-log);base64,")
_ASSISTANT_ROLES = frozenset({"assistant", "ai"})
_ALREADY_REGISTERED_RE = re.compile(
    r"(?:工单[^\n]{0,200}已(?:受理|登记)|已(?:受理|登记)[^\n]{0,200}工单)"
)


def issue_intake_excluded(text: str) -> bool:
    # Reject intake withdrawal commands, not defect descriptions such as
    # "cannot cancel an order" or error messages containing "not found".
    text = text.strip()
    query = re.match(r"^(?:请|帮我|给我|麻烦|\s)*(?:查询|查一下|查查|查看|统计)", text)
    if query:
        ui_failure = re.match(
            r"[^，。！？；,\n]{0,12}(?:按钮|功能|页面|界面|模块|组件)"
            r"[^，。！？；,\n]{0,20}(?:报错|失败|异常|失效|没反应|无法|不能|卡死|闪退)",
            text[query.end() :],
        )
        if not ui_failure:
            return True
    return bool(
        re.search(
            r"已(?:经)?(?:解决|修复)(?:了|完成)?(?:[，,\s]*(?:谢谢|感谢)(?:你|您)?)?[。！!?\s]*$"
            r"|(?:^|[，。！？；,!?;\n])\s*(?:我|请|帮我|给我|麻烦)*"
            r"(?:(?:取消|撤回|停止|不要|不用|别|无需|不必|不想|暂不|不需要)"
            r"(?:再|继续|帮我|给我|替我|这个|这次|该|本次|\s)*"
            r"(?:工单|建单|处理|(?:登记|提交|上报|反馈|创建|建立)(?!按钮|功能|页面|界面|模块|组件))"
            r"|(?:取消|算了|不用了)(?:[，。！？；,!?;\s]|$))",
            text,
        )
    )


def looks_like_issue_report(message: str, *, awaiting_description: bool = False) -> bool:
    text = str(message or "")
    if issue_intake_excluded(text) or _manufacturing_intake(text):
        return False
    if awaiting_description and re.search(r"卡死|闪退|按钮失效", text):
        return True
    # “我有个问题，帮我查账单” is a question, not a software defect report.
    # Keep explicit ticket requests and concrete failure symptoms on the intake path.
    if _plain_intake_match(text) or _EXPLICIT_INTAKE_RE.search(text):
        return True
    if not _REPORT_RE.search(text):
        return False
    return bool(_REPORT_RE.search(text.replace("问题", "")) or _SOFTWARE_CONTEXT_RE.search(text))


def _manufacturing_intake(message: str) -> bool:
    # A negated production-query clause must not suppress an explicit request
    # for the product-issue feature. Any remaining production intent still wins.
    if re.search(r"请使用产品问题上报(?:功能)?", message or ""):
        message = re.sub(r"(?:我)?不是(?:要|在)?(?:查询|查看)生产任务", "", message)
    return bool(re.search(r"生产|制造|车间|排产|加工|装配", message or "")) and not bool(
        re.search(r"软件|页面|界面|后台|客户端|菜单|侧栏|样式|显示|图谱|看板|列表", message or "")
    )


def _plain_intake_match(message: str):
    # Manufacturing work orders remain business actions, even with a generic title.
    if _manufacturing_intake(message):
        return None
    match = _PLAIN_INTAKE_RE.search(message or "")
    if not match:
        return None
    before = (message or "")[: match.start()]
    # 「能不能/能否」只有在没有求助对象时才是用法询问：
    # 「能不能帮我/给我提交个工单」是明确请求，不能被当成在问怎么用。
    asks_for_help = bool(re.search(r"(?:帮我|给我|替我|帮忙|烦请|麻烦|请你|请帮)", before[-16:]))
    if re.search(
        r"(?:怎么|如何|哪里|在哪|不要|不用|别|无需|不必|不想|暂不|不是要|已经|已)[^。！？\n]{0,12}$",
        before,
    ):
        return None
    if not asks_for_help and re.search(r"(?:能否|能不能)[^。！？\n]{0,12}$", before):
        return None
    return match


def _bare_intake(message: str) -> bool:
    remainder = _PLAIN_INTAKE_RE.sub("", message)
    for prefix in (
        "我要",
        "我想",
        "请",
        "麻烦",
        "帮我",
        "给我",
        "替我",
        "把",
        "按",
        "就",
        "刚才",
        "刚",
        "说的",
        "上面",
        "上述",
        "这个",
        "这项",
        "那个",
        "那项",
        "问题",
        "反馈",
        "的",
    ):
        remainder = remainder.replace(prefix, "")
    return not re.sub(r"[\s，。！？：；,.!?;:]", "", remainder)


def report_message_with_context(message: str, context: dict[str, Any]) -> str:
    """Use only this request's recent customer words for a bare follow-up request."""
    if not _plain_intake_match(message) or not _bare_intake(message):
        return message
    recent = context.get("recent_messages")
    for item in reversed(recent[-6:] if isinstance(recent, list) else []):
        if not isinstance(item, dict):
            continue
        if any(
            item.get(key) is not None and str(item[key]) != str(context.get(key) or "")
            for key in ("conversation_id", "session_id", "actor_id", "local_user_id")
        ):
            continue
        content = str(item.get("content") or "").strip()[:3000]
        if item.get("role") in _ASSISTANT_ROLES and _ALREADY_REGISTERED_RE.search(content):
            # 客户端气泡角色是 ai。已登记后再说「提交工单」不得再开一张。
            return message
        if item.get("role") != "user" or not content or content == message.strip():
            continue
        if issue_intake_excluded(content):
            break
        if not (_plain_intake_match(content) or _manufacturing_intake(content)) and (
            _REPORT_RE.search(content)
            or _SOFTWARE_CONTEXT_RE.search(content)
            or _UI_SYMPTOM_RE.search(content)
        ):
            return f"此前客户说明：{content}\n本轮客户要求：{message}"
        break
    return message


def resolve_issue_report_message(
    message: str,
    context: dict[str, Any],
    params: dict[str, Any] | None = None,
) -> str:
    """在一轮「确认 / 你去提交一下」里找到真正可受理的问题描述。

    「那你去提交一下呀」这类续办请求本身不含问题，但工单内容就在本会话前面。
    按「本轮原话 → 最近用户原话 → 计划节点请求文本」的顺序取第一条能识别的；
    返回空串表示这轮确实没有可受理的问题描述。
    """
    context = context or {}
    candidates: list[str] = [str(message or "")]
    recent = context.get("recent_messages")
    for item in reversed(recent[-8:] if isinstance(recent, list) else []):
        if isinstance(item, dict) and item.get("role") not in _ASSISTANT_ROLES:
            text = str(item.get("content") or "").strip()[:3000]
            if text:
                candidates.append(text)
    for key in ("request", "description", "task", "title"):
        text = str((params or {}).get(key) or "").strip()
        if text:
            candidates.append(text)
    for index, text in enumerate(candidates):
        if issue_intake_excluded(text):
            return ""
        merged = report_message_with_context(text, context)
        if looks_like_issue_report(merged):
            return merged
        # 同一轮已经明确要提交工单时，客户自己描述过软件现象就足以作为正文，
        # 不必再要求这句话本身带「提交工单」字样。
        if index > 0 and (
            _REPORT_RE.search(merged)
            or _SOFTWARE_CONTEXT_RE.search(merged)
            or _UI_SYMPTOM_RE.search(merged)
            or (_is_substantive(merged) and _semantic_product_issue(merged))
        ):
            return merged
    return ""


def _is_substantive(text: str) -> bool:
    """「确认 / 好的 / 去吧」这类应答不能当成工单正文。"""
    return len(re.sub(r"[\s，。！？、,.!?~；;：:]", "", str(text or ""))) >= 6


def _semantic_product_issue(text: str) -> bool:
    """语义路由补充「换个说法就识别不到」的缺陷描述；模型不可用时返回 False。"""
    try:
        from app.application.intent import best_intent
    except ImportError:
        return False
    match = best_intent(text)
    return match is not None and match.intent == "product_issue"


def _labeled_line(message: str, label: str) -> str:
    match = re.search(rf"(?:^|\n)\s*{label}[：:]\s*(.+)", message or "")
    if not match:
        return ""
    return match.group(1).strip().split("\n", 1)[0][:2000]


def _attached_payloads(attachments: Any) -> tuple[list[bytes], list[tuple[str, bytes]]]:
    """Images stay screenshots. Text logs are named zip entries, never dropped silently."""
    images: list[bytes] = []
    logs: list[tuple[str, bytes]] = []
    for item in attachments if isinstance(attachments, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("data_url") or "")
        name = re.sub(r"[^A-Za-z0-9._-]", "_", str(item.get("filename") or "attachment"))[:80]
        if image := _IMAGE_DATA_URL.match(url):
            try:
                images.append(base64.b64decode(url[image.end() :], validate=True))
            except ValueError:
                logger.info("customer screenshot is not valid base64")
            continue
        kind = str(item.get("kind") or "")
        if kind == "log" or name.lower().endswith((".log", ".txt")):
            raw = url
            if log_match := _LOG_DATA_URL.match(url):
                raw = url[log_match.end() :]
                try:
                    logs.append((name or "client.log", base64.b64decode(raw, validate=True)))
                except ValueError:
                    logger.info("customer log is not valid base64")
            elif raw and not raw.startswith("data:"):
                logs.append((name or "client.log", raw.encode()))
    return images[:6], logs[:6]


def _attached_screenshots(attachments: Any) -> list[bytes]:
    """Decode the images the customer attached to the report message."""
    images, _logs = _attached_payloads(attachments)
    return images


def classify_explicit_report(message: str) -> dict[str, Any] | None:
    """Recognize an explicit defect report without requiring a model or credentials."""
    if issue_intake_excluded(message) or _manufacturing_intake(message):
        return None
    fields = dict.fromkeys(("expected", "actual"), "")
    for key in fields:
        label = "期望(?:结果|行为)?" if key == "expected" else "实际(?:结果|表现|行为)?"
        if match := re.search(label + "[：:]", message):
            value = message[match.end() :].lstrip()
            fields[key] = re.split(r"[。；;\n]", value, maxsplit=1)[0][:1000]
    plain = _plain_intake_match(message)
    explicit = bool(_EXPLICIT_INTAKE_RE.search(message or "") or plain)
    if explicit or (_REPORT_RE.search(message) and all(fields.values())):
        return {
            "type": "product_defect",
            "confidence": 0.95 if explicit else 0.9,
            **fields,
            "missing_evidence": (["issue_description"] if plain and _bare_intake(message) else [])
            + [f"{key}_behavior" for key, value in fields.items() if not value],
        }
    return None


def classify_report(client: Any, message: str, assistant_reply: str) -> dict[str, Any] | None:
    if issue_intake_excluded(message):
        return None
    explicit = classify_explicit_report(message)
    if explicit is not None:
        return explicit
    try:
        from app.infrastructure.llm.client import create_owner_completion

        response = create_owner_completion(
            client,
            model=client.default_model,
            profile="product_issue_intake",
            temperature=0,
            max_tokens=300,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": (
                        "依据客户原话及答复（无答复时只看原话）分类，只输出 JSON："
                        '{"type":"usage_question|product_defect|uncertain","confidence":0到1,'
                        '"expected":"...","actual":"...","missing_evidence":["..."]}。'
                        "咨询归 usage_question；明确软件行为错误才归 product_defect；缺失信息列入 missing_evidence。不要补造事实。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "customer": str(message)[:8000],
                            "assistant": str(assistant_reply)[:8000],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        )
        if response is None:
            return None
        raw = (response.get("choices") or [])[0].get("message", {}).get("content")
        triage = json.loads(raw) if isinstance(raw, str) else {}
        confidence = float(triage.get("confidence") or 0)
        if triage.get("type") not in {"usage_question", "product_defect", "uncertain"}:
            return None
        triage.update(
            confidence=max(0.0, min(confidence, 1.0)),
            expected=str(triage.get("expected") or "")[:1000],
            actual=str(triage.get("actual") or "")[:1000],
            missing_evidence=[str(x)[:300] for x in triage.get("missing_evidence", [])[:10]],
        )
        return triage
    except RECOVERABLE_ERRORS + (IndexError, AttributeError, TypeError):
        logger.info("client issue classification unavailable", exc_info=True)
        return None


async def submit_product_issue(
    *,
    request: Any,
    tenant_id: int | None,
    customer_message: str,
    triage: dict[str, Any],
    attachments: Any = None,
) -> dict[str, Any]:
    """Create one tenant-scoped Work Order and route its redacted bundle to Owner intake."""
    if triage.get("type") != "product_defect" or triage.get("confidence", 0) < 0.8:
        return {"state": "not_confirmed"}
    missing = list(triage.get("missing_evidence") or [])
    missing.extend(f"{key}_behavior" for key in ("expected", "actual") if not triage.get(key))
    if missing:
        return await _receive_pending_report(request, tenant_id, customer_message, missing)
    from app.application.desktop_delivery_receipt import desktop_installation_id
    from app.application.private_mod_delivery_context import (
        _private_delivery_market_token,
    )
    from app.build_identity import build_identity
    from app.desktop_runtime.support_bundle import build_evidence_ref

    shots, customer_logs = _attached_payloads(attachments)
    evidence = build_evidence_ref(screenshots=shots, customer_logs=customer_logs)
    if not evidence:
        # 客户只用文字说明问题也必须受理：先建一张「待补充诊断证据」的受理单，
        # 截图/日志只是把同一张单升级为带支持包的完整工单，不是建单前提。
        return await _receive_pending_report(
            request, tenant_id, customer_message, ["support_bundle"]
        )
    bundle_path = Path(str(evidence.get("path") or ""))
    try:
        bundle = bundle_path.read_bytes()
    except OSError:
        return {"state": "NEEDS_MORE_EVIDENCE", "missing_evidence": ["support_bundle"]}
    if len(bundle) > 256_000 or hashlib.sha256(bundle).hexdigest() != evidence.get("sha256"):
        return {
            "state": "NEEDS_MORE_EVIDENCE",
            "missing_evidence": ["valid_support_bundle"],
        }
    scope = f"tenant:{int(tenant_id or 0)}"
    digest = hashlib.sha256(
        json.dumps([scope, customer_message.strip()], ensure_ascii=False).encode()
    ).hexdigest()
    reason = customer_message.strip()[:8000]
    token = await _private_delivery_market_token(request)
    if not token:
        return {"state": "OWNER_ROUTE_UNAVAILABLE"}
    identity = build_identity()
    client_id = desktop_installation_id()
    # 市场要求非空版本；未打包/身份损坏时仍可建单。
    version_label = identity.get("product_version") or "unknown"
    context = {
        "expected": triage["expected"],
        "actual": triage["actual"],
        "confidence": triage["confidence"],
        "support_bundle_sha256": evidence["sha256"],
        "client_instance_id": client_id,
        "product_version": version_label,
        "git_sha": identity.get("git_sha", ""),
        "platform": platform.platform(),
    }
    candidate = await custom_delivery_remote_json(
        token,
        "/api/work-orders/customer-candidate",
        method="POST",
        payload={
            "source": "client_ai_product_issue",
            "dedup_key": f"client-ai:{digest}",
            "reason": "product_defect",
            **context,
        },
    )
    wo_id = str(candidate.get("wo_id") or "")
    if not wo_id:
        return {"state": "OWNER_ROUTE_UNAVAILABLE"}
    stated_title = _labeled_line(customer_message, "标题")
    title = f"客户端产品缺陷 · {stated_title or reason[:80]}"[:256]
    # 同一需求正文保持稳定；补报附件及运行身份由接收端单独持久化。
    description = (
        f"work_order_id：{wo_id}\n客户原话：{reason}\n"
        f"预期：{triage['expected']}\n实际：{triage['actual']}"
    )
    result: dict[str, Any] = {}
    try:
        result = await custom_delivery_remote_json(
            token,
            "/api/customer-service/issues/intake",
            method="POST",
            payload={
                "source": "customer_feedback",
                "source_ref": wo_id,
                "title": title,
                "description": description,
                "issue_domain": "platform",
                "acceptance_criteria": "使用相同客户端操作重现并验证原问题。",
                "work_order_id": wo_id,
                "support_bundle_sha256": evidence["sha256"],
                "support_bundle_base64": base64.b64encode(bundle).decode("ascii"),
                "customer_instance_id": client_id,
                "product_version": version_label,
                "git_sha": identity.get("git_sha", ""),
            },
        )
    except (RuntimeError, ConnectionError):
        # 回查只证明原工单存在，不能证明本次附件已保存。
        logger.info("client product issue intake not replayed; falling back to lookup")
    if (
        result.get("success") is not True
        or not result.get("ticket_id")
        or not result.get("ticket_no")
    ):
        existing = await _existing_ticket_for_source_ref(token, wo_id)
        if not existing:
            return {"state": "OWNER_ROUTE_UNAVAILABLE", "work_order_id": wo_id}
        result = {**existing, "success": True}
    saved = (
        result.get("support_bundle_saved") is True
        and result.get("support_bundle_sha256") == evidence["sha256"]
    )
    return {
        "state": _MARKET_RECEIPT_STATES.get(str(result.get("dispatch_status") or ""), "ROUTED"),
        "work_order_id": wo_id,
        "owner_ticket_id": result["ticket_id"],
        "owner_ticket_no": result["ticket_no"],
        "support_bundle_saved": saved,
        "support_bundle_sha256": evidence["sha256"] if saved else "",
        **(
            {"screenshots": evidence["screenshots"]}
            if saved and evidence.get("screenshots")
            else {}
        ),
    }


async def _receive_pending_report(
    request: Any, tenant_id: int | None, message: str, missing: list[str]
) -> dict[str, Any]:
    """Use normal authenticated intake without inventing Work Order evidence."""
    from app.application.private_mod_delivery_context import (
        _private_delivery_market_token,
    )

    token = await _private_delivery_market_token(request)
    digest = hashlib.sha256(
        json.dumps([f"tenant:{int(tenant_id or 0)}", message.strip()], ensure_ascii=False).encode()
    ).hexdigest()
    return await receive_pending_report(
        token, message, missing, source_ref=f"client-pending:{digest}"
    )


def market_ticket_followup_reply(receipt: dict[str, Any]) -> str:
    ticket_no = str(receipt.get("owner_ticket_no") or "").strip()
    reply = _MARKET_TICKET_FOLLOWUP_MESSAGES.get(str(receipt.get("state") or ""))
    return reply.format(ticket_no=ticket_no) if reply and ticket_no else ""


async def receive_pending_report(
    token: str, message: str, missing: list[str], *, source_ref: str, readback_only: bool = False
) -> dict[str, Any]:
    """Accept a report with the caller's authenticated market identity, never admin delegation."""
    if not token:
        return {"state": "OWNER_ROUTE_UNAVAILABLE"}
    reason = message.strip()[:1000]
    result = {}
    try:
        if not readback_only:
            result = await custom_delivery_remote_json(
                token,
                "/api/customer-service/issues/intake",
                method="POST",
                payload={
                    "source": "customer_feedback",
                    "source_ref": source_ref,
                    "title": f"客户端产品问题 · {reason[:100]}",
                    "description": f"客户原话：{reason}",
                    "issue_domain": "platform",
                    "acceptance_criteria": "在原工单补充期望、实际与诊断证据后复现验证。",
                },
            )
    except (RuntimeError, ConnectionError):
        result = {}
    if (
        result.get("success") is not True
        or not result.get("ticket_id")
        or not result.get("ticket_no")
    ):
        result = await _existing_ticket_for_source_ref(token, source_ref) or {}
    if not result.get("ticket_id") or not result.get("ticket_no"):
        return {"state": "OWNER_ROUTE_UNAVAILABLE"}
    return {
        "state": _MARKET_RECEIPT_STATES.get(str(result.get("dispatch_status") or ""), "RECEIVED"),
        "owner_ticket_id": result["ticket_id"],
        "owner_ticket_no": result["ticket_no"],
        "missing_evidence": sorted(set(missing)),
    }


async def _existing_ticket_for_source_ref(token: str, source_ref: str) -> dict[str, Any] | None:
    """Read back an existing formal ticket within the authenticated account."""
    try:
        listing = await custom_delivery_remote_json(
            token, f"/api/customer-service/tickets?limit=50&source_ref={quote(source_ref, safe='')}"
        )
    except (RuntimeError, ConnectionError):
        logger.info("client issue ticket lookup unavailable", exc_info=True)
        return None
    for item in listing.get("items") or []:
        if not isinstance(item, dict):
            continue
        evidence = item.get("evidence")
        if not isinstance(evidence, dict):
            continue
        if str(evidence.get("source_ref") or "") != source_ref:
            continue
        ticket_id, ticket_no = item.get("id"), str(item.get("ticket_no") or "")
        if ticket_id is None or not ticket_no:
            continue
        return {
            "ticket_id": ticket_id,
            "ticket_no": ticket_no,
            "dispatch_status": item.get("dispatch_status"),
        }
    return None


_STATUS_REQUEST = re.compile(r"查|进度|状态|处理到|处理完|怎么样|到哪|修好|解决|办好")
_FEATURE_REFERENCE = re.compile(r"工单(?:进度|状态)?(?:查询|查看)?(?:页面|按钮|入口|功能)")
_NUMBERLESS_QUERY = re.compile(
    r"(?:查(?:询|一下|看|查)?|看一下|我的).{0,20}工单(?:的?(?:处理)?(?:进度|状态))?[？?。\s]*$"
)
_TICKET_FOLLOWUP = re.compile(
    r"(?:请问|麻烦|请)?(?:帮我|我)?(?:刚才|之前|上次)?(?:提交|反馈|报修|说)?的?"
    r"(?:这|那|原)?[张个条]?(?:工单|问题|故障|反馈)[，, ]?(?:现在|目前|已经)?"
    r"(?:(?:处理得?怎么样|处理到哪一步|进度如何|状态如何)了?(?:呢|了没)?|(?:处理完|修好|解决|有结果|好)了?(?:没有|没|吗|呢|[？?]))[。？！!?]*"
)
_VAGUE_FAULT = re.compile(
    r"(?:请问)?(?:我|你们|咱们)?的?(?:这个)?(?:软件|系统|客户端|小[Xx])"
    r"(?:好像|突然|又)?(?:有|出现?|报)了?(?:一点|点|个|一些)?(?:问题|故障|异常|错误)"
    r"[了啊呀呢，, ]*(?:怎么办|咋办|怎么处理|怎么解决)?[。？！!?]*"
)


def needs_fault_details(text: str) -> bool:
    return bool(_VAGUE_FAULT.fullmatch(text.strip()))


_TICKET_NUMBER = re.compile(
    r"(?<![a-z0-9-])(?:c[disx]-?[a-f0-9][a-z0-9-]{1,61}|[0-9]{3,18})(?![a-z0-9-])",
    re.I | re.ASCII,
)
_LIFECYCLE_LABELS = frozenset({"已收到", "处理中", "有结果", "待补充", "待客户确认", "已完成"})
TICKET_AUTH_REQUIRED = "当前无法验证企业账号身份，请重新登录企业账号后查询工单。"
_TERMINAL_LABELS = {
    "closed": "已关闭",
    "rejected": "已拒绝",
    "cancelled": "已取消",
    "expired": "已过期不再处理",
}


async def reply_to_ticket_status_request(
    text: str,
    *,
    market_user_id: int,
    market_token: str,
    history: Callable[[], list[dict[str, Any]]] | None = None,
) -> str | None:
    """Return the current customer-visible status for an explicit ticket enquiry."""
    text = text.strip()
    followup = bool(_TICKET_FOLLOWUP.fullmatch(text))
    if _TICKET_NUMBER.fullmatch(text) and (not text.isdigit() or len(text) >= 6):
        numbers = [text]
    elif followup or (
        "工单" in text
        and (
            _STATUS_REQUEST.search(text)
            or re.fullmatch(r"工单(?:号|编号)?\s*[:：]?\s*[A-Za-z0-9-]{3,64}", text, re.I)
        )
        and not _FEATURE_REFERENCE.search(text)
    ):
        numbers = list(dict.fromkeys(_TICKET_NUMBER.findall(text)))
    else:
        return None
    if not numbers and (followup or _NUMBERLESS_QUERY.search(text)) and history:
        # Never use a customer-typed number or a model guess as an implicit receipt.
        receipts = {
            m.group(1)
            for turn in history()
            if turn["role"] == "service"
            and turn["origin"] == "system"
            and (
                m := re.match(
                    r"(?:工单已受理，编号：|已登记原始反馈，市场工单 )([a-zA-Z0-9-]+)。",
                    turn["body"],
                )
            )
            and _TICKET_NUMBER.fullmatch(m.group(1))
        }
        if len(receipts) == 1:
            numbers = list(receipts)
    if len(numbers) != 1:
        if numbers or followup or _NUMBERLESS_QUERY.search(text):
            return "请发送要查询的一个完整工单编号，我会核对后台状态。"
        return None
    number = numbers[0]
    if re.fullmatch(r"(?:CI[a-f0-9]{48}|CS[a-f0-9]{32})", number, re.I):
        number = number[:2].upper() + number[2:].lower()
    elif not number.isdigit():
        number = number.upper()
    if not market_token or market_user_id <= 0:
        return TICKET_AUTH_REQUIRED

    params = urlencode({"search": number, "account_id": market_user_id, "limit": 10})
    try:
        async with asyncio.timeout(8):
            result = await custom_delivery_remote_json(
                market_token, f"/api/customer-service/tickets?{params}"
            )
    except (RuntimeError, ConnectionError, TimeoutError):
        return "工单状态暂时无法核对，请稍后查询或打开原工单查看。"

    tickets = result.get("items")
    if not isinstance(tickets, list):
        return "工单状态暂时无法核对，请稍后查询或打开原工单查看。"
    for ticket in tickets:
        if (
            isinstance(ticket, dict)
            and str(ticket.get("user_id")) == str(market_user_id)
            and ticket.get("ticket_no") == number
        ):
            label = _TERMINAL_LABELS.get(
                str(ticket.get("status")), str(ticket.get("lifecycle_label") or "")
            )
            if label in _LIFECYCLE_LABELS or label in _TERMINAL_LABELS.values():
                return f"工单 {number} 当前为「{label}」。具体进度和待补充事项可在原工单查看。"
            return f"已找到工单 {number}，当前状态请打开原工单查看。"
    return "当前企业账号下未查到该工单，请核对完整工单编号。"
