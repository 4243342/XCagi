"""Receipt verification and run classification helpers for runtime results."""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any

from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
)
from app.domain.task_lifecycle.results import (
    execution_result_error,
    execution_result_outcome_unknown,
    execution_result_proven_not_executed,
    navigation_read,
    verification_supports_business_completion,
    verified_document_navigation,
)


def runtime_failure_diagnostics(run: Any, result: dict[str, Any]) -> dict[str, str]:
    """Describe the current failure; recovered attempts remain in their own ledger."""
    stage = kind = reason = ""
    if result.get("exit_status") in {"goal_verification_required", "goal_verification_invalid_gap"}:
        report = run.metadata.get("runtime_goal_verification") or {}
        stage = "goal_verification"
        kind = str(
            result["exit_status"]
            if result["exit_status"] == "goal_verification_invalid_gap"
            else report.get("error_code") or "goal_verification_required"
        )
        reason = str(report.get("feedback") or result.get("error") or "")
    elif result.get("execution_state") == "unknown":
        model_unknown = any(
            model_unsettled(run.metadata.get(key) or {})
            for key in ("xiaox_runtime", "codex_runtime")
        )
        stage = "model" if model_unknown else "business"
        kind = "model_usage_unknown" if model_unknown else "business_outcome_unknown"
        reason = str(result.get("error") or "")
    elif not result.get("ok") and result.get("execution_state") in {"failed", "blocked"}:
        stage = str(run.metadata.get("runtime_failure_stage") or "runtime")
        kind = str(
            run.metadata.get("runtime_failure_kind")
            or result.get("error_code")
            or result.get("exit_status")
            or "runtime_failed"
        )
        reason = str(run.metadata.get("runtime_failure_reason") or result.get("error") or "")
        if kind == "model_call_budget_exhausted":
            stage = "model"
        elif kind in {"tool_call_budget_exhausted", "tool_loop_detected"}:
            stage = "planning"
    return {"failure_stage": stage, "failure_kind": kind, "failure_reason": reason}


def receipt_state(row: dict[str, Any]) -> str:
    """Require the durable child state and its latest receipt to agree.

    A late success from a timed-out, cancelled or replaced attempt cannot
    overwrite the original unknown effect or license a second dispatch.
    """
    receipt = row.get("receipt")
    if not isinstance(receipt, dict) or not receipt:
        return "unknown"
    state = str(row.get("state") or "").strip()
    reported = str(receipt.get("status") or "").strip()
    if (
        not state
        or not reported
        or state != reported
        or state in {"claimed", "unknown", "interrupted", "partial", "timed_out"}
        or execution_result_outcome_unknown(receipt, include_execution=True)
    ):
        return "unknown"
    return state


def _completed_receipt(row: dict[str, Any]) -> dict[str, Any]:
    """Check the original invocation identity once for either evidence level."""
    raw = row.get("receipt")
    if not isinstance(raw, dict) or row.get("state") != "completed":
        return {}
    try:
        fingerprint = canonical_digest({k: row.get(k) for k in ("tool_id", "action", "params")})
    except (TypeError, ValueError):
        return {}
    if (
        row.get("child_run_id") and row.get("child_task_id")
        and row.get("fingerprint") == fingerprint
        and raw.get("run_id") == row["child_run_id"] and raw.get("task_id") == row["child_task_id"]
        and receipt_state(row) == "completed" and raw.get("success") is True
        and not execution_result_error(raw)
    ):
        return raw
    return {}


def receipt_verified(row: dict[str, Any], *, peers=()) -> bool:
    """Only host-backed, settled receipts can be presented as verified operations."""
    receipt = _completed_receipt(row)
    if not receipt:
        return False
    verified = receipt.get("verified") is True
    return (verified and verified_document_navigation(row)) or (
        verification_supports_business_completion(receipt.get("verification"))
        and (verified or (bool(peers) and navigation_read(row, peers, receipt_verified)))
    )


def receipt_read_complete(row: dict[str, Any], *, peers=()) -> bool:
    """Read-only receipts: independent verification or an accepted host contract check."""
    if row.get("tool_id") == "desktop_automation" or row.get("read_only") is not True:
        return receipt_verified(row, peers=peers)
    receipt = _completed_receipt(row)
    return bool(receipt) and verification_supports_business_completion(receipt.get("verification"))


