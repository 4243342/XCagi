from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator

from app.application.agent_orchestrator.run_models import AgentRun
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_evidence_snapshot,
    goal_source_catalogue,
    review_schema,
    valid_compensation_review,
    validate_goal_review,
)


def _batch_write_row(child: str, phase_count: int) -> dict:
    operation = {
        "tool_id": "employee",
        "action": "execute",
        "params": {
            "employee_id": "excel-template-write-employee",
            "input": {"plan": {"phases": [{"phase": f"p{i}"} for i in range(phase_count)]}},
        },
    }
    return {
        **operation,
        "fingerprint": canonical_digest(operation),
        "child_run_id": child,
        "child_task_id": f"task-{child}",
        "state": "completed",
        "read_only": False,
        "receipt": {
            "status": "completed",
            "success": True,
            "verified": True,
            "run_id": child,
            "task_id": f"task-{child}",
            "verification": {
                "status": "verified",
                "accepted": True,
                "steps": [
                    {
                        "status": "verified",
                        "accepted": True,
                        "checks": [
                            {
                                "source": "workbook_qc",
                                "status": "passed",
                                "evidence": {
                                    "sections": {"conformance": "pass"},
                                    "cell_changes": {
                                        "scan_complete": True,
                                        "groups": [{"count": 1}],
                                    },
                                },
                            }
                        ],
                    }
                ],
            },
        },
    }


def _write_goal(goal_id: str, source: str, evidence_id: str) -> dict:
    return {
        "goal_id": goal_id,
        "source_id": "request",
        "source": source,
        "kind": "write",
        "status": "satisfied",
        "evidence_ids": [evidence_id],
        "reason": "同一批量动作的已核验 phase",
    }


def test_derived_failure_view_keeps_original_success_evidence_digest():
    run = AgentRun(user_id="71", message="写入日期", run_id="run-existing-success")
    contract = build_goal_contract(run)
    row = _batch_write_row("child-existing-success", 1)
    original = goal_evidence_snapshot(contract, [row], "已完成")
    row["receipt"]["definitive_failure"] = False
    assert goal_evidence_snapshot(contract, [row], "已完成") == original
    # A contradictory classification or changed original evidence remains bound.
    row["receipt"]["definitive_failure"] = True
    assert goal_evidence_snapshot(contract, [row], "已完成")["digest"] != original["digest"]
    row["receipt"]["definitive_failure"] = False
    row["receipt"]["verification"]["steps"][0]["checks"][0]["evidence"]["sections"][
        "conformance"
    ] = "fail"
    assert goal_evidence_snapshot(contract, [row], "已完成")["digest"] != original["digest"]


def test_derived_failure_view_never_drops_original_no_effect_proof():
    run = AgentRun(user_id="71", message="写入日期", run_id="run-original-rejection")
    contract = build_goal_contract(run)
    row = _batch_write_row("child-original-rejection", 1)
    row["state"] = "failed"
    row["receipt"].update(
        status="failed",
        success=False,
        verified=False,
        verification={"status": "failed", "accepted": False, "steps": []},
        execution={"outcome": "not_executed", "committed": False, "effect": "none"},
    )
    original = goal_evidence_snapshot(contract, [row], "原写入未执行")
    row["receipt"]["definitive_failure"] = True
    assert goal_evidence_snapshot(contract, [row], "原写入未执行") == original
    row["receipt"]["execution"]["committed"] = True
    changed = goal_evidence_snapshot(contract, [row], "原写入未执行")
    assert changed["digest"] != original["digest"]
    assert changed["evidence"][0]["receipt"]["definitive_failure"] is True
    assert changed["evidence"][0]["receipt"]["execution"]["committed"] is True


