"""Fast, deterministic golden eval suite for core agent architecture contracts.

Covers:
1. Unified ActionableError contract (stage, plain Chinese reason, next_action, secret safety)
2. Xiaox runtime boundary error translation (preserving exact invariants)
3. CapabilityManifest refusal of unsupported data sources before background routing
4. MetricAnswer exact comparison / difference / ratio arithmetic
5. Versioned PromptRegistry integrity
"""

from __future__ import annotations

import logging

import pytest

from app.application.agent_runtime.prompt_registry import (
    PROMPT_VERSION,
    get_prompt,
    list_prompts,
)
from app.application.agent_runtime.xiaox_runtime_errors import (
    translate_runtime_boundary_error,
)
from app.domain.task_lifecycle.actionable_errors import (
    DEFAULT_FALLBACK_REASON,
    resolve_actionable_error,
)
from app.domain.task_lifecycle.metric_answer import (
    CapabilityManifest,
    compute_metric_answer,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError
from app.infrastructure.xiaox.transport import XiaoxTransportError


@pytest.mark.parametrize(
    ("code", "expected_stage", "expected_action", "expected_retryable"),
    [
        ("xiaox_timeout", "runtime", "open_task", False),
        ("runtime_component_unavailable", "runtime", "check_version", False),
        ("runtime_event_conflict", "runtime", "open_task", False),
        ("reconciliation_required", "tool", "open_task", False),
        ("model_rate_limited", "model", "wait_and_retry", True),
        ("model_timeout", "model", "retry", True),
        ("model_unavailable", "model", "switch_model", True),
        ("model_auth_failed", "permission", "reauth", False),
        ("permission_denied", "permission", "grant_permission", False),
        ("unsupported_data_source", "routing", "narrow_request", False),
        ("tool_rate_limited", "tool", "wait_and_retry", True),
        ("tool_concurrency_limited", "tool", "wait_and_retry", True),
        ("tool_admission_timeout", "tool", "retry", True),
        ("goal_verification_budget_exhausted", "budget", "narrow_request", False),
        ("verification_budget_insufficient", "budget", "narrow_request", False),
        ("goal_verification_invalid_gap", "verify", "open_task", False),
        ("goal_verification_custom_error", "verify", "open_task", False),
        ("model_custom_upstream", "model", "switch_model", False),
        ("permission_custom_scope", "permission", "grant_permission", False),
    ],
)
def test_actionable_error_catalog_and_prefixes(
    code: str, expected_stage: str, expected_action: str, expected_retryable: bool
) -> None:
    err = resolve_actionable_error(code)
    assert err.error_code == code
    assert err.stage == expected_stage
    assert err.next_action == expected_action
    assert err.retryable is expected_retryable
    assert err.user_reason
    payload = err.to_dict()
    assert set(payload) == {"error_code", "stage", "user_reason", "next_action", "retryable"}


def test_unknown_exception_text_is_never_leaked_without_passthrough() -> None:
    secret_msg = "Traceback: Bearer sk-secret-1234567890"
    err = resolve_actionable_error("completely_unknown_bug", raw_message=secret_msg)
    assert err.user_reason == DEFAULT_FALLBACK_REASON
    assert "sk-secret" not in err.user_reason
    assert "Traceback" not in err.user_reason


def test_outcome_unknown_overrides_to_manual_reconciliation() -> None:
    err = resolve_actionable_error("model_timeout", outcome_unknown=True)
    assert err.stage == "tool"
    assert err.next_action == "open_task"
    assert err.retryable is False
    assert "原任务" in err.user_reason


def test_translate_runtime_boundary_error_preserves_invariants(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("test.xiaox_runtime_errors")

    react_err = XiaoxBindingError("react_budget_exhausted", "本轮工具调用次数已达上限")
    tr = translate_runtime_boundary_error(react_err, logger=logger)
    assert tr.actionable.error_code == "react_budget_exhausted"
    assert tr.actionable.stage == "verify"
    assert tr.actionable.user_reason == "本轮工具调用次数已达上限"
    assert tr.runtime_status == "failed"

    conflict_err = XiaoxBindingError("runtime_event_conflict", "event seq mismatch")
    with caplog.at_level(logging.WARNING):
        tr = translate_runtime_boundary_error(conflict_err, logger=logger)
    assert tr.native_event_error == "event seq mismatch"
    assert tr.result_updates()["native_event_error"] == "event seq mismatch"

    imp_err = ImportError("missing", name="broken_mod")
    tr = translate_runtime_boundary_error(imp_err, logger=logger)
    assert tr.actionable.error_code == "runtime_component_unavailable"
    assert tr.actionable.next_action == "check_version"

    to_err = TimeoutError("timed out")
    tr = translate_runtime_boundary_error(to_err, logger=logger)
    assert tr.actionable.error_code == "xiaox_timeout"
    assert tr.runtime_status == "interrupted"

    for state in ("cancelled", "paused"):
        tr = translate_runtime_boundary_error(XiaoxBindingError(state, state), logger=logger)
        assert tr.runtime_status == state

    unknown_err = XiaoxTransportError("transport_failed", "socket dropped", outcome_unknown=True)
    tr = translate_runtime_boundary_error(unknown_err, logger=logger)
    assert tr.transport_outcome_unknown is True
    assert tr.reconciliation_required is True
    assert tr.actionable.retryable is False


@pytest.mark.parametrize(
    ("question", "should_refuse"),
    [
        ("上周谁投诉过我们", True),
        ("帮我查一下最近售后工单", True),
        ("看看我的工资条明细", True),
        ("现在有多少在架商品", False),
        ("在架和下架哪个多，多多少", False),
    ],
)
def test_capability_manifest_detects_unsupported_sources(question: str, should_refuse: bool) -> None:
    manifest = CapabilityManifest(sources=frozenset({"market", "delivery", "tasks", "health"}))
    refusal = manifest.detect_unsupported_source(question)
    if should_refuse:
        assert refusal is not None and "未接入" in refusal
    else:
        assert refusal is None


@pytest.mark.parametrize(
    ("question", "obs", "expected_substrings"),
    [
        (
            "在架和下架哪个多，多多少",
            {"market": {"counts": {"total": 198, "listed": 140, "delisted": 58}}},
            ("在架更多", "多 82 个", "140 - 58 = 82"),
        ),
        (
            "在架和下架哪个少，少多少",
            {"market": {"counts": {"total": 198, "listed": 140, "delisted": 58}}},
            ("下架更少", "少 82 个"),
        ),
        (
            "在架和下架差多少",
            {"market": {"counts": {"total": 200, "listed": 100, "delisted": 100}}},
            ("一样多", "100 个", "差值 0"),
        ),
        (
            "下架占比是多少",
            {"market": {"counts": {"total": 198, "listed": 140, "delisted": 58}}},
            ("下架 58 个", "198", "29.29%"),
        ),
        (
            "下架占比是多少",
            {"market": {"counts": {"total": 0, "listed": 0, "delisted": 0}}},
            ("总数为 0",),
        ),
        (
            "购买交付和体验交付哪个多，多多少",
            {"delivery": {"standard": {"total": 30}, "trial": {"total": 12}}},
            ("购买交付更多", "多 18 单"),
        ),
        (
            "最近任务失败率是多少",
            {"tasks": {"checked": 8, "failed": [{"task_id": "t1"}, {"task_id": "t2"}]}},
            ("失败 2 个", "25%"),
        ),
        (
            "最近任务成功率是多少",
            {"tasks": {"checked": 8, "failed": [{"task_id": "t1"}, {"task_id": "t2"}]}},
            ("成功率未知", "非失败 6 个", "75%"),
        ),
    ],
)
def test_compute_metric_answer_eval(
    question: str, obs: dict, expected_substrings: tuple[str, ...]
) -> None:
    ans = compute_metric_answer(question, obs)
    assert ans is not None
    for s in expected_substrings:
        assert s in ans.answer


def test_prompt_registry_integrity() -> None:
    prompts = list_prompts()
    assert len(prompts) >= 3
    for tmpl in prompts:
        assert tmpl.version == PROMPT_VERSION
        assert tmpl.text.strip()
        assert tmpl.purpose.strip()
        assert get_prompt(tmpl.role) is tmpl
    with pytest.raises(KeyError):
        get_prompt("nonexistent_role")