_COUNT_REQUEST = r"(?:请)?只(?:报|要|给|返回|告诉我)(?P<matched>已匹配)?(?:总数|数量|个数)"
PRODUCT_FIELDS = ("model_number", "name", "specification", "unit", "price")
PRODUCT_FIELDS_SET = frozenset(PRODUCT_FIELDS)
PRODUCT_COLUMNS = json.dumps({"receipt_columns": PRODUCT_FIELDS}, separators=(",", ":"))


def product_order(contract: dict) -> list[str]:
    """Only project a literal roster. Conditions and extra instructions need the full model view."""
    request = contract.get("request") or {}
    scope = contract.get("scope") or {}
    if request.get("input_data") or request.get("context_evidence") or scope.get("requested_deliverable"):
        return []
    match = re.fullmatch(
        r"(?:请|帮我|请帮我)?(?:按(?:以下|下列|这些)?(?:产品|商品)?型号的(?:给定|原)?顺序(?:查询|核对)(?:产品|商品)档案"
        r"|(?:按(?:给定|原|名单)?顺序|依次|逐一)(?:查询|核对|列出)(?:以下|下列|这些)?(?:产品|商品)?型号的(?:产品|商品)?档案)"
        r"(?:[，, ]?(?:并)?(?:标出|指出|注明)(?:未找到|未匹配|缺失)的型号)?[。:：\n]\s*(.+?)\s*[。]?",
        (request.get("text") or "").strip(), re.S,
    )
    if not match:
        return []
    keys = [k.strip() for k in re.split(r"[、,，\n]", match[1])]
    if len(keys) < 2 or len({k.lower() for k in keys}) != len(keys):
        return []
    return keys if all(re.fullmatch(r"[a-zA-Z0-9_./%+*-]{1,255}", k) for k in keys) else []


def _count_reply(answer, output, count, *, products=False):
    suffix = r"[。.]?" if products else r"(?:[，,。 ].*)?"
    units = "个|条|款" if products else "人|家|位|个|条"
    if re.fullmatch(_COUNT_REQUEST + suffix, answer):
        return output if re.fullmatch(rf"(?:共|已匹配)?\s*{count}\s*(?:{units})?[。.]?", output.strip()) else ""
    return None


def product_records(params, call):
    """Match private lookup keys but only return fields from the public, redacted child call."""
    if not isinstance(call, dict) or (call.get("tool_id"), call.get("action"), call.get("status")) != (
        "products", "query", "completed"
    ):
        return {}
    public, result = call.get("params"), call.get("output")
    if not all(isinstance(p, dict) for p in (params, public, result)) or public.keys() != params.keys():
        return {}
    data = result.get("data")
    if result.get("success") is not True or not isinstance(data, list):
        return {}
    if params.keys() == {"model_numbers"}:
        keys, shown = params["model_numbers"], public["model_numbers"]
        positions, absent = result.get("missing_positions"), result.get("missing_model_numbers")
        if (not all(isinstance(v, list) for v in (keys, shown, positions, absent))
                or len(shown) != len(keys) or not 1 <= len(keys) <= 100
                or not all(type(i) is int and 1 <= i <= len(keys) for i in positions)
                or positions != sorted(set(positions)) or [shown[i - 1] for i in positions] != absent
                or len(data) + len(positions) != len(keys)):
            return {}
    elif params.keys() in ({"model_number"}, {"product_code"}):
        raw = result.get("raw")
        if (not isinstance(raw, dict) or raw.get("success") is not True or raw.get("data") != data
                or type(raw.get("total")) is not int or raw["total"] != len(data) or len(data) > 1):
            return {}
        keys, shown, positions = list(params.values()), list(public.values()), [] if data else [1]
    else:
        return {}
    records, found = {}, iter(data)
    for i, (key, label) in enumerate(zip(keys, shown), 1):
        if not isinstance(key, str) or label not in (key, "***") or key in records:
            return {}
        if i in positions:
            records[key] = (label, "未找到", "", "", "", False)
            continue
        item = next(found)
        if (not isinstance(item, dict) or not PRODUCT_FIELDS_SET.issubset(item)
                or not isinstance(item["model_number"], str) or item["model_number"].strip().lower() != label.lower()
                or not isinstance(item["name"], str) or not item["name"].strip()):
            return {}
        values = [item[k] for k in PRODUCT_FIELDS[1:]]
        if any(
            (v is not None and type(v) not in (str, int, float))
            or (isinstance(v, float) and not math.isfinite(v)) for v in values
        ):
            return {}
        records[key] = (label, *values, True)
    return records