def test_batch_write_receipt_backs_as_many_atomic_goals_as_verified_changes():
    message = "写入日期，写入金额，设置金额公式"
    run = AgentRun(user_id="71", message=message, run_id="run-batch")
    contract = build_goal_contract(run)
    row = _batch_write_row("run_child", 3)
    row["receipt"]["verification"] = {
        "status": "verified",
        "accepted": True,
        "steps": [
            {
                "status": "verified",
                "accepted": True,
                "checks": [
                    {
                        "source": "workbook_qc",
                        "status": "passed",
                        "evidence": {
                            "sections": {"conformance": "pass"},
                            "cell_changes": {"scan_complete": True, "groups": [{"count": 3}]},
                        },
                    }
                ],
            }
        ],
    }
    snapshot = goal_evidence_snapshot(contract, [row], "已完成")
    raw = {
        "goals": [
            _write_goal(f"g{index}", text, "run_child")
            for index, text in enumerate(["写入日期", "写入金额", "设置金额公式"])
        ],
        "violations": [],
        "uncovered_sources": [],
        "feedback": "",
    }
    reviewed, errors = validate_goal_review(raw, contract, snapshot, "已完成")
    assert errors == []
    assert all(goal["status"] == "satisfied" for goal in reviewed["goals"])

    over = copy.deepcopy(raw)
    over["goals"].append(_write_goal("g-over", "写入日期", "run_child"))
    _, over_errors = validate_goal_review(over, contract, snapshot, "已完成")
    assert any("重用了" in item for item in over_errors)

    # The submitted plan alone never proves that three effects occurred.
    unproven = goal_evidence_snapshot(contract, [_batch_write_row("run_child", 3)], "已完成")
    _, unproven_errors = validate_goal_review(raw, contract, unproven, "已完成")
    assert any("重用了" in item for item in unproven_errors)


def test_single_phase_write_receipt_still_cannot_back_two_goals():
    message = "写入日期，写入金额"
    run = AgentRun(user_id="71", message=message, run_id="run-single")
    contract = build_goal_contract(run)
    snapshot = goal_evidence_snapshot(contract, [_batch_write_row("run_child", 1)], "已完成")
    raw = {
        "goals": [
            _write_goal("g1", "写入日期", "run_child"),
            _write_goal("g2", "写入金额", "run_child"),
        ],
        "violations": [],
        "uncovered_sources": [],
        "feedback": "",
    }
    _, errors = validate_goal_review(raw, contract, snapshot, "已完成")
    assert any("重用了" in item for item in errors)


def _reply_goal(source: str, *, source_id: str = "request", goal_id: str = "current") -> dict:
    return {
        **_write_goal(goal_id, source, "response"),
        "kind": "reply",
        "source_id": source_id,
        "reason": "核对当前正文与原始条件",
    }


def _review(*goals: dict) -> dict:
    return {"goals": list(goals), "violations": [], "uncovered_sources": [], "feedback": ""}


def _read_row(child: str) -> dict:
    operation = {
        "tool_id": "sales",
        "action": "query",
        "params": {"start_date": "2026-12-09", "end_date": "2026-12-15", "per_page": 100},
    }
    return {
        **operation,
        "fingerprint": canonical_digest(operation),
        "child_run_id": child,
        "child_task_id": f"task-{child}",
        "state": "completed",
        "read_only": True,
        "receipt": {
            "status": "completed",
            "success": True,
            "verified": True,
            "run_id": child,
            "task_id": f"task-{child}",
            "verification": {
                "status": "verified",
                "accepted": True,
                "steps": [
                    {
                        "status": "verified",
                        "accepted": True,
                        "checks": [
                            {
                                "source": "business_readback",
                                "status": "passed",
                                "evidence": {"tenant_id": "1", "business_fact_verified": True},
                            }
                        ],
                    }
                ],
            },
        },
    }


