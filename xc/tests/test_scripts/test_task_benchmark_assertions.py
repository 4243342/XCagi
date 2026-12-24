import pytest

from scripts.dev.task_benchmark_assertions import check_returned_records


@pytest.mark.parametrize(
    "output,accepted",
    [
        ({}, False),
        ({"data": {}}, False),
        ({"data": {"value": None}}, True),
        ({"data": None}, False),
    ],
)
def test_missing_path_is_not_an_explicit_null(output, accepted):
    execution = {
        "steps": [{"status": "completed", "tool_id": "report", "action": "read", "output": output}]
    }
    assertions = [
        {"tool_id": "report", "action": "read", "path": ["data", "value"], "equals": None}
    ]
    assert check_returned_records(execution, assertions)[0] is accepted


@pytest.mark.parametrize(
    "row,field,accepted",
    [
        ({}, None, False),
        ({"value": None}, None, True),
        ({"value": True}, 1, False),
        ({"value": 0}, False, False),
        ({"value": {"items": [True]}}, {"items": [1]}, False),
        ({"value": {"items": [1.0]}}, {"items": [1]}, True),
    ],
)
def test_record_fields_must_exist_and_preserve_boolean_type(row, field, accepted):
    execution = {
        "steps": [
            {
                "status": "completed",
                "tool_id": "report",
                "action": "read",
                "output": {"data": [row]},
            }
        ]
    }
    assertions = [{"tool_id": "report", "action": "read", "includes": [{"value": field}]}]
    assert check_returned_records(execution, assertions)[0] is accepted


@pytest.mark.parametrize(
    "amount,expected,accepted",
    [(1099, 1099, True), (100, 1099, False), (True, 1, False), (0, False, False)],
)
def test_spreadsheet_assertion_opens_file_and_checks_business_cells(
    tmp_path, monkeypatch, amount, expected, accepted
):
    from io import BytesIO

    from openpyxl import Workbook

    from app.application.agent_orchestrator.artifact_files import store_spreadsheet
    from scripts.dev.task_benchmark_assertions import check_spreadsheets

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    workbook = Workbook()
    workbook.active.title = "sales"
    workbook.active.append(["product_name", "amount"])
    workbook.active.append(["测试产品", amount])
    stream = BytesIO()
    workbook.save(stream)
    artifact = store_spreadsheet("run_test", stream.getvalue())
    assertions = [
        {
            "sheet": "sales",
            "count": 1,
            "includes": [{"product_name": "测试产品", "amount": expected}],
        }
    ]
    execution = {"run_id": "run_test", "artifacts": [artifact]}
    assert check_spreadsheets(execution, assertions)[0] is accepted
    assert (
        check_spreadsheets(
            execution, [{"sheet": "sales", "cells": {"A2": "测试产品", "B2": expected}}]
        )[0]
        is accepted
    )
    assert check_spreadsheets(execution, [{"sheet": "sales", "cells": {"C99": 1099}}])[0] is False
    assert check_spreadsheets({"run_id": "run_test", "artifacts": []}, assertions)[0] is False
    child_artifact = store_spreadsheet("run_child", stream.getvalue())
    nested = {"run_id": "run_parent", "artifacts": [child_artifact]}
    assert check_spreadsheets(nested, assertions)[0] is accepted


@pytest.mark.parametrize(
    "records, status, expected",
    [
        ([], "completed", False),
        ([{"customer_name": "错误客户"}], "completed", False),
        ([{"customer_name": "星光贸易"}], "failed", False),
        ([{"customer_name": "星光贸易"}, {"customer_name": "额外客户"}], "completed", False),
        ([{"customer_name": "星光贸易"}], "completed", True),
    ],
)
def test_lookup_requires_actual_completed_tool_output(records, status, expected):
    receipt = {
        "steps": [
            {
                "tool_id": "customers",
                "action": "query",
                "status": status,
                "output": {"success": True, "data": records},
            }
        ]
    }
    assertion = {
        "tool_id": "customers",
        "action": "query",
        "count": 1,
        "includes": [{"customer_name": "星光贸易"}],
    }
    assert check_returned_records(receipt, [assertion])[0] is expected


@pytest.mark.parametrize(
    "value,expected,accepted",
    [
        (0, 2, False),
        (None, 2, False),
        (True, 2, False),
        (2, 2, True),
        ({"counts": [True]}, {"counts": [1]}, False),
        ({"counts": [1.0]}, {"counts": [1]}, True),
    ],
)
def test_report_metrics_must_match_seeded_values(value, expected, accepted):
    execution = {
        "steps": [
            {
                "tool_id": "reports",
                "action": "dashboard",
                "status": "completed",
                "output": {"data": {"product_count": value}},
            }
        ]
    }
    assertions = [
        {
            "tool_id": "reports",
            "action": "dashboard",
            "path": ["data", "product_count"],
            "equals": expected,
        }
    ]
    assert check_returned_records(execution, assertions)[0] is accepted