def product_reply(order, rows, output="", answers=(), *, initial_count=""):
    from html import escape

    from tabulate import tabulate

    records = {}
    for row in rows:
        if (row.get("read_only") is not True or not receipt_verified(row)
                or (row.get("tool_id"), row.get("action")) != ("products", "query")
                or row["receipt"]["verification"].get("status") != "verified"):
            return ""
        calls = row["receipt"].get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1:
            return ""
        batch = product_records(row.get("params"), calls[0])
        if not batch or records.keys() & batch.keys():
            return ""
        records.update(batch)
    if not records or len(records) != len(order) or records.keys() != set(order):
        return ""
    if answers or initial_count:
        latest = str(answers[-1].get("answer") or "").strip() if answers else initial_count
        count = sum(record[-1] for record in records.values())
        return _count_reply(latest, output, count, products=True) or ""

    def cell(value):
        text = "" if value is None else str(value)
        return text if text == "***" else re.sub(r"([\\|`*_\[\]~])", r"\\\1", escape(text, quote=False))

    table = [[i, *map(cell, records[k][:-1])] for i, k in enumerate(order, 1)]
    if any(not value.isprintable() for row in table for value in row[1:]):
        return ""
    expected = tabulate(table, ["序号", "型号", "名称", "规格", "单位", "单价"],
                        tablefmt="github", disable_numparse=True, stralign=None)
    return expected if not output or output.strip() == expected else ""


def catalog_batches(goal, *, reference=True):
    """Auto-fill only standalone rosters. Explicit reads still require exact batch equality."""
    request, scope = goal.get("request") or {}, goal.get("scope") or {}
    if scope.get("completion_basis") != "receipts":
        return False, {}
    count, keys = count_roster(goal)
    keys = keys or product_order(goal)
    if not keys or len({k.casefold() if reference else k for k in keys}) != len(keys):
        return False, {}
    if reference and (scope.get("requested_deliverable")
            or any(request.get(key) for key in ("input_data", "context_evidence", "attachments"))
            or (count and len(request["text"].strip().splitlines()) > 1)
            or any(len(k) > 255 or not k.isprintable() or re.search(r"[,，。:：；;！？!?]", k) for k in keys)):
        return False, {}
    fields = {"products": "model_numbers"}
    if count:
        fields["customers"] = "customer_names"
    return bool(count), {
        tool: [{field: keys[i:i + 100]} for i in range(0, len(keys), 100)] for tool, field in fields.items()
    }


def ordered_read_hint(contract):
    count, batches = catalog_batches(contract)
    if batches:
        total = len(batches["products"])
        hint = (f"按原名单顺序每批最多 100 项，共 {total} 批。若 execute_read 提供 original_batch，"
                f"只在 params 中传该批号（1 至 {total}），否则按原契约逐批传完整数组。")
        if count:
            return hint + "根据上下文选客户或产品，不明确时先澄清。核验齐所有批次后只报各批 matched_count 之和，重试的同一批只计一次。"
        return hint + f"用 products.query 核对。全部核验通过后只输出 {PRODUCT_COLUMNS}，宿主按原回执填表并标明缺项。"
    if (contract.get("scope") or {}).get("completion_basis") == "receipts" and contact_order(contract):
        return f"通过 customers.query 的 customer_names 按原名单查询并核对缺失。取得完整回执后只输出 {CONTACT_COLUMNS}，宿主按原顺序填入客户名和电话。"


def render_ordered_reply(facts, rows, output):
    contract = facts.get("goal_contract") or {}
    if facts.get("goal_answers") or (contract.get("scope") or {}).get("completion_basis") != "receipts":
        return output
    if len(output) > 256 or '"receipt_columns"' not in output:
        return output
    try:
        marker = json.dumps(json.loads(output), separators=(",", ":"))
    except ValueError:
        return output
    return ordered_reply(contract, rows, marker=marker) or output


def ordered_reply(contract, rows, output="", answers=(), *, marker=None):
    """None leaves unrelated replies untouched. Empty rejects a mismatch before delivery."""
    if marker in (None, CONTACT_COLUMNS) and (order := contact_order(contract)):
        return contact_reply(order, rows, output, answers)
    if marker in (None, PRODUCT_COLUMNS) and (order := product_order(contract)):
        return product_reply(order, rows, output, answers)
    if marker is None:
        count, names = count_roster(contract)
        if names:
            if any((row.get("tool_id"), row.get("action")) == ("products", "query") for row in rows):
                return product_reply(names, rows, output, answers, initial_count=count)
            if any(_customer_read(row) for row in rows):
                return contact_reply(names, rows, output, answers, initial_count=count)
    return None