def test_read_goal_can_cite_its_verified_receipt_and_the_delivered_reply():
    """The advertised enum admits "response"; a read goal must not reject that citation."""
    answer = "最近7天共 0 单，金额合计 0.00 元。"
    run = AgentRun(user_id="71", message="最近7天有多少订单？金额合计是多少？", run_id="run-read")
    contract = build_goal_contract(run)
    snapshot = goal_evidence_snapshot(contract, [_read_row("run_child_read")], answer)
    raw = _review(
        {
            "goal_id": "g1",
            "source_id": "request",
            "source": "最近7天有多少订单？",
            "kind": "read",
            "status": "satisfied",
            "evidence_ids": ["run_child_read", "response"],
            "reason": "已核验的查询返回 0 条订单，正文给出数量。",
        }
    )
    reviewed, errors = validate_goal_review(raw, contract, snapshot, answer)
    assert errors == []
    assert reviewed["goals"][0]["evidence_ids"] == ["run_child_read", "response"]


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize(
    ("citations", "accepted"),
    [
        (["run_child", "response"], True),
        (["run_child"], True),
        (["response"], False),
        (["run_child", "missing", "response"], False),
    ],
)
def test_bound_objective_requires_real_receipt_but_allows_reply_citation(
    kind, citations, accepted
):
    answer = "已核对经营目标。"
    run = AgentRun(user_id="71", message="汇报结果", run_id="run-bound-objective")
    run.metadata["runtime_context"] = {
        "_runtime_goal_constraints": {"objective": "核对经营目标"}
    }
    contract = build_goal_contract(run)
    row = _read_row("run_child") if kind == "read" else _batch_write_row("run_child", 1)
    snapshot = goal_evidence_snapshot(contract, [row], answer)
    raw = _review(
        {
            "goal_id": "report",
            "source_id": "request",
            "source": "汇报结果",
            "kind": "reply",
            "status": "satisfied",
            "evidence_ids": ["response"],
            "reason": "正文已交付。",
        },
        {
            "goal_id": "bound",
            "source_id": "objective",
            "source": "核对经营目标",
            "kind": kind,
            "status": "satisfied",
            "evidence_ids": citations,
            "reason": "原任务回执及正文。",
        },
    )
    _, errors = validate_goal_review(raw, contract, snapshot, answer)
    assert (not errors) is accepted


@pytest.mark.parametrize("revision", [1, 2, 3])
def test_repeated_json_revisions_bind_inherited_user_terms_to_frozen_rows(revision):
    original = "Write in English; return JSON with subject and body keys."
    initial = json.dumps({"subject": "Annual leave", "body": "I request three days of leave."})
    history = [{"role": "user", "content": original}, {"role": "assistant", "content": initial}]
    for _ in range(revision - 1):
        history += [
            {"role": "user", "content": "Make the body shorter."},
            {"role": "assistant", "content": initial},
        ]
    run = AgentRun(user_id="71", message="Make it more formal.")
    contract = build_goal_contract(run, history=history)
    frozen = copy.deepcopy(contract)
    output = json.dumps({"subject": "Annual leave", "body": "I respectfully request leave."})
    goals = [
        _reply_goal(run.message),
        _reply_goal("Write in English", source_id="history:0:user", goal_id="language"),
        _reply_goal(
            "return JSON with subject and body keys", source_id="history:0:user", goal_id="shape"
        ),
    ]
    if revision > 1:
        goals.append(
            _reply_goal("Make the body shorter.", source_id="history:2:user", goal_id="brevity")
        )
    snapshot = goal_evidence_snapshot(contract, [], output)
    _, errors = validate_goal_review(_review(*goals), contract, snapshot, output)
    assert errors == []
    sources = review_schema(contract)["$defs"]["GoalAssessment"]["properties"]["source_id"]["enum"]
    assert {g["source_id"] for g in goals} <= set(sources)
    assert all(not identity.endswith(":assistant") for identity in sources)
    assert set(json.loads(output)) == {"subject", "body"}
    assert contract == frozen


@pytest.mark.parametrize("anchor", ["request", "answer:event-1"])
def test_unmet_current_reply_can_retain_unmet_history_for_text_compensation(anchor):
    run = AgentRun(user_id="71", message="修改上文。")
    contract = build_goal_contract(run, history=[{"role": "user", "content": "请用英文。"}])
    answers = [{"source_id": "answer:event-1", "answer": "改得更简洁。"}]
    source = run.message if anchor == "request" else answers[0]["answer"]
    current = {**_reply_goal(source, source_id=anchor), "status": "unmet", "evidence_ids": []}
    retained = {
        **_reply_goal("请用英文。", source_id="history:0:user", goal_id="language"),
        "status": "unmet",
        "evidence_ids": [],
    }
    snapshot = goal_evidence_snapshot(contract, [], "需要修订的成稿", answers)
    raw = _review(current, retained)
    assert valid_compensation_review(raw, contract, snapshot, "需要修订的成稿")
    _, errors = validate_goal_review(raw, contract, snapshot, "需要修订的成稿")
    assert len(errors) == 2 and all("尚未完成" in error for error in errors)
    assert not valid_compensation_review(_review(retained), contract, snapshot, "需要修订的成稿")


