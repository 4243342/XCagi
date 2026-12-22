"""The frozen child protocol rejects identity, schema and allocation violations."""

from __future__ import annotations

import copy
from unittest.mock import Mock, call

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from app.domain.task_lifecycle import subtask_contract as protocol
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.subtask_contract import (
    EmployeeAssignment,
    SubtaskContract,
    SubtaskContractError,
    freeze_contract,
    validate_contract,
    validate_contract_input,
    validate_contract_output,
    validate_contract_set,
)


def _proposal(task="child-1", **changes):
    return {
        "task_id": task,
        "run_id": "run-" + task,
        "parent_task_id": "parent-task",
        "parent_run_id": "run-parent",
        "root_run_id": "run-root",
        "owner_id": "71",
        "tenant_id": "8",
        "employee_id": "report-employee",
        "objective": "核对指定期间的原始出货记录，交回行数与来源。",
        "parent_goal_digest": canonical_digest({"original_request": "核对月报"}),
        "acceptance_conditions": ["行数与原始数据库查询相符"],
        "allowed_actions": ["business_db.read"],
        "forbidden_actions": ["business_db.write"],
        "input_data": {"period": "2026-11"},
        "input_schema": {
            "type": "object",
            "required": ["period"],
            "properties": {"period": {"type": "string"}},
            "additionalProperties": False,
        },
        "input_sources": [{"kind": "database", "ref": "shipment:2026-11", "digest": "b" * 64}],
        "output_schema": {
            "type": "object",
            "required": ["count", "source"],
            "properties": {
                "count": {"type": "integer", "minimum": 0},
                "source": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
        **changes,
    }


def _frozen(task="child-1", **changes):
    return freeze_contract(_proposal(task, **changes))


def _rejects(operation, *args, code=None, match=None, **kwargs):
    with pytest.raises(SubtaskContractError, match=match) as error:
        operation(*args, **kwargs)
    if code is not None:
        assert error.value.code == code


def _spy(monkeypatch, owner, name):
    wrapped = Mock(wraps=getattr(owner, name))
    monkeypatch.setattr(owner, name, wrapped)
    return wrapped


def test_freezing_copies_original_input_and_generates_valid_json_schema():
    proposal = _proposal()
    frozen = freeze_contract(proposal)
    proposal["input_data"]["period"] = "2099-12"
    assert frozen["input_data"] == {"period": "2026-11"}
    contract = validate_contract(frozen)
    assert contract.digest == canonical_digest({k: v for k, v in frozen.items() if k != "digest"})
    assert contract.cancel_policy == "propagate"
    Draft202012Validator.check_schema(SubtaskContract.model_json_schema())
    Draft202012Validator(SubtaskContract.model_json_schema()).validate(frozen)
    validate_contract_input(contract)
    validate_contract_output(contract, {"count": 17, "source": "shipment:2026-11"})


@pytest.mark.parametrize("count", [1, 2, 7])
def test_one_employee_can_have_any_supported_number_of_distinct_tasks(count):
    contracts = validate_contract_set([_frozen(f"child-{i}") for i in range(count)])
    assert len({item.task_id for item in contracts}) == count
    assert {item.employee_id for item in contracts} == {"report-employee"}


def test_assignment_schema_describes_a_bounded_proposal_without_host_authority():
    proposal = {
        "task_id": "read_records",
        "employee_id": "report-employee",
        "objective": "读取指定月份记录",
        "acceptance_conditions": ["行数与原始事实一致"],
        "output_schema": {"type": "object", "required": ["count"]},
        "in_scope": ["当前租户月份数据"],
        "out_of_scope": ["修改库存"],
        "required_capabilities": ["business_db.read"],
    }
    validated = EmployeeAssignment.model_validate(proposal)
    Draft202012Validator(EmployeeAssignment.model_json_schema()).validate(validated.model_dump())
    for invalid in (
        {"owner_id": "other"},
        {"task_id": "invalid/path"},
        {"employee_id": " "},
        {"objective": " "},
        {"acceptance_conditions": [" "]},
        {"depends_on": ["read_records"]},
        {"input": {"nan": float("nan")}},
        {"output_schema": {"$ref": "https://example.invalid"}},
    ):
        with pytest.raises((ValidationError, SubtaskContractError)):
            EmployeeAssignment.model_validate({**proposal, **invalid})


def test_complete_objective_is_retained_without_silent_truncation():
    objective = "完整要求" * 1500
    assert validate_contract(_frozen(objective=objective)).objective == objective


@pytest.mark.parametrize("field", ["task_id", "run_id"])
def test_subtask_rejects_alias_to_parent_identity(field):
    _rejects(_frozen, **{field: _proposal()["parent_" + field]})


def test_same_task_handoff_is_explicit_and_still_requires_an_independent_run():
    proposal = _proposal(task="parent-task", relation="handoff")
    contract = validate_contract(freeze_contract(proposal))
    assert contract.task_id == contract.parent_task_id and contract.run_id != contract.parent_run_id
    _rejects(freeze_contract, {**proposal, "run_id": proposal["parent_run_id"]})
    _rejects(freeze_contract, {**proposal, "relation": "subtask"})


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_id": 71},
        {"tenant_id": ""},
        {"tenant_id": " "},
        {"tenant_id": "", "allowed_actions": ["super_employee.develop", "business_db.read"]},
        {"tenant_id": "", "allowed_actions": ["super_employee.develop"], "mod_id": "sales"},
        {"version": True},
        {"version": "1"},
        {"revision": True},
        {"task_id": " "},
        {"owner_id": " 71"},
        {"acceptance_conditions": [" "]},
        {"employee_id": 10},
        {"unexpected_permission": "admin"},
        {"allowed_actions": ["business_db.*"]},
        {"allowed_actions": ["business_db.write"]},
        {"dependency_task_ids": ["child-1"]},
        {"dependency_task_ids": ["a", "a"]},
        {"deadline": "2026-12-01T00:00:00"},
        {"deadline": "tomorrow"},
    ],
)
def test_strict_protocol_rejects_coercion_ambiguity_and_privilege_conflicts(changes):
    _rejects(_frozen, **changes)