def count_roster(contract):
    """The receipt determines the entity. A count never requests a table."""
    text = (contract.get("request") or {}).get("text") or ""
    match = re.fullmatch(rf"({_COUNT_REQUEST})\s*[：:]\s*(?P<names>.+)", text.strip(), re.S)
    return (match[1], _roster_names(match["names"])) if match and match["matched"] else ("", [])


CONTACT_COLUMNS = '{"receipt_columns":["customer_name","contact_phone"]}'


def _roster_names(text):
    names = [part.strip() for part in re.split(r"[、\n]", text)]
    return names if len(names) > 1 and all(names) else []


def contact_order(contract: dict) -> list[str]:
    """Only a literal, ordered roster specifies both the requested fields and the row set."""
    text = (contract.get("request") or {}).get("text") or ""
    match = re.fullmatch(
        r"(?:请|帮我|请帮我)?(?:按(?:原|名单|原名单)?顺序|依次|逐个|逐一|分别)?(?:列出|返回|给出)"
        r"(?:以下|下列|这些|每个|每位)?客户(?:的)?(?:(?:名称|姓名|档案|全名)(?:和|与|、))?"
        r"(?:联系)?(?:电话|电话号码|手机号)\s*[：:]\s*(.+)", text.strip(), re.S,
    )
    return _roster_names(match[1]) if match else []


def _customer_read(row):
    action = row.get("tool_id"), row.get("action")
    params = row.get("params")
    return action == ("customers", "query") or (
        action == ("business_db", "read")
        and isinstance(params, dict) and params.get("entity") == "customers"
    )


def _covers_contacts(keys, data, absent, key):
    if not isinstance(data, list) or not isinstance(absent, list) or (absent and key == "id"):
        return False
    if any(not isinstance(item, dict) or (key == "id" and item.get("is_active") is not True) for item in data):
        return False
    seen = [item.get(key) for item in data] + absent
    if not isinstance(keys, list) or not all(type(k) in (int, str) for k in keys + seen):
        return False
    return len(set(seen)) == len(seen) and set(seen) == set(keys)


def catalog_summary(goal, arguments, call):
    """Project a literal roster only after checking every public hit and miss."""
    if arguments.get("action") != "query" or arguments.get("tool_id") != call.get("tool_id"):
        return None
    count, batches = catalog_batches(goal, reference=False)
    pages = batches.get(call.get("tool_id"), [])
    params, output = arguments.get("params"), call.get("output")
    if params not in pages:
        return None
    if call.get("tool_id") == "customers":
        order = params["customer_names"]
        if (call.get("action") != "query"
                or call.get("status") != "completed" or call.get("params") != params
                or not isinstance(output, dict) or output.get("success") is not True
                or not _covers_contacts(order, output.get("data"), output.get("missing_names"), "customer_name")):
            return None
    elif not product_records(params, call):
        return None
    summary = {"success": True, "matched_count": len(output["data"])}
    if len(pages) > 1:
        summary.update(batch_number=pages.index(params) + 1, batch_count=len(pages))
    if not count:
        summary.update((k, output[k]) for k in ("missing_positions", "missing_model_numbers"))
        summary["receipt_columns"] = list(PRODUCT_FIELDS)
    return summary