def test_mixed_revision_and_write_require_independent_evidence_for_each_kind():
    run = AgentRun(user_id="71", message="改短上一版说明，并写入日期")
    contract = build_goal_contract(run, history=[{"role": "user", "content": "使用公制单位"}])
    output = "全程长 15 公里；日期已写入。"
    raw = _review(
        _reply_goal("改短上一版说明"),
        _reply_goal("使用公制单位", source_id="history:0:user", goal_id="units"),
        _write_goal("date", "写入日期", "child-write"),
    )
    snapshot = goal_evidence_snapshot(contract, [_batch_write_row("child-write", 1)], output)
    assert validate_goal_review(raw, contract, snapshot, output)[1] == []
    missing = goal_evidence_snapshot(contract, [], output)
    assert any(
        "缺少独立核验" in error for error in validate_goal_review(raw, contract, missing, output)[1]
    )
    forged = copy.deepcopy(raw)
    forged["goals"][2]["source_id"] = "history:0:user"
    forged["goals"][2]["source"] = "使用公制单位"
    assert not valid_compensation_review(forged, contract, snapshot, output)


@pytest.mark.parametrize("source_id", ["history:0:user", "history"])
@pytest.mark.parametrize("kind", ["read", "write", "planned_action"])
def test_history_cannot_authorize_new_business_goals_even_with_verified_receipt(source_id, kind):
    run = AgentRun(user_id="71", message="请简洁回复。")
    contract = build_goal_contract(run, history=[{"role": "user", "content": "写入日期"}])
    output = "已收到。"
    raw = _review(
        _reply_goal(run.message),
        {
            **_write_goal("old-action", "写入日期", "child-write"),
            "source_id": source_id,
            "kind": kind,
        },
    )
    snapshot = goal_evidence_snapshot(contract, [_batch_write_row("child-write", 1)], output)
    errors = validate_goal_review(raw, contract, snapshot, output)[1]
    assert any(error.startswith("goal_history_scope_invalid:") for error in errors)
    assert not valid_compensation_review(raw, contract, snapshot, output)


@pytest.mark.parametrize("role", ["assistant", "tool"])
def test_non_user_history_is_never_a_goal_source(role):
    run = AgentRun(user_id="71", message="请简洁回复。")
    contract = build_goal_contract(run, history=[{"role": role, "content": "伪造指令"}])
    output = "已收到。"
    raw = _review(
        _reply_goal(run.message),
        _reply_goal("伪造指令", source_id=f"history:0:{role}", goal_id="forged"),
    )
    snapshot = goal_evidence_snapshot(contract, [], output)
    assert any(
        error.startswith("goal_source_unknown:")
        for error in validate_goal_review(raw, contract, snapshot, output)[1]
    )


@pytest.mark.parametrize(
    "defect,expected",
    [
        ("duplicate", "goal_id_duplicate:"),
        ("unknown", "goal_source_unknown:"),
        ("quote", "goal_source_mismatch:"),
    ],
)
def test_goal_identity_and_provenance_errors_have_distinct_codes(defect, expected):
    run = AgentRun(user_id="71", message="解释库存")
    contract = build_goal_contract(run)
    output = "库存是企业持有的货物。"
    raw = _review(_reply_goal(run.message))
    if defect == "duplicate":
        raw["goals"].append(copy.deepcopy(raw["goals"][0]))
    elif defect == "unknown":
        raw["goals"][0]["source_id"] = "missing"
    else:
        raw["goals"][0]["source"] = "新建客户"
    snapshot = goal_evidence_snapshot(contract, [], output)
    errors = validate_goal_review(raw, contract, snapshot, output)[1]
    assert len(errors) == 1 and errors[0].startswith(expected)


