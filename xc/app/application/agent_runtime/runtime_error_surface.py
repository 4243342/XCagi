"""Safe chat-visible setup and execution failures shared by legacy and Xiaox runtime migrations."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.application.agent_runtime.configuration import RuntimeSetupError

RUNTIME_SETUP_BLOCKED = (
    "运行配置未通过检查，请在模型设置中核对当前版本的运行验收和入口配置，勿重复提交原任务。"
)

_QUALIFICATION_ERRORS = {
    "runtime_qualification_required": "当前路由的运行验收尚未完成。",
    "runtime_qualification_failed": "当前模型尚未通过独立运行验收。",
    "runtime_qualification_unavailable": "本机 Xiaox 运行组件不可用，请检查安装。",
    "runtime_qualification_evidence_missing": "模型的流式、工具、压缩或恢复检查尚未全部通过。",
    "runtime_qualification_config_invalid": "本机运行验收目录无效，请检查私有数据目录。",
    "runtime_qualification_limit": "运行验收已达到调用或响应上限。",
    "runtime_qualification_interrupted": "上次运行验收已中断，调用结果尚未核清，请确认后重新验收。",
    "runtime_host_changed": "验收期间本机版本已变化，请重启应用后重新验收。",
    "runtime_billing_evidence_missing": "无法核对模型计费回执，请检查平台模型计费配置。",
    "runtime_usage_evidence_missing": "模型未返回有效用量，请检查网关的用量回执。",
    "runtime_network_denial_unverified": "模型出口访问限制未通过检查，请检查本机运行组件。",
    "runtime_upstream_attempts_unverified": "无法核实固定上游且关闭备用路由，请检查模型网关配置。",
    "runtime_stream_evidence_missing": "模型未通过 Responses 流式协议检查。",
    "runtime_model_identity_mismatch": "模型响应标识与已保存的上游配置不一致。",
    "runtime_model_response_failed": "模型响应失败，请检查已保存的模型配置。",
    "runtime_model_probe_failed": "模型验收请求未完成，请检查模型网关连接。",
    "runtime_model_quota_exhausted": "当前模型供应商的用量额度已用尽。",
    "runtime_model_account_overdue": "供应商账号欠费，请更换已授权的可用模型或联系供应商恢复账号。",
    "runtime_qualification_receipt_pending": "后台正在核对原模型验收请求，保留原请求及用量记录。",
    "runtime_qualification_receipt_unknown": "原模型验收到达对账时限，终态仍待确认，原请求已保留。",
    "runtime_qualification_receipt_unavailable": "原验收请求已结束，缺少可用于验收的完整执行证据。",
    "runtime_probe_turn_failed": "固定执行器未完成工具调用或原任务恢复检查。",
    "runtime_vision_probe_failed": "当前模型未完成图片验收请求。",
    "runtime_vision_evidence_missing": "当前模型未通过图片识别验收。",
    "runtime_probe_receipt_missing": "无法核验隔离测试的实际操作回执。",
}


_RECEIPT_PROBLEMS = {
    "invalid_binding": "原验收请求的路由绑定无法核实。",
    "read_timeout": "读取原验收回执超时。",
    "read_unavailable": "原验收回执服务暂不可达。",
    "access_denied": "原验收回执的账号访问未通过。",
    "not_found": "未查到原验收回执；不能据此确认未执行。",
    "invalid_response": "回执服务返回了无法核验的响应。",
    "identity_mismatch": "原请求或模型身份未匹配。",
    "processing": "原验收请求仍在处理。",
    "settling": "原验收请求仍在结算。",
    "receipt_missing": "原结算已超出正常恢复时限且缺少回执，仍需独立核对账务，不能自动重复执行。",
    "terminal_unverified": "原验收请求缺少已核实终态。",
    "proof_unverified": "原验收回执缺少有效的模型、用量或计费证据。",
}


def _qualification_failure(
    result: dict, *, retry_hint: str | None = None, receipt_problem: str = ""
) -> RuntimeSetupError:
    from app.application.agent_runtime.configuration import RuntimeSetupError
    from app.infrastructure.xiaox.policy import QUALIFICATION_CHECKS

    code = result.get("error_code")
    if not isinstance(code, str) or code not in _QUALIFICATION_ERRORS:
        code = "runtime_qualification_required"
    raw_checks = result.get("checks") or {}
    checks = {
        name: raw_checks[name]
        for name in QUALIFICATION_CHECKS
        if isinstance(raw_checks, dict) and raw_checks.get(name) in ("PASS", "FAIL")
    }
    hint = (
        ""
        if code
        in {"runtime_qualification_receipt_pending", "runtime_qualification_receipt_unknown"}
        else (
            retry_hint
            or "修复后可在模型设置中重新运行验收，或使用 xcagi-brain --timeout 600 runtime-check --retry。"
        )
    )
    if code == "runtime_model_probe_failed":
        if not retry_hint:
            hint = "若仍失败，请从原账号的模型设置重试。命令行仅适用于已登录同一实例的企业或个人账号。"
        host = result.get("host_identity")
        sha = host.get("git_sha") if isinstance(host, dict) else None
        if isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha):
            hint = f"该记录对应版本 {sha[:9]}，请先核对当前版本的验收状态。" + hint
    return RuntimeSetupError(
        code,
        _QUALIFICATION_ERRORS[code] + _RECEIPT_PROBLEMS.get(receipt_problem, "") + hint,
        checks=checks,
        receipt_problem=receipt_problem,
    )


# Database-driver diagnostics are private, including statements and bound values.
# Do not classify ordinary SQL examples as errors merely because they contain SQL.
_DATABASE_DIAGNOSTIC = re.compile(
    r"(?:\b(?:psycopg2?|sqlalchemy)\.(?:errors|exc)\."
    r"|\b(?:sqlite3|asyncpg)\.(?:[A-Za-z]+Error|exceptions\.)"
    r"|\[\s*(?:SQL|parameters)\s*:|\bsqlalche\.me/e/)",
    re.IGNORECASE,
)
CHAT_DATABASE_ERROR = "CHAT_DATABASE_ERROR"
_CHAT_DATABASE_MESSAGE = "CHAT_DATABASE_ERROR：数据库服务异常，请联系管理员核对。"


def redact_chat_database_errors(value: Any) -> Any:
    """Project recognizable DB error diagnostics, never change execution facts."""
    if isinstance(value, str):
        return _CHAT_DATABASE_MESSAGE if _DATABASE_DIAGNOSTIC.search(value) else value
    if isinstance(value, dict):
        return {key: redact_chat_database_errors(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_chat_database_errors(item) for item in value]
    return value


def chat_database_exception_message(error: Exception) -> str:
    from sqlalchemy.exc import SQLAlchemyError

    if isinstance(error, SQLAlchemyError) or _DATABASE_DIAGNOSTIC.search(str(error)):
        return _CHAT_DATABASE_MESSAGE
    # Unexpected server exceptions must not be copied into a public SSE error.
    return "CHAT_INTERNAL_ERROR：对话执行失败，请联系管理员核对。"


def runtime_explicitly_not_started(
    result: dict[str, Any], *, state: str, reconciling: bool, setup_blocked: bool = False
) -> bool:
    return (
        result.get("execution_started", not setup_blocked) is False
        and result.get("ok") is False
        and state in {"failed", "blocked"}
        and not reconciling
        and not result.get("business_completed")
        and not result.get("verified_operations")
        and not result.get("pending_approval")
        and not result.get("needs_user_input")
        and not result.get("business_receipts")
        and not result.get("tool_calls")
    )


def gateway_failure_message(
    result: dict[str, Any], *, reconciling: bool, not_started: bool, fallback: str
) -> str:
    """Describe the host stage without exposing exceptions or inferring task effects."""
    if result.get("ok") is not False:
        return fallback
    if result.get("error_code") == "runtime_policy_blocked":
        if (
            result.get("failure_stage") == "runtime_setup"
            and result.get("execution_state") == "blocked"
            and not reconciling
            and not any(
                result.get(key)
                for key in (
                    "pending_approval",
                    "needs_user_input",
                    "business_receipts",
                    "business_completed",
                    "verified_operations",
                    "tool_calls",
                    "output",
                    "execution_started",
                )
            )
        ):
            return RUNTIME_SETUP_BLOCKED
        return fallback
    if result.get("error_code") != "runtime_unavailable":
        return fallback
    stage = result.get("failure_stage")
    labels = {
        "runtime_storage": "读取任务存储时",
        "runtime_setup": "检查运行配置时",
        "runtime_admission": "受理任务时",
        "runtime_startup": "启动运行服务时",
        "runtime_execution": "任务执行阶段",
        "runtime_persistence": "保存任务回执时",
    }
    if not isinstance(stage, str) or stage not in labels:
        return fallback
    if not reconciling and (
        result.get("output")
        or result.get("business_receipts")
        or result.get("verified_operations")
        or result.get("business_completed")
        or fallback not in ("", "运行未能完成，原任务状态与回执已保留", "本轮执行未完成")
    ):
        return fallback
    kind = result.get("failure_kind")
    reason = "服务暂时不可用" if kind == "transient" else "服务异常"
    if kind == "database_pool_timeout":
        reason = "数据库连接池等待超时"
    elif kind == "permission":
        reason = "访问被拒绝"
    elif kind == "business":
        reason = "请求数据或参数校验未通过"
    elif kind == "permanent":
        reason = "服务返回不可恢复错误"
    if reconciling:
        guidance = "本次执行结果尚需核对，请勿重复提交业务操作。"
    elif not_started:
        guidance = "本轮未开始执行，请检查运行服务后核对原任务。"
    else:
        guidance = "请先核对任务状态和回执，勿重复提交。"
    return f"{labels[stage]}，{reason}。{guidance}"


def apply_setup_failure(
    result: dict[str, Any],
    error: Exception,
    *,
    stage: str,
    admitted: bool,
    resuming: bool,
    has_parent: bool,
) -> None:
    """Keep specific setup receipts and avoid inferring the outcome of a previous attempt."""
    from app.application.agent_runtime.configuration import RuntimeSetupError

    if isinstance(error, RuntimeSetupError):
        result.update(
            failure_stage="runtime_setup", resume_required=resuming, execution_state="blocked"
        )
        if error.receipt_problem:
            result["receipt_problem"] = error.receipt_problem
        if stage == "runtime_setup" and not resuming and not has_parent and not admitted:
            result["execution_started"] = False
    elif (
        stage == "runtime_setup"
        and not admitted
        and result["error_code"] == "runtime_policy_blocked"
    ):
        result.update(failure_stage="runtime_setup", error=RUNTIME_SETUP_BLOCKED)


def apply_native_capability_rejection(result: dict[str, Any], *, pending_model: bool) -> bool:
    """Unify an explicit local 422 without overriding uncertain receipts."""
    if (
        result.get("execution_state") != "failed"
        or result.get("reconciliation_required")
        or pending_model
        or result.get("error_code")
        in ("model_call_budget_exhausted", "tool_call_budget_exhausted", "tool_loop_detected")
    ):
        return False
    terminal = next(
        (
            event
            for event in reversed(result.get("trajectory") or [])
            if event.get("event") == "turn/completed"
            and event.get("turn_id") == result.get("turn_id")
            and event.get("native_error_code") in ("model_capability_unverified", "qualification_host_changed")
        ),
        None,
    )
    if terminal is None:
        return False
    message = (
        "当前程序版本与验收记录不符。请重启客户端完成新版本验收，原任务与回执已保留。"
        if terminal["native_error_code"] == "qualification_host_changed"
        else "当前模型尚未完成本次请求所需能力的独立验收，原任务与回执已保留。"
    )
    result.update(
        ok=False,
        business_completed=False,
        reply_completed=False,
        runtime_completed=False,
        execution_state="blocked",
        exit_status="runtime_qualification_required",
        error_code="runtime_qualification_required",
        error=message,
        output=message,
        failure_stage="runtime_setup",
        failure_kind="runtime_qualification_required",
        failure_reason=message,
        retryable=False,
        resume_required=False,
        **(
            {"required_capabilities": terminal["native_required_capabilities"]}
            if terminal.get("native_required_capabilities")
            else {}
        ),
    )
    return True


def public_runtime_failure(error: Exception) -> dict[str, Any]:
    """Publish a stable error code, not a private model/token/host exception."""
    from app.application.agent_runtime import configuration

    # No unknown exception is exposed by this helper.
    if not isinstance(error, configuration.RuntimePolicyError):
        raise TypeError("runtime policy error required")
    messages = {
        **_QUALIFICATION_ERRORS,
        "runtime_not_qualified": "运行配置尚未通过核验，请检查模型设置或联系部署管理员。",
        "runtime_configuration_required": "请核对模型设置",
        "runtime_login_required": "当前账号登录已失效，请重新登录后继续原任务。",
        "runtime_account_model_required": "请在模型设置中选择当前账号可用的平台模型或自带密钥模型。",
        "runtime_storage_invalid": "运行验收状态无法读取，请检查本机数据目录权限。",
        "runtime_qualification_in_progress": "当前模型正在完成运行验收，请稍后继续。",
        "runtime_changed": "原任务的模型配置已变化，请恢复原路由后继续；任务和回执已保留。",
        "runtime_platform_unavailable": "平台模型配置暂时无法读取，请检查网络后重试。",
        "runtime_host_unverified": "本机版本身份无法核验，请检查安装包或部署版本记录。",
    }
    error_code = getattr(error, "code", None)
    code = (
        error_code
        if isinstance(error_code, str) and error_code in messages
        else "runtime_not_qualified"
    )
    checks = getattr(error, "checks", {})
    receipt_problem = getattr(error, "receipt_problem", "")
    note = (
        _RECEIPT_PROBLEMS.get(receipt_problem, "")
        if isinstance(receipt_problem, str)
        and code
        in {"runtime_qualification_receipt_pending", "runtime_qualification_receipt_unknown"}
        else ""
    )
    return {
        "error_code": code,
        "message": messages[code] + note,
        **({"receipt_problem": receipt_problem} if note else {}),
        "checks": {
            name: checks[name]
            for name in configuration.QUALIFICATION_CHECKS
            if isinstance(checks, dict) and checks.get(name) in ("PASS", "FAIL")
        },
    }


# Only host-defined codes are projected into chat prose. Raw failure_reason and
# verification feedback may contain private business data or provider details.
_REVIEW_FAILURE_MESSAGES = {
    "goal_verification_timeout": "目标核验超时，尚不能确认任务完成。",
    "goal_verification_unavailable": "目标核验服务暂时不可用，尚不能确认任务完成。",
    "goal_verification_format_invalid": "目标核验结果格式无效，尚不能确认任务完成。",
    "goal_verification_transport_error": "目标核验服务连接失败，尚不能确认任务完成。",
    "goal_verification_budget_exhausted": "目标核验预算已用尽，尚不能确认任务完成。",
    "goal_verification_context_exhausted": "目标核验内容超过上下文容量，尚不能确认任务完成。",
}
_EXECUTION_FAILURE_MESSAGES = {
    "xiaox_context_limit": "小 X 的上下文达到上限，本轮未完成。",
    "xiaox_session_budget": "小 X 的会话预算已用尽，本轮未完成。",
    "xiaox_usage_limit": "模型服务报告用量已达上限，本轮未完成。",
    "xiaox_rate_limit": "模型服务触发限流，本轮未完成。",
    "xiaox_overloaded": "模型服务暂时过载，本轮未完成。",
    "xiaox_model_missing": "模型服务找不到指定模型，请核对模型配置。",
    "xiaox_unauthorized": "模型请求未获授权，请核对原任务的模型授权。",
    "xiaox_bad_request": "模型服务未接受请求格式，本轮未完成。",
    "xiaox_service_error": "模型服务内部出错，本轮未完成。",
    "xiaox_connection_failed": "小 X 的请求连接失败，请核对原任务回执。",
    "xiaox_stream_connection": "小 X 无法建立响应流，请核对原任务回执。",
    "xiaox_stream_lost": "小 X 的响应流已断开，请核对原任务回执，勿重复提交。",
    "xiaox_attempt_limit": "小 X 的请求已达到重试上限，请核对原任务回执。",
    "model_request_timeout": "模型请求超时，本轮未确认任务完成。",
    "llm_timeout": "模型请求超时，本轮未确认任务完成。",
    "model_request_failed": "模型请求失败，本轮未确认任务完成。",
    "model_response_invalid": "模型返回的结果不符合执行要求，本轮未确认任务完成。",
    "rate_limited": "模型或工具服务触发限流，本轮未确认任务完成。",
    "context_window_exceeded": "模型上下文已达到容量限制，本轮未确认任务完成。",
    "model_call_budget_exhausted": "本轮模型调用次数已达到上限，任务尚未完成。",
    "tool_call_budget_exhausted": "本轮工具调用次数已达到上限，任务尚未完成。",
    "runtime_budget_exhausted": "本轮执行预算已用尽，任务尚未完成。",
    "tool_loop_detected": "检测到工具重复调用，已停止继续执行，任务尚未完成。",
    "react_no_progress_exhausted": "原任务没有新的已核验进展，已停止重复恢复。",
    "model_stream_interrupted": "上游模型响应流意外中断，本轮未确认任务完成。如涉及写入，请先核对原任务回执，勿重复提交。",
    "runtime_busy": "当前账号已有任务正在执行，请等待原任务完成后再试。",
    "tool_timeout": "工具执行超时，本轮未确认任务完成。",
    "tool_timeout_unknown": "工具执行超时，结果尚未确认。如涉及数据写入，请先核对原任务或业务记录，勿重复提交。",
    "tool_unavailable": "目标工具服务暂时不可用，本轮未确认任务完成，请稍后重试或检查对应服务状态。",
    "tool_rate_limited": "工具调用过于频繁，本次操作尚未开始，请稍候片刻后重试。",
    "tool_concurrency_limited": "工具并发任务已达上限，本次操作尚未开始，请稍候片刻后重试。",
    "tool_admission_timeout": "工具排队等待超时，本次操作尚未开始，请稍后重试。",
    "tool_circuit_open": "该工具暂时处于熔断保护状态，本次操作尚未开始，请稍后再试。",
    "tool_permission_denied": "当前账号缺少执行该工具的权限，请联系管理员核对授权。",
    "tool_worker_exited": "工具执行进程意外退出，本轮未确认任务完成，请先核对原任务状态后再决定是否重试。",
    "tool_deadline_expired": "本次工具调用已超出时间预算，未继续执行。请缩小单次任务范围或稍后重试。",
    "tool_cancelled": "工具执行已被取消，未继续后续步骤。",
    "execution_mode_plan_blocked": "当前会话处于方案（只读）模式，尚未执行写入操作。如需继续执行，请明确发出「开始执行」指令。",
    "schema_validation_failed": "工具调用参数不符合接口格式要求，请补充或修正输入信息后重试。",
    "preview_required": "该操作需要先完成预览确认后再执行，请先执行预览步骤。",
    "budget_exceeded": "本轮任务已达到执行预算上限，已停止继续执行。请查看原任务进度与已完成的步骤。",
    "approval_rejected": "审批未通过，原任务未继续执行。",
    "approval_timeout": "审批等待已超时，原任务未继续执行。",
    "clarification_timeout": "等待补充信息已超时，原任务已停止，请重新发起或在原任务继续。",
    **_REVIEW_FAILURE_MESSAGES,
    "goal_verification_required": "原任务目标尚未全部通过核验，不能确认任务完成。",
    "empty_reply": "模型没有返回可交付的正文，本轮回复未完成。",
    "agent_run_internal_error": "Agent 执行出现内部异常，本轮未确认任务完成。",
}
_GENERIC_EXECUTION_TEXT = frozenset(
    {
        "本轮执行未完成",
        "本轮运行尚未完成，未确认任务完成",
        "本轮结果未通过核验，未发布正文",
        "本轮未返回可交付的回复",
        "Agent run 失败",
        "Agent 执行失败，详细信息已记录",
        "业务任务执行失败，详细信息已记录",
        "业务任务已被安全校验阻止，未确认执行完成",
        "agent_run_internal_error",
    }
)


def actionable_execution_failure(result: dict[str, Any], *, state: str, text: str) -> str:
    """Improve only generic terminal failure copy, without changing the receipt."""
    text = redact_chat_database_errors(text)
    if (
        result.get("ok") is not False
        or state not in {"failed", "blocked", "timed_out"}
        or result.get("business_completed") is True
        or result.get("verified_operations") is True
        or result.get("pending_approval")
        or result.get("needs_user_input")
        or result.get("reconciliation_required")
        or result.get("business_receipts")
    ):
        return text
    from app.domain.task_lifecycle.agent_runtime_results import INCOMPLETE_GOAL_MESSAGE

    if text == INCOMPLETE_GOAL_MESSAGE:
        # The original verdict stays blocked. Only expose the host's specific
        # review failure, never a provider response or an unrelated tool error.
        kind = result.get("failure_kind")
        if (
            result.get("failure_stage") == "goal_verification"
            and result.get("exit_status") == "goal_verification_required"
            and isinstance(kind, str)
            and kind in _REVIEW_FAILURE_MESSAGES
        ):
            return _REVIEW_FAILURE_MESSAGES[kind] + "请在原任务中核对，勿重复提交。"
        return text
    if text.strip().rstrip("。") not in _GENERIC_EXECUTION_TEXT:
        return text
    for key in ("error_code", "failure_kind", "exit_status"):
        code = result.get(key)
        if isinstance(code, str) and code in _EXECUTION_FAILURE_MESSAGES:
            return _EXECUTION_FAILURE_MESSAGES[code]
    return text