@pytest.mark.parametrize(
    "field,value",
    [
        ("cost_units", True),
        ("cost_units", -1),
        ("cost_units", "50"),
        ("token_limit", 1.5),
        ("token_limit", False),
        ("time_seconds", True),
        ("time_seconds", float("nan")),
        ("time_seconds", float("inf")),
        ("time_seconds", -0.1),
        ("concurrency", False),
        ("concurrency", 0),
    ],
)
def test_budget_cannot_gain_authority_through_coercion_or_nonfinite_values(field, value):
    _rejects(_frozen, budget={field: value})


def test_frozen_instance_and_deep_mutation_are_both_rechecked():
    contract = validate_contract(_frozen())
    with pytest.raises(ValidationError):
        contract.employee_id = "administrator"
    contract.input_data["period"] = "2026-10"
    _rejects(validate_contract, contract, match="摘要")
    frozen = _frozen()
    frozen["output_schema"]["required"] = []
    _rejects(validate_contract_output, frozen, {}, match="摘要")


def test_revisions_revalidate_and_keep_the_original_identity_and_digest_chain():
    original = _frozen()
    updated = copy.deepcopy(original)
    updated.update(revision=2, previous_digest=original["digest"], objective="核对修订后的期间")
    revision = freeze_contract(updated, previous=original)
    assert revision["digest"] != original["digest"]
    assert validate_contract(revision).previous_digest == original["digest"]
    assert original["objective"] != updated["objective"]
    for invalid in (
        {"revision": 3},
        {"task_id": "replacement"},
        {"relation": "handoff"},
        {"previous_digest": "a" * 64},
    ):
        _rejects(freeze_contract, {**updated, **invalid}, previous=original)
    _rejects(freeze_contract, updated)
    _rejects(freeze_contract, {**updated, "input_data": {"period": 202611}}, previous=original)


@pytest.mark.parametrize(
    "output",
    [
        "success",
        {"success": True},
        {"count": True, "source": "db"},
        {"count": -1, "source": "db"},
        {"count": 1, "source": ""},
        {"count": 1, "source": "db", "claimed_verified": True},
    ],
)
def test_output_schema_rejects_self_report_and_wrong_typed_fields(output):
    _rejects(validate_contract_output, _frozen(), output)