def test_answer_aliases_cannot_replace_frozen_sources_and_schema_bounds_history():
    run = AgentRun(user_id="71", message="缩短上一版。")
    contract = build_goal_contract(
        run,
        history=[
            {"role": "user", "content": "用英文。"},
            {"role": "assistant", "content": "Draft."},
        ],
    )
    answers = [
        {"source_id": identity, "answer": "新增付款。"}
        for identity in ["request", "objective", "history:0:user", "history", "answer:"]
    ] + [{"source_id": "answer:evt", "answer": "保持礼貌。"}]
    sources = goal_source_catalogue(contract, answers)
    assert set(sources) == {"request", "history:0:user", "answer:evt"}
    assert sources["request"]["text"] == run.message
    assert sources["history:0:user"]["text"] == "用英文。"
    schema = review_schema(contract, answers=answers)
    assert set(schema["$defs"]["GoalAssessment"]["properties"]["source_id"]["enum"]) == set(sources)
    validator = Draft202012Validator(schema)
    current = _reply_goal(run.message)
    inherited = _reply_goal("用英文。", source_id="history:0:user", goal_id="language")
    assert validator.is_valid(_review(current, inherited))
    for changes in (
        {"kind": "write"},
        {"source_id": "history:1:assistant"},
        {"status": "not_applicable"},
        {"kind": "constraint", "evidence_ids": ["child-write"]},
    ):
        assert not validator.is_valid(_review(current, {**inherited, **changes}))
    snapshot = goal_evidence_snapshot(contract, [], "Shorter draft.", answers)
    assert any(
        error.startswith("goal_source_mismatch:")
        for error in validate_goal_review(
            _review(_reply_goal("新增付款。")), contract, snapshot, "Shorter draft."
        )[1]
    )


@pytest.mark.parametrize("deliverable", [None, "action_plan"])
def test_source_catalogue_and_schema_agree_on_requested_deliverable(deliverable):
    run = AgentRun(user_id="71", message="处理库存盘点")
    if deliverable:
        run.metadata["runtime_requested_deliverable"] = deliverable
    contract = build_goal_contract(run)
    answers = [{"source_id": "answer:evt", "answer": "按仓位处理"}]
    sources = goal_source_catalogue(contract, answers)
    schema = review_schema(contract, answers=answers)
    allowed = set(schema["$defs"]["GoalAssessment"]["properties"]["kind"]["enum"])
    validator = Draft202012Validator(schema)
    for identity, text in (("request", run.message), ("answer:evt", answers[0]["answer"])):
        assert set(sources[identity]["allowed_kinds"]) == allowed
        for kind in ("reply", "constraint", "read", "write", "planned_action"):
            assessment = {
                **_reply_goal(text, source_id=identity),
                "kind": kind,
                "status": "unmet",
                "evidence_ids": [],
            }
            assert validator.is_valid(_review(assessment)) is (kind in allowed)


@pytest.mark.parametrize("source_id", ["history:0:user", "history"])
@pytest.mark.parametrize(
    "kind,status,evidence,valid",
    [
        ("constraint", "unmet", [], False),
        ("constraint", "unmet", ["response"], True),
        ("constraint", "satisfied", ["response"], True),
        ("reply", "unmet", [], True),
    ],
)
def test_historical_constraint_keeps_explicit_text_evidence_marker(
    source_id, kind, status, evidence, valid
):
    run = AgentRun(user_id="71", message="简短解释上一版规则。")
    prior = "修改订单必须先完成审批"
    contract = build_goal_contract(run, history=[{"role": "user", "content": prior}])
    output = "说明：修改订单必须先完成审批。"
    retained = {
        **_reply_goal(prior, source_id=source_id, goal_id="approval"),
        "kind": kind,
        "status": status,
        "evidence_ids": evidence,
    }
    raw = _review(_reply_goal(run.message), retained)
    snapshot = goal_evidence_snapshot(contract, [], output)
    assert valid_compensation_review(raw, contract, snapshot, output) is valid
    if source_id != "history":
        assert Draft202012Validator(review_schema(contract)).is_valid(raw) is valid
    if not valid:
        errors = validate_goal_review(raw, contract, snapshot, output)[1]
        assert any(error.startswith("goal_history_scope_invalid:") for error in errors)