def contact_reply(order, rows, output="", answers=(), *, initial_count="") -> str:
    """Project only requested pairs, or verify a plain text or Markdown answer against them."""
    contacts = {}
    for row in rows:
        if row.get("read_only") is not True or not receipt_verified(row):
            return ""
        params = row.get("params")
        calls = row["receipt"].get("tool_calls")
        if not isinstance(params, dict) or not isinstance(calls, list) or len(calls) != 1:
            return ""
        call = calls[0]
        if not isinstance(call, dict) or any(call.get(k) != row.get(k) for k in ("tool_id", "action", "params")):
            return ""
        result = call.get("output")
        if not isinstance(result, dict) or result.get("success") is not True:
            return ""
        data, absent = result.get("data"), result.get("missing_names", [])
        if not _customer_read(row):
            continue
        if initial_count and (
            row["receipt"]["verification"].get("status") != "verified" or call.get("status") != "completed"
        ):
            return ""
        if row["tool_id"] == "customers":
            field = key = "customer_name"
            keys = params.get("customer_names")
            if keys is None and result.get("total") == 1:
                keys = [params.get("keyword") or params.get("unit_name")]
        else:
            # An ID lookup alone cannot identify the unique active owner of a name.
            if result.get("unique_active_names") is not True:
                return ""
            field, key, keys = "unit_name", "id", params.get("ids")
        if not _covers_contacts(keys, data, absent, key):
            return ""
        for item in data:
            name = item.get(field)
            phone = item.get("contact_phone") or "未登记电话"
            pair = (item.get("id"), phone)
            if not isinstance(name, str) or not isinstance(phone, str) or not phone.isprintable():
                return ""
            if contacts.setdefault(name, pair) != pair:
                return ""
        for name in absent:
            if contacts.setdefault(name, None) is not None:
                return ""
    requested = set(order)
    if not order or not requested <= contacts.keys():
        return ""
    if initial_count and (len(requested) != len(order) or requested != contacts.keys()):
        return ""
    if answers or initial_count:
        # A changed request cannot implicitly authorize another phone list.
        latest = str(answers[-1].get("answer") or "").strip() if answers else initial_count
        count = sum(contacts[name] is not None for name in order)
        if (reply := _count_reply(latest, output, count)) is not None:
            return reply
        if contact_order({"request": {"text": latest}}) != order:
            return ""
    pairs = [(name, contacts[name][1] if contacts[name] else "未匹配") for name in order]
    expected = "\n".join(f"{name} {phone}" for name, phone in pairs)
    if not output or output.strip() == expected:
        return expected
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if len(lines) == len(order) + 2 and re.fullmatch(
        r"\|?\s*客户(?:名称|姓名|全名)?\s*\|\s*(?:联系)?电话\s*\|?", lines[0]
    ) and re.fullmatch(r"[|:\s-]+", lines[1]):
        lines = lines[2:]
    if len(lines) != len(order):
        return ""
    for n, ((name, phone), line) in enumerate(zip(pairs, lines), 1):
        pattern = rf"(?:{n}[.、)]\s*|[-*|]\s*)?{re.escape(name)}(?:\s+|\s*[:：|]\s*){re.escape(phone)}\s*\|?"
        if not re.fullmatch(pattern, line):
            return ""
    return output