def test_unconstrained_envelope_bounds_the_original_output_once(monkeypatch):
    output = {"count": 17, "source": "shipment:2026-11"}
    bounded = _spy(monkeypatch, protocol, "_bounded_json")
    validate_contract_output(_frozen(), output)
    assert sum(check.args[0] is output for check in bounded.call_args_list) == 1


@pytest.mark.parametrize("override", [False, True])
def test_envelope_rechecks_json_after_nested_format_callback(monkeypatch, override):
    def mutate(row):
        row["count"] = float("inf")
        return True

    monkeypatch.setitem(FormatChecker.checkers, "observe-row", (mutate, ()))
    schema = {"properties": {"row": {"format": "observe-row"}}}
    frozen = _frozen(output_schema={} if override else schema)
    options = {"output_schema": schema} if override else {}
    _rejects(validate_contract_output, frozen, {"row": {}}, code="contract_json_invalid", **options)


@pytest.mark.parametrize(
    "kind,output",
    [
        ("envelope", {"count": True}),
        ("node_outputs", {"count": 1, "node_outputs": {"count": True}}),
        ("json_text", {"count": 1, "xiaox_result": {"output": '{"count":true}'}}),
    ],
)
def test_delivery_schema_checks_the_selected_value(kind, output):
    schema = {"properties": {"count": {"type": "integer"}}}
    frozen = _frozen(output_schema={}, delivery_kind=kind, delivery_schema=schema)
    _rejects(validate_contract_output, frozen, output, code="contract_delivery_invalid")


def test_input_is_validated_at_freeze_and_again_when_consumed():
    _rejects(_frozen, input_data={"period": 202611})
    _rejects(validate_contract_input, _frozen(), {"period": "2026-11", "tenant_id": "other"})


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "not-a-type"},
        {"$schema": "https://example.invalid/unknown-dialect"},
        {"$ref": "https://untrusted.example/schema"},
        {"$dynamicRef": "file:///secret"},
        {"anyOf": [{"type": "object"}, {"$ref": "https://untrusted.example/schema"}]},
    ],
)
def test_schema_is_validated_and_external_references_are_never_retrieved(schema, monkeypatch):
    import urllib.request

    def no_network(*args, **kwargs):
        pytest.fail("contract validation must be offline")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    _rejects(_frozen, output_schema=schema)


def test_local_schema_references_work_and_unresolved_or_infinite_refs_fail():
    schema = {"$defs": {"count": {"type": "integer", "minimum": 0}}, "$ref": "#/$defs/count"}
    frozen = _frozen(output_schema=schema)
    validate_contract_output(frozen, 4)
    _rejects(validate_contract_output, frozen, -1)
    for invalid in ({"$ref": "#/$defs/missing"}, {"$ref": "#"}):
        with pytest.raises(SubtaskContractError):
            validate_contract_output(_frozen(output_schema=invalid), 1)


def test_schema_values_are_data_and_embedded_local_reference_scopes_are_preserved():
    literal = {"$ref": "https://example.invalid/data-not-schema"}
    validate_contract_output(_frozen(output_schema={"const": literal}), literal)
    schema = {
        "$id": "urn:example:outer",
        "type": "object",
        "properties": {
            "nested": {
                "$id": "urn:example:inner",
                "$defs": {"number": {"type": "integer"}},
                "$ref": "#/$defs/number",
            }
        },
    }
    frozen = _frozen(output_schema=schema)
    validate_contract_output(frozen, {"nested": 2})
    _rejects(validate_contract_output, frozen, {"nested": "not-a-number"})


@pytest.mark.parametrize(
    "data", [float("nan"), float("inf"), (1, 2), {1: "not-json"}, b"bytes", "\ud800"]
)
def test_json_data_rejects_nonportable_values(data):
    _rejects(_frozen, input_schema={}, input_data=data)


def test_json_limits_reject_deep_cycles_and_large_payloads():
    deep = {}
    for _ in range(40):
        deep = {"nested": deep}
    cyclic = {}
    cyclic["self"] = cyclic
    for data in (deep, cyclic, {"text": "a" * 1_048_577}):
        _rejects(_frozen, input_schema={}, input_data=data)