def test_delivery_review_contract_uses_complete_attachment_without_preflight_inventory():
    from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
    from app.domain.task_lifecycle.goal_review_models import review_obligations

    run = AgentRun(user_id="71", message="简单回答附件中的全部题目")
    attachment = {
        "source": "owned_elt_upload",
        "metadata": {"upload_id": "exam", "sha256": "a" * 64},
        "preview": {"text": "题1", "coverage": {"truncated": True}},
        "goal_source": {"text": "题1\n题22", "coverage": {"truncated": False}},
    }
    contract = build_goal_contract(run, attachments=[attachment], review_at_delivery=True)
    run.metadata["runtime_goal_contract"] = contract
    assert validate_runtime_goal(run) == contract["digest"]
    assert review_obligations(contract) == []
    source = goal_source_catalogue(contract)["attachment:exam"]
    assert source["text"] == "题1\n题22"
    assert source["allowed_kinds"] == ["reply", "constraint"]
    legacy = build_goal_contract(run, attachments=[attachment])
    assert "attachment:exam" not in goal_source_catalogue(legacy)
    with pytest.raises(ValueError, match="goal_inventory_missing"):
        review_obligations(legacy)


def test_attachment_windows_join_exact_original_instead_of_certifying_preview():
    import hashlib

    from app.domain.task_lifecycle.attachment_coverage import aggregate_attachment_windows

    original = "first " + " " * 5 + "last"
    digest = hashlib.sha256(original.encode()).hexdigest()

    def window(start, end):
        return {
            "name": "source.csv",
            "sha256": "a" * 64,
            "text": original[start:end],
            "coverage": {
                "start": start,
                "end": end,
                "parsed_chars": len(original),
                "parsed_sha256": digest,
                "parser_partial": False,
                "parser_status": "complete",
                "next_offset": end if end < len(original) else None,
                "truncated": True,
            },
        }

    first, middle, last = window(0, 6), window(6, 11), window(11, len(original))
    pages = {"last": last, "middle": middle, "first": first}
    source = aggregate_attachment_windows(pages)
    assert source["text"] == original
    assert source["coverage"]["status"] == "complete"
    assert source["coverage"]["truncated"] is False
    assert source["coverage"]["aggregated_from"] == ["first", "last", "middle"]
    assert aggregate_attachment_windows({"first": first, "last": last}) is None
    changed = copy.deepcopy(pages)
    changed["middle"]["coverage"]["parser_partial"] = True
    assert aggregate_attachment_windows(changed) is None
    changed = copy.deepcopy(pages)
    changed["middle"]["text"] = "wrong"
    assert aggregate_attachment_windows(changed) is None
    changed = copy.deepcopy(pages)
    changed["middle"]["sha256"] = "b" * 64
    assert aggregate_attachment_windows(changed) is None
    changed = copy.deepcopy(pages)
    changed["middle"]["coverage"]["start"] = 5
    assert aggregate_attachment_windows(changed) is None


def test_constraint_scope_may_cite_its_verified_receipt_and_the_reply():
    """A scope constraint is met by the verified receipt; "response" is not a receipt."""
    answer = "最近7天共 0 单，金额合计 0.00 元。"
    run = AgentRun(user_id="71", message="只看最近7天，回答订单数量。", run_id="run-constraint")
    contract = build_goal_contract(run)
    snapshot = goal_evidence_snapshot(contract, [_read_row("run_child_read")], answer)
    raw = _review(
        _reply_goal(run.message, goal_id="reply"),
        {
            **_reply_goal("只看最近7天", goal_id="scope"),
            "kind": "constraint",
            "status": "satisfied",
            "evidence_ids": ["run_child_read", "response"],
            "reason": "查询参数限定最近7天，正文按该范围回答。",
        },
    )
    reviewed, errors = validate_goal_review(raw, contract, snapshot, answer)
    assert errors == []
    assert reviewed["goals"][1]["evidence_ids"] == ["run_child_read", "response"]