def released_runtime_artifacts(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Project only downloadable files proven by the original child readback."""
    if result.get("ok") is not True or result.get("execution_state") != "completed":
        return []
    return verified_receipt_artifacts(result.get("business_receipts") or [])


def verified_receipt_artifacts(
    rows: list[dict[str, Any]], *, drafts: bool = False
) -> list[dict[str, Any]]:
    """Extract individually proven artifacts without deciding the parent outcome."""
    from app.domain.office_draft import (
        DRAFT,
        content_digest,
        draft_action,
        draft_proposal,
    )

    files: dict[tuple[str, str], dict[str, Any]] = {}
    conflicts: set[tuple[str, str]] = set()
    protocol = "xcagi.result-verification.v1"
    for row in rows:
        if not isinstance(row, dict) or draft_action(row) != drafts or not receipt_verified(row):
            continue
        receipt, run_id = row["receipt"], row["child_run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", run_id):
            continue
        verification = receipt.get("verification") or {}
        if (
            not isinstance(verification, dict)
            or verification.get("accepted") is not True
            or verification.get("protocol", protocol) != protocol
        ):
            continue
        checked = {
            (evidence.get("artifact_id"), evidence.get("sha256"), evidence.get("draft_sha256"))
            for step in verification.get("steps") or []
            if isinstance(step, dict) and step.get("protocol", protocol) == protocol
            for check in step.get("checks") or []
            if isinstance(check, dict)
            and check.get("source") == "run_artifact"
            and check.get("status") == "passed"
            and isinstance(evidence := check.get("evidence"), dict)
            and evidence.get("run_id") == run_id
            and isinstance(evidence.get("artifact_id"), str)
            and isinstance(evidence.get("sha256"), str)
            and isinstance(evidence.get("draft_sha256", ""), str)
        }
        for artifact in receipt.get("artifacts") or []:
            if not isinstance(artifact, dict) or artifact.get("artifact_type") not in {
                "file",
                "office_document",
            }:
                continue
            artifact_id, name = artifact.get("artifact_id"), artifact.get("name")
            metadata = artifact.get("metadata") or {}
            digest = metadata.get("sha256") if isinstance(metadata, dict) else None
            if (
                not isinstance(artifact_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", artifact_id)
                or not isinstance(name, str)
                or not name.strip()
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                continue
            marker = metadata.get(DRAFT)
            publication = {}
            if drafts:
                try:
                    proposal = draft_proposal(row["params"])
                except (TypeError, ValueError):
                    continue
                if (
                    not isinstance(marker, dict)
                    or marker
                    != {
                        **row["draft_scope"],
                        "previous_version": proposal["previous_version"],
                        "content_sha256": content_digest(proposal),
                    }
                    or type(marker.get("version")) is not int
                    or marker["version"] < 1
                ):
                    continue
                publication = {
                    "publication_status": "draft",
                    "version": marker["version"],
                    "previous_version": marker["previous_version"],
                }
            elif marker is not None:
                continue
            if (
                artifact_id,
                digest,
                canonical_digest(marker) if drafts else None,
            ) not in checked:
                continue
            uri = f"/api/agent/runs/{run_id}/artifacts/{artifact_id}"
            if artifact.get("uri") != uri:
                continue
            identity = (run_id, artifact_id)
            original = files.get(identity)
            if original is not None:
                if (
                    original["metadata"]["sha256"] != digest
                    or original["artifact_type"] != artifact["artifact_type"]
                ):
                    conflicts.add(identity)
                continue
            files[identity] = {
                "run_id": run_id,
                "artifact_id": artifact_id,
                "name": name,
                "uri": uri,
                "artifact_type": artifact["artifact_type"],
                "metadata": {"sha256": digest},
                **publication,
            }
    return [file for identity, file in files.items() if identity not in conflicts]


def receipt_settled_failure(row: dict[str, Any]) -> bool:
    """A failed child may release its parent only with a settled original effect."""
    receipt = row.get("receipt") or {}
    return (
        receipt_state(row) in {"failed", "not_started", "not_executed"}
        and receipt.get("success") is False
        and (row.get("read_only") is True or execution_result_proven_not_executed(receipt))
    )


def model_unsettled(metadata: dict[str, Any]) -> bool:
    return bool(metadata.get("model_reconciliation_required")) or any(
        isinstance(request, dict) and request.get("state") in {"reserved", "unknown"}
        for request in (metadata.get("model_requests") or {}).values()
    )


def classification_metadata(run: Any) -> dict[str, Any]:
    return {
        **copy.deepcopy(run.metadata["xiaox_runtime"]),
        "goal_contract": run.metadata.get("runtime_goal_contract"),
        "goal_verification": run.metadata.get("runtime_goal_verification"),
        "goal_answers": goal_answers(run),
        **(
            {"runtime_hierarchy": copy.deepcopy(run.metadata["runtime_hierarchy"])}
            if "runtime_hierarchy" in run.metadata
            else {}
        ),
    }


def hierarchy_review_state(metadata: dict[str, Any], rows: list[dict[str, Any]]) -> dict | None:
    """Derive optional tree proof from the same original call receipts, never model status."""
    if "runtime_hierarchy" not in metadata:
        return None
    from app.domain.task_lifecycle.hierarchy import hierarchy_snapshot

    try:
        return hierarchy_snapshot(
            metadata["runtime_hierarchy"], {str(row.get("call_id") or ""): row for row in rows}
        )
    except (KeyError, TypeError, ValueError):
        return {
            "hierarchy_digest": canonical_digest(metadata["runtime_hierarchy"]),
            "all_business_verified": False,
            "error_code": "hierarchy_invalid",
        }


def completion_receipt(metadata: dict, rows: list[dict], output: str) -> dict:
    """Bind a native result to its host receipts without claiming an independent review."""
    snapshot = goal_evidence_snapshot(metadata["goal_contract"], rows, output, metadata["goal_answers"])
    report = {
        "protocol": GOAL_PROTOCOL,
        "status": "not_required",
        "mode": "business" if rows else "reply",
        "goal_digest": snapshot["goal_digest"],
        "response_digest": snapshot["response_digest"],
        "evidence_digest": snapshot["digest"],
    }
    if hierarchy := hierarchy_review_state(metadata, rows):
        report["hierarchy_digest"] = hierarchy["hierarchy_digest"]
    return {**report, "report_digest": canonical_digest(report)}


def hierarchy_report_verified(
    metadata: dict[str, Any], rows: list[dict[str, Any]], report: dict[str, Any] | None
) -> bool:
    hierarchy = hierarchy_review_state(metadata, rows)
    return hierarchy is None or (
        hierarchy.get("all_business_verified") is True
        and (report or {}).get("hierarchy_digest") == hierarchy.get("hierarchy_digest")
    )