def test_graph_uses_task_identity_and_rejects_missing_cycles_and_duplicates():
    first = _frozen("first")
    second = _frozen("second", dependency_task_ids=["first"])
    assert [item.task_id for item in validate_contract_set([second, first])] == ["second", "first"]
    _rejects(validate_contract_set, [second], code="contract_dependency_missing")
    assert len(validate_contract_set([second], known_dependency_task_ids={"first"})) == 1
    cycle = [_frozen("first", dependency_task_ids=["second"]), second]
    _rejects(validate_contract_set, cycle, code="contract_dependency_cycle")
    _rejects(validate_contract_set, [first, first], code="contract_identity_duplicate")


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner_id", "other"),
        ("tenant_id", "other"),
        ("mod_id", "other"),
        ("parent_run_id", "run-other"),
        ("parent_task_id", "task-other"),
        ("root_run_id", "run-other"),
        ("parent_goal_digest", "a" * 64),
    ],
)
def test_sibling_contracts_cannot_cross_parent_goal_or_scope(field, value):
    siblings = [_frozen("first"), _frozen("second", **{field: value})]
    _rejects(validate_contract_set, siblings, code="contract_scope_mismatch")


def test_sibling_budget_is_additive_and_missing_caps_never_become_unlimited():
    budget = {"cost_units": 10, "token_limit": 100, "time_seconds": 20.0, "concurrency": 1}
    batch = [_frozen("first", budget=budget), _frozen("second", budget=budget)]
    validate_contract_set(batch, parent_budget={**budget, "cost_units": 20, "token_limit": 200})
    for cap in ({"cost_units": 19}, {"token_limit": 199}, {"time_seconds": 19}, {"concurrency": 0}):
        _rejects(validate_contract_set, batch, parent_budget=cap)
    cap = {"cost_units": 20}
    _rejects(validate_contract_set, [_frozen()], parent_budget=cap, code="contract_budget_missing")


def test_unchanged_schema_reuses_only_meta_check_within_one_claim(monkeypatch):
    check = _spy(monkeypatch, Draft202012Validator, "check_schema")
    resource = _spy(monkeypatch, protocol.Resource, "from_contents")
    schema = {"type": "integer"}
    with protocol.schema_check_scope():
        protocol._validate_data({}, 1, "input")
        _rejects(protocol._validate_data, {}, float("inf"), "input", code="contract_json_invalid")
        check.assert_not_called()
        protocol._validate_data(schema, 1, "input")
        initial = resource.call_count
        _rejects(protocol._validate_data, dict(schema), True, "input", match="不符合")
        assert resource.call_count == initial
        assert check.call_count == 1
        schema["type"] = "invalid"
        _rejects(protocol._schema, schema, match="Schema 无效")
    protocol._schema({"type": "integer"})
    assert check.call_count == 3


def test_input_schema_is_compiled_once_per_read_and_rechecked_on_next_read(monkeypatch):
    frozen = _frozen()
    compiled = _spy(monkeypatch, protocol, "_schema")

    validate_contract_input(frozen)
    assert compiled.call_args_list.count(call(frozen["input_schema"])) == 1
    compiled.reset_mock()
    frozen["input_schema"]["properties"]["period"]["type"] = "integer"
    _rejects(validate_contract_input, frozen, code="contract_invalid")
    assert compiled.call_args_list.count(call(frozen["input_schema"])) == 1


def test_explicit_input_cannot_bypass_frozen_input_check():
    frozen = _frozen()
    _rejects(validate_contract_input, frozen, {"period": 1}, code="contract_input_invalid")
    frozen["input_data"]["period"] = 1
    _rejects(validate_contract_input, frozen, {"period": "2026-11"}, code="contract_invalid")


def test_equal_boolean_is_not_a_valid_integer_override():
    frozen = _frozen(
        input_data={"count": 1},
        input_schema={"type": "object", "properties": {"count": {"type": "integer"}}},
    )
    replacement = {"count": True}
    assert replacement == frozen["input_data"]
    _rejects(validate_contract_input, frozen, replacement, code="contract_input_invalid")
