import hashlib
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.application.reviewed_excel_template import clean_workbook, inspect_workbook
from app.fastapi_routes import reviewed_excel_template as routes
from app.infrastructure.auth.dependencies import get_logged_in_user
from tests.fixtures.elt_template.sources.generate import large_quotation, sample
from tests.test_application.test_reviewed_excel_boundaries import synthetic_document_answer


def _shared_setup_case_0(monkeypatch, case_value_1, case_value_2):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import classify_semantic_workbook

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", case_value_2)
    wb = Workbook()
    ws = wb.active
    ws.title = case_value_1
    return LlmAssistResult, classify_semantic_workbook, wb, ws


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch):
    """All workbook/provider fixtures are synthetic; never contact the live market."""
    import socket

    def refused(*_args, **_kwargs):
        raise AssertionError("Excel unit test attempted external network access")

    original_connect = socket.socket.connect

    def connect(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            refused()
        return original_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(autouse=True)
def _legacy_transport_budget(monkeypatch):
    """Pin this suite's historical 2000-cell/384KB multi-batch scenarios.

    These synthetic workbooks are sized for pause/resume/namespacing mechanics;
    pack-size tuning is covered by test_reviewed_excel_budget.py.
    """
    from app.application import (
        reviewed_excel_budget,
        reviewed_excel_evidence,
        reviewed_excel_grouping,
        reviewed_excel_plan,
    )

    for module in (
        reviewed_excel_evidence,
        reviewed_excel_budget,
        reviewed_excel_plan,
        reviewed_excel_grouping,
    ):
        monkeypatch.setattr(module, "MAX_MODEL_CELLS", 2000, raising=False)
    monkeypatch.setattr(reviewed_excel_budget, "MAX_REQUEST_BYTES", 384_000, raising=False)
    for module in (
        reviewed_excel_evidence,
        reviewed_excel_grouping,
    ):
        monkeypatch.setattr(module, "MAX_MODEL_TEXT_BYTES", 384_000, raising=False)


def input_digest(messages):
    return hashlib.sha256(
        json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def test_invalid_shared_string_is_a_file_error_in_all_intake_routes(review_store):
    from zipfile import ZIP_DEFLATED, ZipFile

    from app.application.elt.errors import ReviewedExcelError

    original = sample()
    damaged = BytesIO()
    with ZipFile(BytesIO(original)) as source, ZipFile(damaged, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b't="inlineStr"><is><t>', b't="s"><v>99</v><is><t>', 1)
            target.writestr(item, data)
    body = damaged.getvalue()
    with pytest.raises(ReviewedExcelError, match="无法读取 XLSX"):
        inspect_workbook(body)
    for endpoint in ["preview", "archive-classify", "classify"]:
        response = review_store.client.post(
            f"/api/templates/reviewed-excel/{endpoint}",
            files={"files" if endpoint == "classify" else "file": ("synthetic.xlsx", body)},
            data={"expected_actor": "1:7", "request_key": "invalid-synthetic"},
        )
        if endpoint == "classify":
            assert response.status_code == 200
            assert response.json()["files"][0]["status"] == "unsupported"
        else:
            assert response.status_code == 400
        assert "无法读取 XLSX" in response.text
    assert inspect_workbook(original)["sha256"] == hashlib.sha256(original).hexdigest()
    with review_store.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM elt_runs WHERE target_type='template_review'")
            ).scalar_one()
            == 0
        )
        assert conn.execute(text("SELECT count(*) FROM elt_archive_assets")).scalar_one() == 0


def test_unexpected_candidate_failure_is_correlated_without_source_logging(
    review_store, monkeypatch, caplog
):
    def failed_render(*_):
        raise RuntimeError("synthetic-private-cell-and-provider-credential")

    monkeypatch.setattr(routes, "_build_candidate_previews", failed_render)
    response = review_store.client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", sample())},
        data={"expected_actor": "1:7"},
    )
    assert response.status_code == 500
    assert response.json()["stage"] == "render_candidates"
    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    assert "RuntimeError" in caplog.text
    assert "synthetic-private-cell" not in caplog.text + response.text
    with review_store.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM elt_runs WHERE target_type='template_review'")
            ).scalar_one()
            == 0
        )


def test_clean_formula_workbook_without_calculation_properties():
    wb = Workbook()
    wb.active["A1"] = 12
    wb.active["B1"] = "=A1*2"
    wb.calculation = None  # calcPr is optional in a valid XLSX workbook.
    output = BytesIO()
    wb.save(output)
    wb.close()
    source = output.getvalue()
    info = inspect_workbook(source)
    cleaned = clean_workbook(source, info["sha256"], [{"sheet": "Sheet", "cell": "A1"}])
    result = load_workbook(BytesIO(cleaned))
    try:
        assert result.active["A1"].value is None
        assert result.active["B1"].value == "=A1*2"
        assert result.calculation.fullCalcOnLoad is True
        assert result.calculation.forceFullCalc is True
    finally:
        result.close()


def test_clean_copy_preserves_layout_and_ambiguous_cells():
    fixture = Path(__file__).parents[1] / "fixtures" / "elt_template"
    expected = json.loads((fixture / "expected" / "quotation.json").read_text(encoding="utf-8"))
    source = (fixture / "sources" / "synthetic_quotation.xlsx").read_bytes()
    info = inspect_workbook(source)
    selected = [{"sheet": expected["sheet"], "cell": cell} for cell in expected["instance_cells"]]
    cleaned = clean_workbook(source, info["sha256"], selected)
    a, b = load_workbook(BytesIO(source)), load_workbook(BytesIO(cleaned))
    layout = info["layout"][0]
    assert layout["widths"][1] == 27 and layout["rows"][2]["height"] == 31
    assert layout["rows"][0]["cells"][0]["colspan"] == 3
    assert layout["rows"][0]["cells"][0]["bold"] is True
    ws, original = b.active, a.active
    assert ws["B2"].value is None and ws["B3"].value is None
    assert ws["A1"].value == original["A1"].value and ws["A4"].value == "模糊说明"
    assert ws["C3"].value == "=B3*2" and str(ws.merged_cells) == str(original.merged_cells)
    assert ws.column_dimensions["B"].width == 27 and ws.row_dimensions[3].height == 31
    assert ws["B3"].number_format == "0.00" and ws.print_area == original.print_area
    assert ws["A1"].font.bold is True
    assert ws.print_options.horizontalCentered and original["B3"].value == 42
    with pytest.raises(ValueError):
        clean_workbook(source, info["sha256"], [{"sheet": "报价", "cell": "C3"}])
    with pytest.raises(ValueError):
        clean_workbook(source, "wrong", selected)


def test_archived_document_rebuild_is_byte_stable_across_save_times(monkeypatch):
    from datetime import datetime, timezone
    from zipfile import ZipFile

    from app.application.reviewed_excel_template import derive_document_workbook

    original = sample()
    fragments = [{"sheet": "报价", "range": "A1:C4"}]
    clock = [datetime(2026, 10, 29, 1, 2, 4)]
    observed = []

    class SaveClock:
        @staticmethod
        def now(tz=None):
            return clock[0].replace(tzinfo=tz)

    def zip_time(*args):
        observed.append(clock[0])
        return clock[0].timetuple()

    monkeypatch.setattr(
        "openpyxl.writer.excel.datetime", SimpleNamespace(datetime=SaveClock, timezone=timezone)
    )
    monkeypatch.setattr("zipfile.time", SimpleNamespace(localtime=zip_time, time=lambda: 0))
    first = derive_document_workbook(original, fragments)
    clock[0] = datetime(2030, 12, 31, 23, 58, 58)
    second = derive_document_workbook(original, fragments)
    assert len(set(observed)) == 2
    assert first == second
    with ZipFile(BytesIO(second)) as archived:
        assert all(item.date_time == (1980, 1, 1, 0, 0, 0) for item in archived.infolist())


def test_dates_hidden_sheets_print_and_formula_cache_are_explicit():
    from datetime import datetime
    from zipfile import ZIP_DEFLATED, ZipFile

    wb = Workbook()
    ws = wb.active
    ws.title = "报价"
    ws.merge_cells("A1:B1")
    ws["A1"] = "固定说明"
    ws["A2"] = datetime(2026, 10, 28)
    ws["A2"].number_format = "yyyy-mm-dd"
    ws["B2"] = 42
    ws["C2"] = "=B2*2"
    ws.column_dimensions["B"].width = 25
    ws.row_dimensions[2].height = 29
    ws.print_area = "A1:C2"
    ws.print_options.horizontalCentered = True
    ws.page_setup.orientation = "landscape"
    hidden = wb.create_sheet("固定规则")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "不可删除的条款"
    wb.calculation.fullCalcOnLoad = False
    raw = BytesIO()
    wb.save(raw)
    wb.close()
    # openpyxl does not calculate formulas: create a realistic source cache.
    original = BytesIO()
    with (
        ZipFile(BytesIO(raw.getvalue())) as source_zip,
        ZipFile(original, "w", ZIP_DEFLATED) as target_zip,
    ):
        for item in source_zip.infolist():
            data = source_zip.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<f>B2*2</f><v></v>", b"<f>B2*2</f><v>84</v>")
            target_zip.writestr(item, data)
    source = original.getvalue()
    assert load_workbook(BytesIO(source), data_only=True).active["C2"].value == 84
    info = inspect_workbook(source)
    result = clean_workbook(source, info["sha256"], [{"sheet": "报价", "cell": "B2"}])
    unchanged = load_workbook(BytesIO(source), data_only=False)
    cleaned = load_workbook(BytesIO(result), data_only=False)
    out = cleaned["报价"]
    assert unchanged["报价"]["B2"].value == 42 and out["B2"].value is None
    assert out["A2"].value == datetime(2026, 10, 28) and out["A2"].number_format == "yyyy-mm-dd"
    assert out["C2"].value == "=B2*2" and str(out.merged_cells) == "A1:B1"
    assert out.column_dimensions["B"].width == 25 and out.row_dimensions[2].height == 29
    assert out.print_area == unchanged["报价"].print_area and out.print_options.horizontalCentered
    assert out.page_setup.orientation == "landscape"
    assert (
        cleaned["固定规则"].sheet_state == "hidden"
        and cleaned["固定规则"]["A1"].value == "不可删除的条款"
    )
    assert load_workbook(BytesIO(source), data_only=True).active["C2"].value == 84
    assert load_workbook(BytesIO(result), data_only=True).active["C2"].value is None
    assert cleaned.calculation.fullCalcOnLoad is True


def test_template_platform_uses_account_provider_once_and_never_retries(monkeypatch, caplog):
    import asyncio

    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_template import make_proposals, refine_proposal

    monkeypatch.setenv("FHD_ELT_LLM", "on")
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    provider = SessionMarketProvider(7, "synthetic-market", timeout_seconds=1)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: provider,
    )
    calls = []

    async def fake(self, messages, **kwargs):
        calls.append(kwargs)
        response = (
            {"clear": [], "reason": "synthetic audit"}
            if messages[0]["content"].startswith("Independently audit")
            else {"candidates": [{"clear": [], "reason": "synthetic"} for _ in range(3)]}
        )
        return {
            "model": "account-default",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(response)},
                }
            ],
        }

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    review = inspect_workbook(sample())
    proposal = refine_proposal(
        review, make_proposals(review)["version"], "synthetic feedback", owner_id=7, initial=True
    )
    assert proposal["model"]["status"] == "returned" and len(proposal["candidates"]) == 3
    assert len(calls) == 2 and calls[0]["temperature"] == 0.0
    assert proposal["model"]["input_summary"]["provider"] == "platform"

    async def fail(*args, **kwargs):
        calls.append("failed")
        raise RuntimeError("synthetic-private-provider-credential")

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fail)
    with pytest.raises(ValueError):
        refine_proposal(
            review,
            make_proposals(review)["version"],
            "synthetic feedback",
            owner_id=7,
            initial=True,
        )
    assert calls.count("failed") == 1 and "synthetic-private-provider-credential" not in caplog.text

    async def slow(*args, **kwargs):
        calls.append("timeout")
        await asyncio.sleep(1)

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", slow)
    monkeypatch.setattr(
        "app.application.reviewed_excel_budget.template_timeout_seconds", lambda: 0.01
    )
    with pytest.raises(ValueError):
        refine_proposal(
            review,
            make_proposals(review)["version"],
            "synthetic feedback",
            owner_id=7,
            initial=True,
        )
    assert calls.count("timeout") == 1


def test_streamed_tokens_keep_the_template_call_alive_but_heartbeats_do_not():
    from app.domain.shared_services.conversation.modstore_adapter import ModstorePlatformAdapter

    contents = (
        '{"choices": [{"delta": {"reasoning_content": "synthetic"}}]}',
        '{"choices": [{"delta": {"content": "{}"}}]}',
        '{"content": "tail"}',
        '{"choices": [{"delta": {"tool_calls": [{"id": "synthetic"}]}}]}',
    )
    keepalives = (
        '{"status": "processing"}',
        '{"state": "accepted"}',
        '{"type": "heartbeat"}',
        '{"event": "ping"}',
        '{"ping": 1}',
        "{}",
        "",
    )
    seen, pieces = [], []
    for data in keepalives + contents + keepalives:
        ModstorePlatformAdapter._absorb_stream_payload(None, data, lambda: seen.append(1), pieces)
    assert len(seen) == 4 and pieces == ["{}", "tail"]


def test_audited_body_reports_each_chunk_while_it_is_archived():
    import asyncio

    import httpx

    from app.application.market_llm.completions import _buffer_audited_async_body
    from app.application.market_llm.protocols import ChatInput

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in (b'data: {"status": "processing"}\n\n', b'data: {"content": "{}"}\n\n'):
                yield part

    seen = []
    request = ChatInput(
        messages=[],
        extra={
            "_reviewed_excel_audit_response": object(),
            "_processing_status": lambda: seen.append(1),
        },
    )
    response = httpx.Response(200, stream=Chunks())

    async def run():
        await _buffer_audited_async_body(request, response)
        return [line async for line in response.aiter_lines()]

    lines = asyncio.run(run())
    assert len(seen) == 2
    assert response.content.endswith(b'{"content": "{}"}\n\n')
    assert 'data: {"content": "{}"}' in lines


def test_template_platform_keeps_the_same_call_while_status_arrives(monkeypatch):
    import asyncio
    import json

    from app.application.reviewed_excel_template import make_proposals, refine_proposal

    calls = []

    class _Provider:
        is_configured = True

        async def chat_completion(self, *args, **kwargs):
            calls.append("once")
            kwargs["_processing_status"]()
            await asyncio.sleep(0.08)
            response = (
                {"clear": [], "reason": "synthetic audit"}
                if args[0][0]["content"].startswith("Independently audit")
                else {"candidates": [{"clear": [], "reason": "synthetic"} for _ in range(3)]}
            )
            return {
                "model": "account-default",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(response)},
                    }
                ],
            }

    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda timeout_seconds: _Provider(),
    )
    monkeypatch.setattr(
        "app.application.reviewed_excel_budget.template_timeout_seconds", lambda: 0.04
    )
    from app.application.reviewed_excel_template import inspect_workbook

    review = inspect_workbook(sample())
    proposal = refine_proposal(
        review, make_proposals(review)["version"], "synthetic feedback", owner_id=7, initial=True
    )
    assert calls == ["once", "once"]
    assert proposal["model"]["status"] == "returned"


def test_template_preview_requires_permission_without_extra_consent(monkeypatch, review_store):
    from unittest.mock import Mock

    send = Mock(side_effect=synthetic_candidate_result)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", send)
    client = review_store.client
    url = "/api/templates/reviewed-excel/preview"
    files = {"file": ("synthetic.xlsx", sample())}
    data = {"expected_actor": "1:7"}
    review_store.actor["manage"] = False
    assert client.post(url, files=files, data=data).status_code == 403
    send.assert_not_called()
    review_store.actor["manage"] = True
    response = client.post(url, files=files, data=data)
    assert response.status_code == 200, response.text
    assert send.call_count == 2
    assert response.json()["proposal"]["model"]["status"] == "returned"


def test_platform_fenced_three_plans_and_strict_nested_contract(monkeypatch):
    import json

    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_template import make_proposals, refine_proposal

    for name, value in {
        "FHD_TEMPLATE_LLM_PROVIDER": "mimo",
        "FHD_TEMPLATE_MIMO_BASE_URL": "https://token-plan-cn.xiaomimimo.com/v1",
        "FHD_TEMPLATE_MIMO_MODEL": "mimo-v2.6-flash",
        "MIMO_API_KEY": "synthetic-placeholder",
        "FHD_ELT_LLM": "on",
    }.items():
        monkeypatch.setenv(name, value)
    responses = []
    seen = []

    async def fake(self, messages, **kwargs):
        seen.append(messages)
        if messages[0]["content"].startswith("Independently audit"):
            return {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"clear": [], "reason": "synthetic audit"}'},
                    }
                ]
            }
        return {"choices": [{"finish_reason": "stop", "message": {"content": responses.pop(0)}}]}

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: SessionMarketProvider(7, "synthetic-market", timeout_seconds=1),
    )
    review = inspect_workbook(sample())
    version = make_proposals(review)["version"]
    plans = [
        {"clear": [], "reason": "保留"},
        {"clear": [{"sheet": "报价", "cell": "B2"}], "reason": "清除客户"},
        {
            "clear": [{"sheet": "报价", "cell": "B2"}, {"sheet": "报价", "cell": "B3"}],
            "reason": "清除实例",
        },
    ]
    responses.append("```json\n" + json.dumps({"candidates": plans}, ensure_ascii=False) + "\n```")
    output = refine_proposal(review, version, "生成候选", owner_id=7, initial=True)
    assert [p["clear"] for p in output["candidates"]] == [p["clear"] for p in plans]
    sent = json.loads(seen[0][1]["content"])
    assert sent["output_schema"]["properties"]["candidates"]["minItems"] == 3
    assert (
        sent["output_schema"]["properties"]["candidates"]["items"]["additionalProperties"] is False
    )
    assert "independent plans" in seen[0][0]["content"]

    wrong_operation = [
        {
            "sheet": "报价",
            "range": "B2:B3",
            "action": "clear",
            "reason": "示例",
            "equivalent": False,
        }
    ] * 3
    invalid = [
        {"candidates": wrong_operation},
        {"candidates": [{"reason": "缺清除列表"}, *plans[1:]]},
        {"candidates": [{**plans[0], "extra": True}, *plans[1:]]},
        {"candidates": plans, "extra": True},
        {
            "candidates": [
                {
                    "clear": [{"sheet": "报价", "cell": "B2", "action": "clear"}],
                    "reason": "多余属性",
                },
                *plans[1:],
            ]
        },
    ]
    from app.application.elt.errors import ModelAnswerRejected
    from app.application.reviewed_excel_audit import REPAIR_ROUNDS

    for item in invalid:
        # A rejected answer is shown back with its reason; it never becomes a local plan.
        responses.append(json.dumps(item, ensure_ascii=False))
        responses.append(json.dumps({"candidates": plans}, ensure_ascii=False))
        seen.clear()
        repaired = refine_proposal(review, version, "生成候选", owner_id=7, initial=True)
        assert [p["clear"] for p in repaired["candidates"]] == [p["clear"] for p in plans]
        assert len(seen) == 3 and seen[1][-2]["role"] == "assistant"
        assert "未通过校验" in seen[1][-1]["content"] and not responses
    responses.extend(json.dumps(invalid[0], ensure_ascii=False) for _ in range(REPAIR_ROUNDS + 1))
    with pytest.raises(ModelAnswerRejected):
        refine_proposal(review, version, "生成候选", owner_id=7, initial=True)
    assert not responses
    responses.append(
        json.dumps(
            {
                "candidates": [
                    {"clear": [{"sheet": "报价", "cell": "C3"}], "reason": "公式"},
                    *plans[1:],
                ]
            },
            ensure_ascii=False,
        )
    )
    dropped = refine_proposal(review, version, "生成候选", owner_id=7, initial=True)
    assert dropped["candidates"][0]["clear"] == []
    assert dropped["candidates"][1]["clear"] == plans[1]["clear"]


@pytest.fixture
def review_store(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from app.application.elt import service_uploads
    from app.db import session as db_session
    from app.db.elt_bootstrap import ensure_sqlite_elt_bootstrap
    from app.domain.shared_services.document_templates import crud
    from app.fastapi_routes.reviewed_excel import archive as archive_routes
    from app.fastapi_routes.template_api import router as product_template_router
    from app.infrastructure.templates import tenant_scope as template_scope

    engine = create_engine(
        f"sqlite:///{tmp_path / 'templates.db'}", connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE templates (id INTEGER PRIMARY KEY, template_key TEXT, template_name TEXT, template_type TEXT, original_file_path TEXT, analyzed_data TEXT, editable_config TEXT, zone_config TEXT, merged_cells_config TEXT, style_config TEXT, business_rules TEXT, is_active INTEGER, tenant_id INTEGER)"
            )
        )
        conn.execute(
            text("CREATE TABLE template_usage_log (template_id INTEGER, action TEXT, result TEXT)")
        )
    ensure_sqlite_elt_bootstrap(engine=engine, swallow_errors=False)
    monkeypatch.setattr(db_session, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(crud, "_ensure_template_tables_ready", lambda: None)
    monkeypatch.setattr(template_scope, "ensure_templates_tenant_column", lambda: None)
    monkeypatch.setattr(service_uploads, "get_app_data_dir", lambda: str(tmp_path))
    monkeypatch.setattr(routes, "get_app_data_dir", lambda: str(tmp_path))
    monkeypatch.setattr(archive_routes, "get_app_data_dir", lambda: str(tmp_path))

    from app.application import reviewed_excel_review_store

    monkeypatch.setattr(reviewed_excel_review_store, "get_app_data_dir", lambda: str(tmp_path))
    from app.application.elt import archive_store
    from app.utils.path_io import path_utils

    archive_root = tmp_path / "business-archive"
    archive_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(path_utils, "get_desktop_state_dir", lambda: str(tmp_path))
    monkeypatch.setattr(path_utils, "get_business_archive_dir", lambda **_: str(archive_root))
    monkeypatch.setattr(archive_store, "get_business_archive_dir", lambda **_: str(archive_root))
    monkeypatch.setattr(archive_store, "default_archive_root", lambda: archive_root)
    monkeypatch.setattr(archive_routes, "default_archive_root", lambda: archive_root)
    monkeypatch.setattr(reviewed_excel_review_store, "default_archive_root", lambda: archive_root)
    actor = {"id": 7, "tenant": 1, "manage": True, "read": True, "admin": True}

    from app.application import elt_login_authorization as account_sessions
    from app.application import market_account
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    def active_session(sid):
        if sid != "synthetic-session":
            return None
        return {"owner": actor["id"], "tenant": actor["tenant"]}

    def model_answer(messages, schema, *_args, **_kwargs):
        payload = json.loads(messages[1]["content"])
        if messages[0]["content"].startswith("Independently audit"):
            data = {"clear": [], "reason": "synthetic audit"}
        elif "candidates" in schema["properties"]:
            data = {"candidates": [{"clear": [], "reason": "synthetic model"} for _ in range(3)]}
        else:
            data = synthetic_document_answer(payload)
        return LlmAssistResult(
            used_llm=True, provider="platform", model="synthetic-model", data=data
        )

    monkeypatch.setattr(account_sessions, "_active_session", active_session)
    monkeypatch.setattr(
        market_account,
        "session_market_token",
        lambda sid: "synthetic-market" if active_session(sid) else "",
    )
    from app.application import reviewed_excel_template as model_service

    platform_complete = model_service._template_platform_complete
    monkeypatch.setattr(model_service, "_template_platform_complete", model_answer)

    def synthetic_models(messages, schema, *args, **kwargs):
        # Classification tests may replace that response independently of the candidate model.
        complete = (
            model_answer
            if "candidates" in schema["properties"]
            or messages[0]["content"].startswith("Independently audit")
            else model_service._template_platform_complete
        )
        return complete(messages, schema, *args, **kwargs)

    monkeypatch.setattr(model_service, "_template_llm_complete", synthetic_models)

    async def unsupported_market_lookup(*_args, **_kwargs):
        # Synthetic provider has no remote idempotency store. Unknown results stay
        # locked; recovery-specific tests explicitly supply a supported lookup.
        return None

    monkeypatch.setattr(routes, "_lookup_market_call", unsupported_market_lookup)

    def authorize(permission):
        if not actor[permission]:
            raise HTTPException(status_code=403, detail="权限已撤销")
        return SimpleNamespace(id=actor["id"], tenant_id=actor["tenant"])

    def recheck(_request, expected):
        user = authorize("manage")
        if (user.tenant_id, user.id) != expected:
            raise HTTPException(status_code=403, detail="身份已改变")

    monkeypatch.setattr(routes, "_recheck", recheck)
    monkeypatch.setattr(archive_routes, "_recheck", recheck)

    app = FastAPI()
    app.include_router(product_template_router)
    app.dependency_overrides[routes._manage] = lambda: authorize("manage")
    app.dependency_overrides[routes._read] = lambda: authorize("read")
    app.dependency_overrides[routes._archive_admin] = lambda: authorize("admin")

    def bootstrap_client(client):
        raw_post = client.post

        def post(url, *args, **kwargs):
            data = dict(kwargs.get("data") or {})
            if (
                url == "/api/templates/reviewed-excel/preview"
                and not data.get("classification_id")
                and actor["manage"]
                and client.cookies.get("session_id") == "synthetic-session"
                and data.get("expected_actor") == f"{actor['tenant']}:{actor['id']}"
            ):
                upload = (kwargs.get("files") or {}).get("file")
                if upload:
                    with monkeypatch.context() as parsing:
                        parsing.setattr(routes, "inspect_workbook", inspect_workbook)
                        classified = raw_post(
                            "/api/templates/reviewed-excel/classify",
                            files={"files": upload},
                            data={"expected_actor": data["expected_actor"]},
                        )
                        payload = classified.json()
                        records = payload.get("files", [])
                        if (
                            classified.status_code != 200
                            or not records
                            or not records[0].get("classification_id")
                        ):
                            classified = raw_post(
                                "/api/templates/reviewed-excel/classify",
                                files={"files": ("synthetic-precondition.xlsx", sample())},
                                data={"expected_actor": data["expected_actor"]},
                            )
                            records = classified.json()["files"]
                    item = records[0]
                    labels = [
                        {
                            "sheet": sheet["sheet"],
                            "range": region["range"],
                            "labels": region["labels"],
                        }
                        for sheet in item["sheets"]
                        for region in sheet["regions"]
                    ]
                    with monkeypatch.context() as parsing:
                        parsing.setattr(routes, "inspect_workbook", inspect_workbook)
                        confirmed = raw_post(
                            f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/confirm",
                            data={"version": item["version"], "labels_json": json.dumps(labels)},
                        )
                    assert confirmed.status_code == 200, confirmed.text
                    first = labels[0]
                    kwargs["data"] = {
                        **data,
                        "classification_id": item["classification_id"],
                        "classification_version": confirmed.json()["version"],
                        "region_sheet": first["sheet"],
                        "region_range": first["range"],
                    }
            return raw_post(url, *args, **kwargs)

        client.post = post
        return raw_post

    with TestClient(app) as client:
        client.cookies.set("session_id", "synthetic-session")
        raw_post = bootstrap_client(client)
        yield SimpleNamespace(
            client=client,
            actor=actor,
            engine=engine,
            root=tmp_path,
            platform_complete=platform_complete,
            raw_post=raw_post,
            bootstrap_client=bootstrap_client,
        )
    engine.dispose()


def test_classification_multiple_files_sheets_neutral_and_no_write(review_store):
    wb = Workbook()
    ws = wb.active
    ws.title = "综合"
    ws["A1"] = "报价单"
    ws["A2"] = "采购订单"
    unknown = wb.create_sheet("其他")
    unknown["A1"] = "没有识别标记"
    output = BytesIO()
    wb.save(output)
    body = output.getvalue()
    client = review_store.client
    response = client.post(
        "/api/templates/reviewed-excel/classify",
        files=[
            ("files", ("非报价名称.xlsx", body)),
            ("files", ("客户.xlsx", sample())),
            ("files", ("bad.csv", b"x")),
        ],
        data={"expected_actor": "1:7"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["files"][0]["sheets"][0]["labels"] == ["quotation", "purchase"]
    assert len(data["files"][0]["sheets"][0]["regions"]) == 1
    assert data["files"][0]["sheets"][0]["regions"][0]["labels"] == ["quotation", "purchase"]
    assert data["files"][0]["sheets"][0]["evidence"][0]["cell"] == "A1"
    assert data["files"][0]["sheets"][1]["labels"] == ["unknown"]
    assert data["files"][1]["sheets"][0]["labels"] == ["unknown"]
    assert data["files"][2]["status"] == "unsupported"
    assert "不表示语义完整理解" in data["scope"]
    with review_store.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM elt_runs WHERE target_type='template_classification'")
            ).scalar_one()
            == 2
        )
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 0


def test_production_archive_slices_keep_thirteen_rows_without_business_import(
    review_store, monkeypatch
):
    wb = Workbook()
    ws = wb.active
    ws.title = "生产单"
    for row in [
        ["生产单"],
        ["工艺"],
        ["工序", "说明"],
        ["切割", "合成说明"],
        ["焊接", "合成说明"],
        ["原料"],
        ["材料", "数量"],
        ["合成钢材", 3],
        ["合成板材", 4],
        ["检验说明"],
        ["项目", "要求"],
        ["外观", "合成规范"],
        ["尺寸", "合成公差"],
    ]:
        ws.append(row)
    output = BytesIO()
    wb.save(output)
    body = output.getvalue()
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO elt_archive_quotas (tenant_id, limit_bytes, reserved_bytes) VALUES (1, 1000000, 0)"
            )
        )
    client = review_store.client
    receipt = client.post(
        "/api/templates/reviewed-excel/archive-classify",
        data={"expected_actor": "1:7", "request_key": "production-thirteen-rows"},
        files={"file": ("生产单.xlsx", body)},
    )
    assert receipt.status_code == 200, receipt.text
    item = receipt.json()
    regions = item["sheets"][0]["regions"]
    assert [(r["range"], r["labels"]) for r in regions] == [
        ("A1:B5", ["production", "process"]),
        ("A6:B9", ["material"]),
        ("A10:B13", ["inspection"]),
    ]
    assert item["model_status"] == "not_called" and not item["confirmed"]
    labels = [{"sheet": "生产单", "range": r["range"], "labels": r["labels"]} for r in regions]
    confirmed = client.post(
        f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/confirm",
        data={"version": item["version"], "labels_json": json.dumps(labels)},
    ).json()
    assert confirmed["confirmed"]
    for index, region in enumerate(regions):
        result = client.post(
            "/api/templates/reviewed-excel/preview",
            data={
                "expected_actor": "1:7",
                "classification_id": item["classification_id"],
                "classification_version": confirmed["version"],
                "region_sheet": "生产单",
                "region_range": region["range"],
            },
            files={"file": ("生产单.xlsx", body)},
        )
        assert result.status_code == 200, result.text
        review = result.json()
        assert len(review["proposal"]["candidates"]) == 3
        saved = client.post(
            "/api/templates/reviewed-excel/save",
            data={
                "review_id": review["review_id"],
                "proposal_version": review["proposal"]["version"],
                "candidate_id": "model_initial_1",
                "selections": "[]",
                "name": f"生产片段{index}",
                "publish_to_tenant": "true",
            },
        )
        assert saved.status_code == 200, saved.text
    original = client.get(
        f"/api/templates/reviewed-excel/archive-versions/{item['archive_version_id']}/download"
    )
    assert original.status_code == 200 and original.content == body
    with review_store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 3
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM elt_runs WHERE target_type NOT IN ('template_classification', 'template_review')"
                )
            ).scalar_one()
            == 0
        )


def test_production_words_require_title_structure_and_do_not_cut_merges():
    from app.application.reviewed_excel_classification import classify_review_workbook

    wb = Workbook()
    ws = wb.active
    for row in [
        ["字段", "正文"],
        ["生产单", "正文偶然提词"],
        ["工艺", "原料"],
        ["检验说明", "正文描述"],
    ]:
        ws.append(row)
    output = BytesIO()
    wb.save(output)
    result = classify_review_workbook(inspect_workbook(output.getvalue()))[0]
    assert result["labels"] == ["unknown"] and len(result["regions"]) == 1
    ws.delete_rows(1, ws.max_row)
    for row in [
        ["工艺"],
        ["工序", "要求"],
        ["焊接", "共享合并值"],
        ["合成工序", "规范"],
        ["原料"],
        ["材料", "数量"],
        ["合成材料", 1],
    ]:
        ws.append(row)
    ws.merge_cells("B3:B6")
    output = BytesIO()
    wb.save(output)
    result = classify_review_workbook(inspect_workbook(output.getvalue()))[0]
    assert len(result["regions"]) == 1
    assert result["regions"][0]["merged_ranges"] == ["B3:B6"]


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("combine", [False, True])
def test_initial_rule_continuation_requires_explicit_selection_and_replays_state(
    review_store, monkeypatch, archived, combine
):
    wb = Workbook()
    ws = wb.active
    ws.title = "工艺"
    for row in [["工艺说明"], ["工序", "要求"], ["焊接", "合成规范"], ["复核", "合成记录"]] * 2:
        ws.append(row)
    output = BytesIO()
    wb.save(output)
    body = output.getvalue()
    client = review_store.client
    upload = {"file": ("工艺.xlsx", body)}
    request = {"expected_actor": "1:7", "request_key": "initial-continuation"}
    if archived:
        with review_store.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO elt_archive_quotas (tenant_id, limit_bytes, reserved_bytes) VALUES (1, 1000000, 0)"
                )
            )
        response = client.post(
            "/api/templates/reviewed-excel/archive-classify", data=request, files=upload
        )
        assert response.status_code == 200, response.text
        item = response.json()
        replay = client.post(
            "/api/templates/reviewed-excel/archive-classify", data=request, files=upload
        )
        assert replay.status_code == 200 and replay.json() == item
    else:
        response = client.post(
            "/api/templates/reviewed-excel/classify",
            data=request,
            files={"files": ("工艺.xlsx", body)},
        )
        assert response.status_code == 200, response.text
        item = response.json()["files"][0]
    assert not item["confirmed"] and item["model_status"] == "not_called"
    regions = item["sheets"][0]["regions"]
    assert [r["range"] for r in regions] == ["A1:B4", "A5:B8"]
    assert regions[1]["continuation_context"]["parent_range"] == "A1:B4"
    links = item["fragment_links"]["items"]
    assert len(links) == 1 and links[0]["repeated_header_observed"] and not links[0]["selected"]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    history = client.get(url).json()
    assert (
        len(history["versions"]) == 1
        and history["versions"][-1]["fragment_links"] == item["fragment_links"]
    )
    labels = [{"sheet": "工艺", "range": r["range"], "labels": r["labels"]} for r in regions]
    edge = [{key: links[0][key] for key in ["sheet", "first", "second"]}] if combine else []
    response = client.post(
        url + "/confirm",
        data={
            "version": item["version"],
            "labels_json": json.dumps(labels),
            "links_json": json.dumps(edge),
            "independent_confirmed": "true",
        },
    )
    assert response.status_code == 200, response.text
    confirmed = response.json()
    assert confirmed["confirmed"] and len(confirmed["logical_documents"]) == int(combine)
    assert confirmed["fragment_links"]["items"][0]["selected"] is combine
    if archived:
        replay = client.post(
            "/api/templates/reviewed-excel/archive-classify", data=request, files=upload
        )
        assert replay.status_code == 200, replay.text
        for key in [
            "version",
            "sheets",
            "confirmed",
            "fragment_links",
            "logical_documents",
            "partition_pending",
            "confirmed_document_count",
            "document_count_status",
        ]:
            assert replay.json()[key] == confirmed[key]
        assert replay.json()["independent_confirmed"] is True
        recovered = client.post(
            f"/api/templates/reviewed-excel/archive-versions/{item['archive_version_id']}/classify",
            data={"expected_actor": "1:7"},
        )
        assert recovered.status_code == 200 and recovered.json() == replay.json()
        original = client.get(
            f"/api/templates/reviewed-excel/archive-versions/{item['archive_version_id']}/download"
        )
        assert original.status_code == 200 and original.content == body
        with review_store.engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM elt_archive_assets")).scalar_one() == 1
            assert conn.execute(text("SELECT count(*) FROM elt_archive_versions")).scalar_one() == 1
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM elt_runs WHERE target_type='template_classification'"
                    )
                ).scalar_one()
                == 1
            )
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        data={
            "expected_actor": "1:7",
            "classification_id": item["classification_id"],
            "classification_version": confirmed["version"],
            "region_sheet": "工艺",
            "region_range": "A1:B4",
        },
        files=upload,
    )
    assert preview.status_code == 200, preview.text
    value = preview.json()
    assert len(value["selected_region"]["fragments"]) == (2 if combine else 1)
    candidate = client.get(
        f"/api/templates/reviewed-excel/reviews/{value['review_id']}/versions/{value['proposal']['version']}/candidates/model_initial_1/download"
    )
    assert candidate.status_code == 200, candidate.text
    sheet = load_workbook(BytesIO(candidate.content))["工艺"]
    assert sheet["B4"].value == "合成记录"
    assert sheet["B8"].value == ("合成记录" if combine else None)


def test_initial_rule_continuation_identity_conflict_cannot_be_selected(review_store):
    wb = Workbook()
    ws = wb.active
    for number in ["PO-1", "PO-2"]:
        for row in [["工艺说明"], ["工序", "要求"], ["订单号", number], ["合成工序", "规范"]]:
            ws.append(row)
    output = BytesIO()
    wb.save(output)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("工艺.xlsx", output.getvalue())},
    ).json()["files"][0]
    link = item["fragment_links"]["items"][0]
    assert link["status"] == "identity_conflict" and not link["selected"]
    labels = [
        {"sheet": s["sheet"], "range": r["range"], "labels": r["labels"]}
        for s in item["sheets"]
        for r in s["regions"]
    ]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    response = client.post(
        url + "/confirm",
        data={
            "version": item["version"],
            "labels_json": json.dumps(labels),
            "links_json": json.dumps([{key: link[key] for key in ["sheet", "first", "second"]}]),
        },
    )
    assert response.status_code == 400 and "身份冲突" in response.text
    assert len(client.get(url).json()["versions"]) == 1


@pytest.mark.parametrize("initial_label", ["template", "unknown"])
@pytest.mark.parametrize("archived", [False, True])
def test_manual_split_requires_new_version_second_confirmation_and_scoped_access(
    review_store, initial_label, archived
):
    wb = Workbook()
    ws = wb.active
    ws.title = "原稿"
    for row in [["合成凭证"], ["品名", "数量"], ["甲", 1], ["乙", 2], ["丙", 3], ["丁", 4]] * 2:
        ws.append(row)
    output = BytesIO()
    wb.save(output)
    body = output.getvalue()
    client = review_store.client
    if archived:
        with review_store.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO elt_archive_quotas (tenant_id, limit_bytes, reserved_bytes) VALUES (1, 1000000, 0)"
                )
            )
        item = client.post(
            "/api/templates/reviewed-excel/archive-classify",
            data={"expected_actor": "1:7", "request_key": "manual-split-recovery"},
            files={"file": ("原稿.xlsx", body)},
        ).json()
    else:
        item = client.post(
            "/api/templates/reviewed-excel/classify",
            data={"expected_actor": "1:7"},
            files={"files": ("原稿.xlsx", body)},
        ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    labels = [
        {"sheet": "原稿", "original_range": "A1:B12", "range": area, "labels": [initial_label]}
        for area in ["A1:B6", "A7:B12"]
    ]
    data = {
        "version": item["version"],
        "labels_json": json.dumps(labels),
        "links_json": "[]",
        "independent_confirmed": "true",
    }
    review_store.actor["id"] = 8
    assert client.post(url + "/confirm", data=data).status_code == 404
    review_store.actor.update(id=7, tenant=2)
    assert client.post(url + "/confirm", data=data).status_code == 404
    review_store.actor["tenant"] = 1
    response = client.post(url + "/confirm", data=data)
    assert response.status_code == 200, response.text
    split = response.json()
    assert not split["confirmed"] and split["partition_pending"]
    assert "再次确认" in split["message"] and split["logical_documents"] == []
    assert split["confirmed_document_count"] is None
    if archived:
        replay = client.post(
            "/api/templates/reviewed-excel/archive-classify",
            data={"expected_actor": "1:7", "request_key": "manual-split-recovery"},
            files={"file": ("原稿.xlsx", body)},
        )
        assert replay.status_code == 200, replay.text
        for key in [
            "version",
            "sheets",
            "confirmed",
            "partition_pending",
            "fragment_links",
            "logical_documents",
        ]:
            assert replay.json()[key] == split[key]
        assert replay.json()["independent_confirmed"] is False
    assert all(
        "original_range" not in region and "modified" not in region
        for region in split["sheets"][0]["regions"]
    )
    assert client.post(url + "/confirm", data=data).status_code == 409
    preview_data = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": split["version"],
        "region_sheet": "原稿",
        "region_range": "A1:B6",
    }
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview",
            data=preview_data,
            files={"file": ("原稿.xlsx", body)},
        ).status_code
        == 409
    )
    if initial_label == "unknown":
        assert split["fragment_links"]["items"] == []
        corrections = [
            {"sheet": "原稿", "range": r["range"], "labels": ["template"]}
            for r in split["sheets"][0]["regions"]
        ]
        corrected = client.post(
            url + "/confirm",
            data={"version": split["version"], "labels_json": json.dumps(corrections)},
        )
        assert corrected.status_code == 200, corrected.text
        split = corrected.json()
        assert split["partition_pending"] and not split["confirmed"]
        preview_data["classification_version"] = split["version"]
    candidates = split["fragment_links"]["items"]
    assert (
        len(candidates) == 1
        and candidates[0]["repeated_header_observed"]
        and not candidates[0]["selected"]
    )
    selected = [{key: candidates[0][key] for key in ["sheet", "first", "second"]}]
    labels = [
        {"sheet": "原稿", "range": region["range"], "labels": region["labels"]}
        for region in split["sheets"][0]["regions"]
    ]
    confirmed = client.post(
        url + "/confirm",
        data={
            "version": split["version"],
            "labels_json": json.dumps(labels),
            "links_json": json.dumps(selected),
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    value = confirmed.json()
    assert (
        value["confirmed"]
        and not value["partition_pending"]
        and len(value["logical_documents"]) == 1
    )
    result = client.post(
        "/api/templates/reviewed-excel/preview",
        data={**preview_data, "classification_version": value["version"]},
        files={"file": ("原稿.xlsx", body)},
    )
    assert result.status_code == 200, result.text
    assert len(result.json()["selected_region"]["fragments"]) == 2


@pytest.mark.parametrize(
    "areas,merge,reason",
    [
        (["A1:B5", "A7:B12"], False, "完整覆盖"),
        (["A1:B7", "A7:B12"], False, "重叠"),
        (["A1:C6", "A7:B12"], False, "越界"),
        (["A1:A12", "B1:B12"], True, "合并单元格"),
    ],
)
def test_manual_split_rejects_missing_cells_overlaps_bounds_and_merges(
    review_store, areas, merge, reason
):
    wb = Workbook()
    ws = wb.active
    for row in range(1, 13):
        ws.append([f"合成{row}", row])
    if merge:
        ws.merge_cells("A1:B1")
    output = BytesIO()
    wb.save(output)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("原稿.xlsx", output.getvalue())},
    ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    labels = [
        {"sheet": "Sheet", "original_range": "A1:B12", "range": area, "labels": ["template"]}
        for area in areas
    ]
    result = client.post(
        url + "/confirm", data={"version": item["version"], "labels_json": json.dumps(labels)}
    )
    assert result.status_code == 400 and reason in result.text
    assert len(client.get(url).json()["versions"]) == 1


def test_manual_split_checks_overlap_with_other_original_regions():
    from copy import deepcopy

    from app.application.reviewed_excel_classification import (
        apply_classification_corrections,
        classify_review_workbook,
    )

    wb = Workbook()
    ws = wb.active
    for row in [
        ["报价单"],
        ["品名", "数量"],
        ["甲", 1],
        ["乙", 2],
        ["采购订单"],
        ["品名", "数量"],
        ["丙", 3],
        ["丁", 4],
    ]:
        ws.append(row)
    output = BytesIO()
    wb.save(output)
    review = inspect_workbook(output.getvalue())
    latest = {"sheets": classify_review_workbook(review)}
    labels = [
        {"sheet": "Sheet", "original_range": "A1:B4", "range": area, "labels": ["quotation"]}
        for area in ["A1:B2", "A3:B4"]
    ]
    with pytest.raises(ValueError, match="重叠"):
        apply_classification_corrections(
            review,
            deepcopy(latest),
            labels
            + [
                {
                    "sheet": "Sheet",
                    "range": "A4:B8",
                    "original_range": "A5:B8",
                    "labels": ["purchase"],
                }
            ],
        )
    labels[1]["range"] = "A3:B5"
    with pytest.raises(ValueError, match="原区域内"):
        apply_classification_corrections(
            review,
            deepcopy(latest),
            labels
            + [
                {
                    "sheet": "Sheet",
                    "range": "A6:B8",
                    "original_range": "A5:B8",
                    "labels": ["purchase"],
                }
            ],
        )


def test_existing_large_classification_can_confirm_without_expanding_regions(review_store):
    wb = Workbook()
    ws = wb.active
    for _ in range(201):
        for row in [["报价单"], ["品名", "数量"], ["合成商品", 1]]:
            ws.append(row)
    output = BytesIO()
    wb.save(output)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("既有多单.xlsx", output.getvalue())},
    ).json()["files"][0]
    regions = item["sheets"][0]["regions"]
    assert len(regions) == 201
    labels = [
        {"sheet": "Sheet", "range": region["range"], "labels": region["labels"]}
        for region in regions
    ]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/confirm"
    response = client.post(
        url, data={"version": item["version"], "labels_json": json.dumps(labels)}
    )
    assert response.status_code == 200 and response.json()["confirmed"]
    expanded = [
        {"sheet": "Sheet", "original_range": "A1:B3", "range": area, "labels": ["quotation"]}
        for area in ["A1:B1", "A2:B3"]
    ] + labels[1:]
    rejected = client.post(
        url, data={"version": response.json()["version"], "labels_json": json.dumps(expanded)}
    )
    assert rejected.status_code == 400 and "最多201" in rejected.text


def test_archive_classification_receipt_survives_expired_temporary_upload(review_store):
    from datetime import UTC, datetime, timedelta

    from app.db.models.elt import EltRun
    from app.infrastructure.tenant_scope import tenant_scope

    client = review_store.client
    body = sample()
    data = {"expected_actor": "1:7", "request_key": "synthetic-request"}
    url = "/api/templates/reviewed-excel/archive-classify"
    # Unset quota now bootstraps the 10 GiB default; explicit row still fine for the receipt path.
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO elt_archive_quotas (tenant_id, limit_bytes, reserved_bytes) VALUES (1, 1000000, 0)"
            )
        )
    response = client.post(url, data=data, files={"file": ("sample.xlsx", body)})
    assert response.status_code == 200, response.text
    receipt = response.json()
    blocked = client.post(
        f"/api/templates/reviewed-excel/archive-assets/{receipt['asset_id']}/state",
        data={"expected_actor": "1:7", "state": "trashed"},
    )
    assert blocked.status_code == 409 and "依赖" in blocked.json()["detail"]
    assert receipt["sha256"] == hashlib.sha256(body).hexdigest()
    again = client.post(url, data=data, files={"file": ("sample.xlsx", body)})
    assert (
        again.status_code == 200
        and again.json()["classification_id"] == receipt["classification_id"]
    )
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE elt_uploads SET expires_at=:expiry WHERE id=(SELECT upload_id FROM elt_runs WHERE id=:id)"
            ),
            {
                "expiry": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                "id": receipt["classification_id"],
            },
        )
    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        assert routes._source(db, db.get(EltRun, receipt["classification_id"]), 1, 7) == body
    source_url = (
        f"/api/templates/reviewed-excel/classifications/{receipt['classification_id']}/source"
    )
    restored = client.get(source_url)
    assert restored.status_code == 200 and restored.content == body
    assert restored.headers["cache-control"] == "no-store"
    review_store.actor["tenant"] = 2
    assert (
        client.get(
            f"/api/templates/reviewed-excel/classifications/{receipt['classification_id']}"
        ).status_code
        == 404
    )
    assert client.get(source_url).status_code == 404
    review_store.actor["tenant"] = 1
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in receipt["sheets"]
        for region in sheet["regions"]
    ]
    confirm = client.post(
        f"/api/templates/reviewed-excel/classifications/{receipt['classification_id']}/confirm",
        data={"version": receipt["version"], "labels_json": json.dumps(labels)},
    )
    assert confirm.status_code == 200, confirm.text
    region = confirm.json()["sheets"][0]["regions"][0]
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        data={
            "expected_actor": "1:7",
            "classification_id": receipt["classification_id"],
            "classification_version": confirm.json()["version"],
            "region_sheet": "报价",
            "region_range": region["range"],
        },
        files={"file": ("sample.xlsx", body)},
    )
    assert preview.status_code == 200, preview.text
    result = preview.json()
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE elt_uploads SET expires_at=:expiry WHERE id=(SELECT upload_id FROM elt_runs WHERE id=:id)"
            ),
            {
                "expiry": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                "id": result["review_id"],
            },
        )
    candidate = result["proposal"]["candidates"][0]
    recovered = client.get(
        f"/api/templates/reviewed-excel/reviews/{result['review_id']}/versions/{result['proposal']['version']}/candidates/{candidate['id']}/download"
    )
    assert recovered.status_code == 200, recovered.text
    assert load_workbook(BytesIO(recovered.content))["报价"]["C3"].value == "=B3*2"


def test_archive_quota_requires_admin_and_never_drops_below_reserved(review_store):
    client = review_store.client
    url = "/api/templates/reviewed-excel/archive-quota"
    review_store.actor["admin"] = False
    assert client.get(url).status_code == 403
    assert client.post(url, data={"expected_actor": "1:7", "limit_bytes": 1000}).status_code == 403
    review_store.actor["admin"] = True
    unset = client.get(url).json()
    assert unset["configured"] is False
    assert unset["using_default"] is True
    assert unset["limit_bytes"] == 10 * 1024 * 1024 * 1024
    assert unset["reserved_bytes"] == 0
    assert (
        client.post(url, data={"expected_actor": "1:7", "limit_bytes": 1000000}).status_code == 200
    )
    body = sample()
    item = client.post(
        "/api/templates/reviewed-excel/archive-classify",
        data={"expected_actor": "1:7", "request_key": "quota-test"},
        files={"file": ("synthetic.xlsx", body)},
    )
    assert item.status_code == 200
    used = client.get(url).json()["reserved_bytes"]
    assert used == len(body)
    assert (
        client.post(url, data={"expected_actor": "1:7", "limit_bytes": used - 1}).status_code == 409
    )


def test_archive_recover_complete_pending_and_reversible_trash(review_store):
    from app.application.elt.archive_store import create_original
    from app.db.models.elt_archive import EltArchiveQuota, EltArchiveVersion
    from app.infrastructure.tenant_scope import tenant_scope

    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        db.add(EltArchiveQuota(tenant_id=1, limit_bytes=1000000, reserved_bytes=0))
        db.commit()
        item = create_original(
            db,
            owner=7,
            name="sample.xlsx",
            body=sample(),
            root=review_store.root / "business-archive",
            request_key="recover-test",
        )
        asset_id, version_id = item.asset_id, item.id
        db.get(EltArchiveVersion, version_id).status = "pending"
        db.commit()
    client = review_store.client
    state_url = f"/api/templates/reviewed-excel/archive-assets/{asset_id}/state"
    assert (
        client.post(state_url, data={"expected_actor": "1:7", "state": "trashed"}).status_code
        == 409
    )

    assert (
        client.post(
            f"/api/templates/reviewed-excel/archive-versions/{version_id}/recover",
            data={"expected_actor": "1:7"},
        ).status_code
        == 200
    )
    wb = Workbook()
    wb.active["A1"] = "第二个版本"
    stream = BytesIO()
    wb.save(stream)
    wb.close()
    second_bytes = stream.getvalue()
    version_url = f"/api/templates/reviewed-excel/archive-assets/{asset_id}/versions"
    second = client.post(
        version_url,
        data={"expected_actor": "1:7", "request_key": "second-version"},
        files={"file": ("new.xlsx", second_bytes)},
    )
    assert second.status_code == 200, second.text
    assert second.json()["version"] == 2
    repeated = client.post(
        version_url,
        data={"expected_actor": "1:7", "request_key": "second-version"},
        files={"file": ("new.xlsx", second_bytes)},
    )
    assert (
        repeated.status_code == 200 and repeated.json()["version_id"] == second.json()["version_id"]
    )
    assert (
        client.get(
            f"/api/templates/reviewed-excel/archive-versions/{second.json()['version_id']}/download"
        ).content
        == second_bytes
    )
    review_store.actor["tenant"] = 2
    assert (
        client.get(
            f"/api/templates/reviewed-excel/archive-versions/{second.json()['version_id']}/download"
        ).status_code
        == 404
    )
    review_store.actor["tenant"] = 1
    assert (
        client.post(state_url, data={"expected_actor": "1:7", "state": "trashed"}).json()["state"]
        == "trashed"
    )
    assert (
        client.get("/api/templates/reviewed-excel/archive-assets").json()["assets"][0]["state"]
        == "trashed"
    )
    assert (
        client.post(state_url, data={"expected_actor": "1:7", "state": "active"}).json()["state"]
        == "active"
    )
    classify_url = (
        f"/api/templates/reviewed-excel/archive-versions/{second.json()['version_id']}/classify"
    )
    classified = client.post(classify_url, data={"expected_actor": "1:7"})
    assert classified.status_code == 200, classified.text
    assert classified.json()["sha256"] == hashlib.sha256(second_bytes).hexdigest()
    assert (
        client.post(classify_url, data={"expected_actor": "1:7"}).json()["classification_id"]
        == classified.json()["classification_id"]
    )
    assert (
        client.post(state_url, data={"expected_actor": "1:7", "state": "trashed"}).status_code
        == 409
    )


def test_archive_classify_and_withdraw_do_not_both_succeed(review_store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.application.elt.archive_store import create_original
    from app.db.models.elt_archive import EltArchiveQuota
    from app.infrastructure.tenant_scope import tenant_scope

    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        db.add(EltArchiveQuota(tenant_id=1, limit_bytes=1000000, reserved_bytes=0))
        db.commit()
        item = create_original(
            db,
            owner=7,
            name="sample.xlsx",
            body=sample(),
            root=review_store.root / "business-archive",
            request_key="race-test",
        )
        asset_id, version_id = item.asset_id, item.id
    barrier = Barrier(2)

    def submit(path, data):
        barrier.wait()
        return review_store.client.post(path, data=data).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        classify = pool.submit(
            submit,
            f"/api/templates/reviewed-excel/archive-versions/{version_id}/classify",
            {"expected_actor": "1:7"},
        )
        withdraw = pool.submit(
            submit,
            f"/api/templates/reviewed-excel/archive-assets/{asset_id}/state",
            {"expected_actor": "1:7", "state": "trashed"},
        )
        statuses = (classify.result(), withdraw.result())
    assert statuses in {(200, 409), (400, 200), (409, 200)}, statuses


def test_classification_mixed_regions_and_embedded_attachment_are_conservative(review_store):
    from zipfile import ZIP_DEFLATED, ZipFile

    wb = Workbook()
    ws = wb.active
    ws.title = "综合"
    ws["A1"] = "报价单"
    ws["A2"] = "日期"
    ws["B2"] = "报价内容"
    ws["A6"] = "采购订单"
    ws["B7"] = "采购内容"
    ws["A11"] = "考勤表"
    ws["B12"] = "考勤内容"
    ws["A14"] = "共享图例"
    wb.create_sheet("未知")["A1"] = "无法判断"
    out = BytesIO()
    wb.save(out)
    body = out.getvalue()
    merged = Workbook()
    ms = merged.active
    ms.title = "边界"
    ms["A1"] = "报价单"
    ms["A6"] = "采购订单"
    ms.merge_cells("B4:B7")
    ms["B4"] = "跨区身份"
    shared = BytesIO()
    merged.save(shared)
    embedded = BytesIO()
    with ZipFile(BytesIO(body)) as source, ZipFile(embedded, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            target.writestr(item, source.read(item.filename))
        target.writestr("xl/embeddings/object1.bin", b"synthetic never executed")
    response = review_store.client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files=[
            ("files", ("mixed.xlsx", body)),
            ("files", ("embedded.xlsx", embedded.getvalue())),
            ("files", ("merged.xlsx", shared.getvalue())),
        ],
    )
    assert response.status_code == 200
    records = response.json()["files"]
    regions = records[0]["sheets"][0]["regions"]
    assert [r["labels"] for r in regions] == [["quotation"], ["purchase"], ["attendance"]]
    assert [r["range"] for r in regions] == ["A1:B5", "A6:B10", "A11:B14"]
    assert all(r["needs_confirmation"] and "未分析" in r["dependency_status"] for r in regions)
    assert regions[0]["header_cells"] == [{"cell": "A2", "value": "日期"}]
    assert all(any(c["cell"] == "A14" for c in r["possible_shared_context"]) for r in regions)
    assert records[0]["sheets"][1]["regions"][0]["labels"] == ["unknown"]
    assert records[1]["status"] == "unsupported" and "未读取或执行" in records[1]["message"]
    blocked = records[2]["sheets"][0]["regions"]
    assert len(blocked) == 1 and blocked[0]["labels"] == ["quotation", "purchase"]
    assert blocked[0]["merged_ranges"] == ["B4:B7"] and blocked[0]["needs_confirmation"]


def test_semantic_classification_persists_versions_and_links_source(review_store, monkeypatch):
    import json
    from datetime import UTC, datetime, timedelta

    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")

    wb = Workbook()
    ws = wb.active
    ws.title = "混合"
    ws["A1"] = "报价单"
    ws["A2"] = "产品名称"
    ws["B3"] = "样例"
    ws["E1"] = "采购订单"
    ws["E2"] = "供应商"
    ws["G4"] = "样例"
    ws["A5"] = "共享图例"
    wb.create_sheet("未知")["A1"] = "未分类"
    output = BytesIO()
    wb.save(output)
    body = output.getvalue()
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("mixed.xlsx", body)},
    ).json()["files"][0]
    cid, version = item["classification_id"], item["version"]
    url = f"/api/templates/reviewed-excel/classifications/{cid}"
    sent = []
    sent_messages = []
    regions = [
        {
            "sheet": "混合",
            "range": "A1:C4",
            "labels": ["quotation"],
            "evidence": [{"sheet": "混合", "cell": "A1"}],
            "dependencies": [{"sheet": "混合", "cell": "A5"}],
            "reason": "报价",
        },
        {
            "sheet": "混合",
            "range": "D1:G4",
            "labels": ["purchase"],
            "evidence": [{"sheet": "混合", "cell": "E1"}],
            "dependencies": [{"sheet": "混合", "cell": "A5"}],
            "reason": "采购",
        },
    ]

    def fake(messages, schema, max_tokens, **_model_kwargs):
        sent.append(json.loads(messages[1]["content"]))
        sent_messages.append(messages)
        return LlmAssistResult(used_llm=True, data={"regions": regions})

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    response = client.post(url + "/analyze", data={"version": version, "sample_authorized": "true"})
    assert response.status_code == 200, response.text
    analyzed = response.json()
    assert analyzed["model_status"] == "returned" and len(analyzed["sheets"][0]["regions"]) == 3
    assert analyzed["sheets"][0]["regions"][2]["range"] == "A5:G5"
    assert analyzed["sheets"][0]["regions"][2]["labels"] == ["unknown"]
    assert analyzed["sheets"][0]["regions"][0]["dependencies"] == [{"sheet": "混合", "cell": "A5"}]
    assert analyzed["fragment_links"]["items"][0]["status"] == "candidate"
    assert analyzed["sheets"][1]["regions"][0]["labels"] == ["unknown"]
    assert analyzed["coverage"][0]["unassigned"] == ["A5"]
    assert analyzed["input_summaries"][0]["input_sha256"] == input_digest(sent_messages[0])
    assert analyzed["input_summaries"][0]["source_sha256"] == hashlib.sha256(body).hexdigest()
    assert "input_messages" not in json.dumps(client.get(url).json(), ensure_ascii=False)
    with review_store.engine.connect() as conn:
        persisted = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": cid}
        ).scalar_one()
    assert '"input_messages"' not in persisted
    assert all(len(c["value"]) <= 160 for c in sent[0]["cells"])
    corrected = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in analyzed["sheets"]
        for region in sheet["regions"]
    ]
    overlap = [dict(entry) for entry in corrected]
    overlap[0] = {**overlap[0], "original_range": "A1:C4", "range": "A1:E4"}
    assert (
        client.post(
            url + "/confirm",
            data={"version": analyzed["version"], "labels_json": json.dumps(overlap)},
        ).status_code
        == 400
    )
    corrected[0] = {**corrected[0], "original_range": "A1:C4", "range": "A1:B4"}
    corrected[0]["labels"] = ["quotation", "template"]
    confirmed = client.post(
        url + "/confirm",
        data={"version": analyzed["version"], "labels_json": json.dumps(corrected)},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["fragment_links"]["items"] == []
    assert (
        client.post(
            url + "/confirm",
            data={"version": analyzed["version"], "labels_json": json.dumps(corrected)},
        ).status_code
        == 409
    )
    history = client.get(url).json()
    assert len(history["versions"]) == 3 and history["versions"][-1]["sheets"][0]["regions"][0][
        "labels"
    ] == ["quotation", "template"]
    assert history["versions"][-1]["sheets"][0]["regions"][0]["range"] == "A1:B4"
    assert history["versions"][-1]["sheets"][0]["regions"][0]["label_source"] == "user"
    assert history["versions"][-1]["sheets"][0]["regions"][0]["range_source"] == "user"
    assert history["versions"][-1]["coverage"][1]["model_unassigned"] == ["A1"]
    assert (
        client.get("/api/templates/reviewed-excel/classifications").json()["files"][0]["latest"][
            "confirmed"
        ]
        is True
    )
    from app.application.elt.errors import EltConflict
    from app.application.elt.service import EltService
    from app.infrastructure.tenant_scope import tenant_scope

    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        with pytest.raises(EltConflict):
            EltService().execute(
                db, run_id=cid, owner_user_id=7, confirmed=True, valid_rows_only=False
            )
    preview_data = {
        "expected_actor": "1:7",
        "classification_id": cid,
        "classification_version": confirmed.json()["version"],
        "region_sheet": "混合",
        "region_range": "A1:B4",
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        data=preview_data,
        files={"file": ("mixed.xlsx", body)},
    )
    assert preview.status_code == 400 and "依赖外部" in preview.json()["detail"]
    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        history_ids = [item["id"] for item in EltService().list_runs(db, owner_user_id=7)]
        assert cid not in history_ids
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview",
            data=preview_data,
            files={"file": ("other.xlsx", sample())},
        ).status_code
        == 409
    )
    review_store.actor["tenant"] = 2
    assert client.get(url).status_code == 404
    review_store.actor["tenant"] = 1
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE elt_uploads SET expires_at=:expiry WHERE id=(SELECT upload_id FROM elt_runs WHERE id=:id)"
            ),
            {"expiry": (datetime.now(UTC) - timedelta(days=1)).isoformat(), "id": cid},
        )
    assert (
        client.post(
            url + "/analyze",
            data={"version": confirmed.json()["version"], "sample_authorized": "true"},
        ).status_code
        == 410
    )
    assert len(client.get(url).json()["versions"]) == 3


def test_semantic_classification_rejects_unsafe_model_regions(monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import classify_semantic_workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "报价"
    ws["A1"] = "报价单"
    ws.merge_cells("B2:C2")
    ws["B2"] = "跨列身份"
    ws["D4"] = "图例"
    out = BytesIO()
    wb.save(out)
    review = inspect_workbook(out.getvalue())
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "unsupported-vendor")
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *args, **kwargs: LlmAssistResult(),
    )
    with pytest.raises(ValueError):
        classify_semantic_workbook(review)
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    valid = {
        "sheet": "报价",
        "range": "A1:D4",
        "labels": ["quotation"],
        "evidence": [{"sheet": "报价", "cell": "A1"}],
        "dependencies": [],
        "reason": "报价",
    }
    # Merge-cutting ranges are accepted with merge_cut_flattened_on_export (export flattens).
    flatten_ok = [{**valid, "range": "A1:B4"}]
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *a, **k: LlmAssistResult(used_llm=True, data={"regions": flatten_ok}),
    )
    flattened = classify_semantic_workbook(review)
    assert flattened["regions"][0]["merge_cut_flattened_on_export"] is True

    invalid = [
        [{**valid, "range": "A1:E4"}],
        [valid, valid],
        [{**valid, "evidence": [{"sheet": "报价", "cell": "Z99"}]}],
        [{**valid, "extra": True}],
    ]
    for regions in invalid:
        monkeypatch.setattr(
            "app.application.reviewed_excel_template._template_platform_complete",
            lambda *a, regions=regions, **k: LlmAssistResult(
                used_llm=True, data={"regions": regions}
            ),
        )
        with pytest.raises(ValueError):
            classify_semantic_workbook(review)

    # Freestyle labels are coerced to unknown so analyze can keep geometry.
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *a, **k: LlmAssistResult(
            used_llm=True, data={"regions": [{**valid, "labels": ["customer_products"]}]}
        ),
    )
    coerced = classify_semantic_workbook(review)
    assert coerced["regions"][0]["labels"] == ["unknown"]


def test_semantic_classification_uses_bounded_fenced_model_output(monkeypatch):
    import json

    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_template import classify_semantic_workbook

    for name, value in {
        "FHD_TEMPLATE_LLM_PROVIDER": "mimo",
        "FHD_TEMPLATE_MIMO_BASE_URL": "https://token-plan-cn.xiaomimimo.com/v1",
        "FHD_TEMPLATE_MIMO_MODEL": "mimo-v2.6-flash",
        "MIMO_API_KEY": "synthetic-placeholder",
        "FHD_ELT_LLM": "on",
    }.items():
        monkeypatch.setenv(name, value)
    wb = Workbook()
    ws = wb.active
    ws.title = "报价"
    ws["A1"] = "报价单"
    ws["A2"] = "合成长文本" * 40
    for row in range(3, 130):
        ws.cell(row, 1, f"合成数据{row}")
    out = BytesIO()
    wb.save(out)
    review = inspect_workbook(out.getvalue())
    seen = []

    async def fake(self, messages, **kwargs):
        seen.append(json.loads(messages[1]["content"]))
        data = {
            "physical_regions": [
                {
                    "sheet": "报价",
                    "range": "A1:A5",
                    "labels": ["quotation"],
                    "evidence": [{"sheet": "报价", "cell": "A1"}],
                    "dependencies": [],
                    "reason": "报价标题",
                }
            ],
            "logical_documents": [],
            "layout_references": [],
        }
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": "```json\n" + json.dumps(data, ensure_ascii=False) + "\n```"
                    },
                }
            ]
        }

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: SessionMarketProvider(7, "synthetic-market", timeout_seconds=1),
    )
    result = classify_semantic_workbook(review)
    assert len(seen) == 1 and len(seen[0]["cells"]) == 129
    assert (
        next(cell["value"] for cell in seen[0]["cells"] if cell["cell"] == "A2")
        == "合成长文本" * 40
    )
    assert result["coverage"][0]["total"] == 129 and not result["coverage"][0]["unread"]
    assert not result["coverage"][0]["value_truncated"]
    assert "A129" in result["coverage"][0]["unassigned"]


def test_semantic_stale_response_cannot_overwrite_confirmed_correction(review_store, monkeypatch):
    import json

    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")

    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", sample())},
    ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": ["template"]}
        for sheet in item["sheets"]
        for region in sheet["regions"]
    ]

    def fake(*args, **kwargs):
        confirmed = client.post(
            url + "/confirm", data={"version": item["version"], "labels_json": json.dumps(labels)}
        )
        assert confirmed.status_code == 200
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:C4",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "待确认",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    response = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert response.status_code == 409
    history = client.get(url).json()["versions"]
    assert len(history) == 2 and history[-1]["confirmed"] is True
    assert history[-1]["sheets"][0]["regions"][0]["labels"] == ["template"]


def test_manual_region_correction_cannot_split_merge(review_store):
    import json

    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", sample())},
    ).json()["files"][0]
    region = item["sheets"][0]["regions"][0]
    correction = [
        {
            "sheet": "报价",
            "original_range": region["range"],
            "range": "A1:B4",
            "labels": ["unknown"],
        }
    ]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    response = client.post(
        url + "/confirm", data={"version": item["version"], "labels_json": json.dumps(correction)}
    )
    assert response.status_code == 400 and "合并单元格" in response.text
    assert len(client.get(url).json()["versions"]) == 1


def test_save_replay_scope_expiry_and_history(review_store):
    from datetime import UTC, datetime, timedelta

    store = review_store
    client = store.client
    upload = {
        "file": (
            "sample.xlsx",
            sample(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    store.actor["id"] = 8
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
        ).status_code
        == 409
    )
    store.actor["id"] = 7
    response = client.post(
        "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    review_id = preview["review_id"]
    for candidate, rendered in zip(
        preview["proposal"]["candidates"], preview["proposal"]["result_previews"], strict=True
    ):
        url = f"/api/templates/reviewed-excel/reviews/{review_id}/versions/{preview['proposal']['version']}/candidates/{candidate['id']}/download"
        downloaded = client.get(url)
        assert downloaded.status_code == 200
        assert inspect_workbook(downloaded.content)["layout"] == rendered["layout"]
        workbook = load_workbook(BytesIO(downloaded.content), data_only=False)
        assert workbook.active["C3"].value == "=B3*2"
    store.actor["id"] = 8
    assert client.get(url).status_code == 404
    store.actor["id"] = 7
    data = {
        "review_id": review_id,
        "name": "合成模板",
        "proposal_version": preview["proposal"]["version"],
        "candidate_id": "model_initial_1",
        "publish_to_tenant": "true",
        "selections": '[{"sheet":"报价","cell":"B3"}]',
        "proposal_history": "forged",
    }
    history_url = f"/api/templates/reviewed-excel/reviews/{review_id}"
    before = client.get(history_url).json()
    assert (
        client.post(
            "/api/templates/reviewed-excel/save", data={**data, "publish_to_tenant": "false"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/templates/reviewed-excel/save",
            data={**data, "publish_to_tenant": "true", "private_intake": "true"},
        ).status_code
        == 400
    )
    assert before["versions"][-1]["version"] == data["proposal_version"]
    wrong = {**data, "proposal_version": "0" * 64}
    assert client.post("/api/templates/reviewed-excel/save", data=wrong).status_code == 409
    wrong = {**data, "candidate_id": "forged"}
    assert client.post("/api/templates/reviewed-excel/save", data=wrong).status_code == 409
    wrong = {**data, "selections": '[{"sheet":"报价","cell":"C3"}]'}
    assert client.post("/api/templates/reviewed-excel/save", data=wrong).status_code == 400
    store.actor["id"] = 8
    assert client.get(history_url).status_code == 404
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 404
    store.actor.update(id=7, tenant=2)
    assert client.get(history_url).status_code == 404
    store.actor.update(tenant=1, manage=False)
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 403
    store.actor.update(manage=True, read=False)
    assert client.get(history_url).status_code == 403
    store.actor["read"] = True
    with store.engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT u.storage_path, u.id FROM elt_uploads u JOIN elt_runs r ON r.upload_id=u.id WHERE r.id=:id"
            ),
            {"id": review_id},
        ).first()
        path = Path(row.storage_path)
        original = path.read_bytes()
        assert path.stat().st_mode & 0o222 == 0
        path.chmod(0o600)
        path.write_bytes(b"tampered")
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 409
    path.write_bytes(original)
    path.unlink()
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 410
    path.write_bytes(original)
    with store.engine.begin() as conn:
        conn.execute(
            text("UPDATE elt_uploads SET expires_at=:expiry WHERE id=:id"),
            {"expiry": (datetime.now(UTC) - timedelta(days=1)).isoformat(), "id": row.id},
        )
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 410
    with store.engine.begin() as conn:
        conn.execute(
            text("UPDATE elt_uploads SET expires_at=:expiry WHERE id=:id"),
            {"expiry": (datetime.now(UTC) + timedelta(days=1)).isoformat(), "id": row.id},
        )
    existing_source = store.root / "templates" / "reviewed_excel" / "1" / "preexisting.source"
    existing_source.parent.mkdir(parents=True, exist_ok=True)
    existing_source.write_bytes(b"preexisting synthetic source")
    saved = client.post("/api/templates/reviewed-excel/save", data=data)
    assert saved.status_code == 200, saved.text
    assert list(existing_source.parent.glob("*.source")) == [existing_source]
    assert existing_source.read_bytes() == b"preexisting synthetic source"
    assert client.post("/api/templates/reviewed-excel/save", data=data).json()["replayed"] is True
    assert (
        client.post(
            "/api/templates/reviewed-excel/save", data={**data, "name": "不同名称"}
        ).status_code
        == 409
    )
    receipt = client.get(history_url).json()
    assert receipt["status"] == "template_review_saved" and receipt["confirmation"]["added"] == [
        {"sheet": "报价", "cell": "B3"}
    ]
    assert "forged" not in str(receipt)
    template_id = int(saved.json()["template_id"].split(":")[1])
    download = client.get(f"/api/templates/reviewed-excel/{template_id}/download")
    assert download.status_code == 200
    workbook = load_workbook(BytesIO(download.content))
    assert workbook.active["B3"].value is None and workbook.active["C3"].value == "=B3*2"
    store.actor["id"] = 8
    assert client.get(f"/api/templates/reviewed-excel/{template_id}/download").status_code == 200
    assert client.get(history_url).status_code == 404
    store.actor["read"] = False
    assert client.get(f"/api/templates/reviewed-excel/{template_id}/download").status_code == 403
    store.actor["read"] = True
    store.actor["id"] = 7
    store.actor["tenant"] = 2
    assert client.get(f"/api/templates/reviewed-excel/{template_id}/download").status_code == 404
    with store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 1


def test_private_intake_requires_model_before_a_business_plan(
    review_store, account_session_client, monkeypatch
):
    client = review_store.client
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        files={
            "file": (
                "sample.xlsx",
                sample(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"expected_actor": "1:7"},
    ).json()
    with review_store.engine.begin() as conn:
        stored = json.loads(
            conn.execute(
                text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": preview["review_id"]}
            ).scalar_one()
        )
        stored["versions"][-1]["model"]["status"] = "not_called"
        conn.execute(
            text("UPDATE elt_runs SET draft_json=:draft WHERE id=:id"),
            {"id": preview["review_id"], "draft": json.dumps(stored)},
        )
    response = client.post(
        "/api/templates/reviewed-excel/save",
        data={
            "review_id": preview["review_id"],
            "name": "合成入库模板",
            "proposal_version": preview["proposal"]["version"],
            "candidate_id": preview["proposal"]["candidates"][0]["id"],
            "publish_to_tenant": "false",
            "private_intake": "true",
            "selections": "[]",
        },
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "model_required"
    monkeypatch.setattr(routes, "_authorize_intake", lambda *_, **_kwargs: "synthetic")
    response = client.post(
        "/api/templates/reviewed-excel/intake-preview",
        data={
            "review_id": preview["review_id"],
            "name": "synthetic",
            "proposal_version": preview["proposal"]["version"],
            "candidate_id": preview["proposal"]["candidates"][0]["id"],
            "selections": "[]",
        },
    )
    assert response.status_code == 409 and response.json()["detail"]["code"] == "model_required"
    with review_store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 0


def test_quotation_proposals_identify_table_and_identity_without_touching_rules():
    from app.application.reviewed_excel_template import make_proposals

    wb = Workbook()
    ws = wb.active
    ws.title = "报价"
    for row in [
        ["客户", "样例公司"],
        ["付款条款", "到货付款"],
        ["产品名称", "数量", "单价", "小计"],
        ["样例A", 2, 3, "=B4*C4"],
        ["合计", None, None, "=D4"],
    ]:
        ws.append(row)
    out = BytesIO()
    wb.save(out)
    review = inspect_workbook(out.getvalue())
    proposals = make_proposals(review)
    assert len(proposals["candidates"]) == 3
    assert proposals["candidates"][0]["clear"] == []
    table = {(item["sheet"], item["cell"]) for item in proposals["candidates"][1]["clear"]}
    extended = {(item["sheet"], item["cell"]) for item in proposals["candidates"][2]["clear"]}
    assert table == {("报价", "A4"), ("报价", "B4"), ("报价", "C4")}
    assert extended == table | {("报价", "B1")}
    assert ("报价", "B2") not in extended and ("报价", "D4") not in extended
    assert proposals["version"] and proposals["model"]["status"] == "not_called"


def test_model_feedback_is_versioned_and_rejects_unknown_or_protected_cells(monkeypatch):
    from app.application import reviewed_excel_template as service
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    body = sample()
    review = service.inspect_workbook(body)
    base = service.make_proposals(review)
    fake = LlmAssistResult(
        used_llm=True, data={"clear": [{"sheet": "报价", "cell": "B2"}], "reason": "测试建议"}
    )
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_llm_complete",
        lambda *args, **kwargs: fake,
    )
    revised = service.refine_proposal(review, base["version"], "清除客户", owner_id=7)
    assert revised["parent_version"] == base["version"] and revised["version"] != base["version"]
    assert revised["candidates"][2]["clear"] == [{"sheet": "报价", "cell": "B2"}]
    assert revised["model"]["status"] == "returned"
    fake.data["clear"] = [
        {"sheet": "报价", "cell": "B2"},
        {"sheet": "报价", "cell": "C3"},
        {"sheet": "报价", "cell": "A1"},
    ]
    kept = service.refine_proposal(review, base["version"], "清除公式和说明", owner_id=7)
    assert kept["model"]["status"] == "returned"
    assert kept["candidates"][2]["clear"] == [{"sheet": "报价", "cell": "B2"}]
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_llm_complete",
        lambda *args, **kwargs: LlmAssistResult(),
    )
    with pytest.raises(ValueError, match="模型未调用"):
        service.refine_proposal(review, base["version"], "清除客户", owner_id=7)


def test_feedback_endpoint_uses_session_without_extra_consent(monkeypatch, review_store):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.fastapi_routes.reviewed_excel import archive as archive_routes
    from app.fastapi_routes.template_api import router as product_template_router

    calls = []

    def stub(messages, schema=None, max_tokens=None, **_kwargs):
        calls.append(messages)
        if messages[0]["content"].startswith("Independently audit"):
            return LlmAssistResult(used_llm=True, data={"clear": [], "reason": "synthetic audit"})
        return LlmAssistResult(
            used_llm=True,
            data={
                "candidates": [
                    {"clear": [], "reason": "保留"},
                    {"clear": [{"sheet": "报价", "cell": "B2"}], "reason": "清理客户"},
                    {"clear": [{"sheet": "报价", "cell": "B3"}], "reason": "清理数量"},
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", stub)
    client = review_store.client
    source = sample()
    upload = {
        "file": (
            "sample.xlsx",
            source,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
    ).json()
    assert preview["proposal"]["model"]["status"] == "returned" and len(calls) == 2
    form = {
        "review_id": preview["review_id"],
        "parent_version": preview["proposal"]["version"],
        "feedback": "清除客户",
    }
    response = client.post("/api/templates/reviewed-excel/refine", files=upload, data=form)
    assert response.status_code == 200
    assert response.json()["proposal"]["model"]["status"] == "returned" and len(calls) == 4
    assert len(response.json()["proposal"]["result_previews"]) == 3
    summary = response.json()["proposal"]["model"]["input_summary"]
    assert summary["input_sha256"] == input_digest(calls[-2])
    assert "input_messages" not in response.json()["proposal"]["model"]
    assert response.json()["proposal"]["parent_version"] == preview["proposal"]["version"]
    history = client.get(f"/api/templates/reviewed-excel/reviews/{preview['review_id']}").json()
    assert (
        len(history["versions"]) == len(preview["versions"]) + 1
        and history["versions"][-1]["model"]["input_summary"]["input_sha256"]
        == input_digest(calls[-2])
        and "input_messages" not in history["versions"][-1]["model"]
    )
    assert client.post("/api/templates/reviewed-excel/refine", data=form).status_code == 409
    assert (
        client.post(
            "/api/templates/reviewed-excel/save",
            data={
                "review_id": preview["review_id"],
                "proposal_version": preview["proposal"]["version"],
                "candidate_id": "model_initial_1",
                "publish_to_tenant": "true",
                "selections": "[]",
                "name": "过期版本",
            },
        ).status_code
        == 409
    )


def test_initial_model_uses_current_account_without_file_consent_and_reports_coverage(
    monkeypatch, review_store
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.fastapi_routes.reviewed_excel import archive as archive_routes
    from app.fastapi_routes.template_api import router as product_template_router

    calls = []

    def stub(messages, schema=None, max_tokens=None, **kwargs):
        calls.append(messages)
        if messages[0]["content"].startswith("Independently audit"):
            return LlmAssistResult(used_llm=True, data={"clear": [], "reason": "synthetic audit"})
        assert "candidates" in schema["properties"]
        return LlmAssistResult(
            used_llm=True,
            data={
                "candidates": [
                    {"clear": [], "reason": "保留"},
                    {"clear": [{"sheet": "报价", "cell": "B2"}], "reason": "清理客户"},
                    {"clear": [{"sheet": "报价", "cell": "B3"}], "reason": "清理数量"},
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", stub)
    client = review_store.client
    source = sample()
    upload = {
        "file": (
            "sample.xlsx",
            source,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    response = client.post(
        "/api/templates/reviewed-excel/preview",
        files=upload,
        data={"model_opt_in": "true", "sample_authorized": "true", "expected_actor": "1:7"},
    )
    assert response.status_code == 200
    proposal = response.json()["proposal"]
    assert proposal["model"]["status"] == "returned" and len(proposal["candidates"]) == 3
    assert proposal["model"]["sheet_overview"][0]["rows"] == 4
    assert proposal["model"]["input_summary"]["input_sha256"] == input_digest(calls[0])
    assert "input_messages" not in proposal["model"]


def test_platform_initialization_outage_returns_failure_without_rule_candidates(
    monkeypatch, review_store
):
    from app.application.elt import llm_session_provider as sessions
    from app.application.reviewed_excel_template import _template_platform_complete

    def unavailable(**_):
        raise ImportError("synthetic-private-provider-initialization")

    monkeypatch.setenv("FHD_ELT_LLM", "on")
    monkeypatch.setattr(sessions, "current_owner_market_provider", unavailable)
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_llm_complete",
        review_store.platform_complete,
    )
    response = review_store.client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", sample())},
        data={"expected_actor": "1:7"},
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "model_configuration_error"
    assert "proposal" not in response.json() and "synthetic-private" not in response.text


def test_account_template_processing_uses_platform_and_ignores_old_consent_flags(
    monkeypatch, review_store
):
    from unittest.mock import Mock

    from app.application.reviewed_excel_template import configured_template_llm_provider

    send = Mock(side_effect=synthetic_candidate_result)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", send)
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    assert configured_template_llm_provider() == "platform"
    client = review_store.client
    source = sample()
    accepted = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", source)},
        data={
            "expected_actor": "1:7",
            "model_opt_in": "false",
            "own_file_authorized": "false",
            "sample_authorized": "false",
            "use_login_notice": "true",
        },
    )
    assert accepted.status_code == 200, accepted.text
    auth = accepted.json()["proposal"]["model"]["authorization"]
    assert (
        auth["kind"] == "account_session"
        and auth["provider"] == "platform"
        and auth["owner_user_id"] == 7
    )
    assert auth["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert send.call_count == 2
    refined = client.post(
        "/api/templates/reviewed-excel/refine",
        data={
            "review_id": accepted.json()["review_id"],
            "parent_version": accepted.json()["proposal"]["version"],
            "feedback": "synthetic feedback",
            "consent": "false",
            "own_file_authorized": "true",
            "sample_authorized": "true",
        },
    )
    assert refined.status_code == 200, refined.text
    assert (
        refined.json()["proposal"]["model"]["authorization"]["scope"]
        == "this_document_bounded_cells_and_feedback"
    )
    assert send.call_count == 4


@pytest.mark.parametrize("legacy_receipt", ["", "synthetic-incomplete-scopes"])
def test_model_routes_require_authenticated_session_even_with_legacy_consent_fields(
    review_store, monkeypatch, legacy_receipt
):
    from unittest.mock import Mock

    review_store.client.cookies.clear()
    review_store.client.cookies.set("xcagi_elt_notice", legacy_receipt)
    send = Mock(side_effect=AssertionError("unauthorized model call"))
    monkeypatch.setattr(routes, "refine_proposal", send)
    response = review_store.client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", sample())},
        data={
            "expected_actor": "1:7",
            "use_login_notice": "true",
            "model_opt_in": "true",
            "own_file_authorized": "true",
            "sample_authorized": "true",
        },
    )
    assert response.status_code == 401, response.text
    assert "proposal" not in response.json()
    rejected = review_store.client.post(
        "/api/templates/reviewed-excel/refine",
        data={
            "review_id": "synthetic",
            "parent_version": "synthetic",
            "feedback": "synthetic",
            "use_login_notice": "true",
            "consent": "true",
            "own_file_authorized": "true",
        },
    )
    assert rejected.status_code == 401
    identity = review_store.client.get("/api/templates/reviewed-excel/identity").json()
    assert identity["model_access"]["status"] == "market_login_required"
    rejected = review_store.client.post(
        "/api/templates/reviewed-excel/classifications/synthetic/analyze",
        data={"version": "synthetic", "use_login_notice": "true", "own_file_authorized": "true"},
    )
    assert rejected.status_code == 401
    send.assert_not_called()
    with review_store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM elt_runs")).scalar_one() == 0


@pytest.fixture
def account_session_client(review_store, monkeypatch):
    from app.application import elt_login_authorization as notice

    monkeypatch.setenv("XCAGI_MARKET_BASE_URL", "https://xiu-ci.com")
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "platform")
    route = {
        "base": "https://xiu-ci.com",
        "provider": "synthetic-account-provider",
        "model": "synthetic-account-model",
        "key_source": "platform",
        "config_revision": "synthetic-revision-A",
    }
    # The ordinary login session is sufficient; no separate ELT receipt is minted.
    return review_store.client, notice, route


def test_existing_session_ignores_incomplete_notice_scope_and_publication_marker(
    review_store, monkeypatch
):
    from unittest.mock import Mock

    send = Mock(side_effect=synthetic_candidate_result)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", send)
    monkeypatch.setenv("FHD_ELT_NOTICE_PUBLICATION", "{}")
    review_store.client.cookies.set("xcagi_elt_notice", "synthetic-incomplete-or-stale-receipt")
    identity = review_store.client.get("/api/templates/reviewed-excel/identity")
    assert identity.json() == {"actor": "1:7", "model_access": {"status": "available"}}
    response = review_store.client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", sample())},
        data={"expected_actor": "1:7"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["proposal"]["model"]["status"] == "returned"
    assert send.call_count == 2


@pytest.mark.parametrize("field", ["classification_id", "classification_version"])
def test_preview_requires_classification_before_model_dispatch(review_store, monkeypatch, field):
    from unittest.mock import Mock

    send = Mock(side_effect=AssertionError("raw preview must not dispatch"))
    monkeypatch.setattr(routes, "refine_proposal", send)
    data = {
        "expected_actor": "1:7",
        "classification_id": "synthetic",
        "classification_version": "synthetic",
    }
    data.pop(field)
    response = review_store.raw_post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", sample())},
        data=data,
    )
    assert response.status_code == 409, response.text
    send.assert_not_called()
    with review_store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM elt_runs")).scalar_one() == 0


@pytest.mark.parametrize("multibatch", [False, True])
def test_account_session_calls_classification_candidates_and_feedback_without_extra_consent(
    account_session_client, monkeypatch, multibatch
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    client, notice, route = account_session_client
    calls = []

    def fake(*args, **kwargs):
        assert notice.current_model_session_id(7) == "synthetic-session"
        assert notice.current_model_session_id(8) == ""
        calls.append(kwargs["owner_id"])
        payload = json.loads(args[0][1]["content"])
        if args[0][0]["content"].startswith("Independently audit"):
            data = {"clear": [], "reason": "synthetic audit"}
        elif "candidates" in args[1]["properties"]:
            data = {"candidates": [{"clear": [], "reason": "synthetic"} for _ in range(3)]}
        else:
            data = synthetic_document_answer(payload)
        if "ranges" in payload:
            data["documents"] = [
                {"ranges": [part], "reason": "synthetic separate document"}
                for part in data["documents"][0]["ranges"]
            ]
        return LlmAssistResult(
            used_llm=True,
            provider="platform",
            model=route["model"],
            data=data,
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", fake)
    source = sample()
    if multibatch:
        workbook = load_workbook(BytesIO(source))
        workbook.copy_worksheet(workbook.active).title = "第二"
        stream = BytesIO()
        workbook.save(stream)
        workbook.close()
        source = stream.getvalue()
        monkeypatch.setattr(
            routes,
            "plan_semantic_batches",
            lambda review, **_: (
                [
                    [cell for cell in review["cells"] if cell["sheet"] == sheet]
                    for sheet in review["sheets"]
                ],
                4,
            ),
        )
    classification = client.post(
        "/api/templates/reviewed-excel/archive-classify",
        files={"file": ("synthetic.xlsx", source)},
        data={"expected_actor": "1:7", "request_key": "synthetic-notice-pipeline"},
    ).json()
    path = f"/api/templates/reviewed-excel/classifications/{classification['classification_id']}"
    archived = client.get(path + "/source")
    assert archived.status_code == 200 and archived.content == source
    form = {"version": classification["version"], "auto_group": "true"}
    identity = client.get("/api/templates/reviewed-excel/identity").json()
    assert identity == {"actor": "1:7", "model_access": {"status": "available"}}
    analyzed = client.post(path + "/analyze", data=form)
    assert analyzed.status_code == 200, analyzed.text
    if multibatch:
        assert analyzed.json()["phase"] == "pending" and calls == [7]
        analyzed = client.post(path + "/analyze", data=form)
        assert analyzed.status_code == 200, analyzed.text
    analyzed = analyzed.json()
    classification_calls = 3 if multibatch else 1
    assert analyzed["model_status"] == "returned" and calls == [7] * classification_calls
    assert analyzed["model_authorization"]["kind"] == "account_session"
    assert analyzed["model_authorization"]["owner_user_id"] == 7
    assert (
        client.post(path + "/analyze", data=form).status_code == 409
        and calls == [7] * classification_calls
    )
    slices = client.get(path + f"/auto-slices/{analyzed['version']}")
    assert slices.status_code == 200, slices.text
    manifest = client.get(path + f"/auto-slices/{analyzed['version']}?manifest=true")
    assert manifest.status_code == 200, manifest.text
    assert [item["fragments"] for item in manifest.json()["slices"]] == [
        item["fragments"] for item in slices.json()["slices"]
    ]
    assert all(
        len(item["selection_id"]) == 64 and "sha256" not in item
        for item in manifest.json()["slices"]
    )
    assert slices.json()["slices"][0]["basis"] == "model_group"
    assert (
        slices.json()["slices"][0]["display_name"]
        == Path(slices.json()["slices"][0]["filename"]).stem
    )
    result = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", source)},
        data={
            "expected_actor": "1:7",
            "classification_id": classification["classification_id"],
            "classification_version": analyzed["version"],
            "auto_slice_index": "0",
        },
    )
    assert result.status_code == 200, result.text
    result = result.json()
    auth = result["proposal"]["model"]["authorization"]
    assert auth["kind"] == "account_session" and auth["owner_user_id"] == 7
    assert auth["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert auth["derived_sha256"] == result["sha256"]
    assert result["selected_region"]["classification_id"] == classification["classification_id"]
    assert result["selected_region"]["version"] == analyzed["version"]
    assert result["selected_region"]["auto_slice_index"] == 0
    assert result["selected_region"]["fragments"]
    assert "notice_version" not in auth and "login_authorization" not in result["proposal"]["model"]
    assert calls == [7] * (classification_calls + 2)
    derived_original = client.get(path + f"/auto-slices/{analyzed['version']}/0")
    assert derived_original.status_code == 200
    assert hashlib.sha256(derived_original.content).hexdigest() == result["sha256"]
    assert result["selected_region"]["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert client.get(path + "/source").content == source
    revised = client.post(
        "/api/templates/reviewed-excel/refine",
        data={
            "review_id": result["review_id"],
            "parent_version": result["proposal"]["version"],
            "feedback": "synthetic feedback",
        },
    )
    assert revised.status_code == 200, revised.text
    assert (
        revised.json()["proposal"]["model"]["authorization"]["source_sha256"]
        == hashlib.sha256(source).hexdigest()
    )
    assert calls == [7] * (classification_calls + 4)


def test_model_input_spreads_across_sheets_and_reports_uncovered(monkeypatch):
    import json

    from app.application import reviewed_excel_template as service
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    wb = Workbook()
    ws = wb.active
    ws.title = "第一页"
    for i in range(120):
        ws.append([f"记录{i}"])
    wb.create_sheet("第二页")["A1"] = "后页证据"
    out = BytesIO()
    wb.save(out)
    review = service.inspect_workbook(out.getvalue())
    initial = service.make_proposals(review)
    seen = []

    def stub(messages, schema=None, max_tokens=None, **_kwargs):
        seen.append(json.loads(messages[1]["content"]))
        return LlmAssistResult(used_llm=True, data={"clear": [], "reason": "保留"})

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", stub)
    revised = service.refine_proposal(review, initial["version"], "检查范围", owner_id=7)
    assert any(c["sheet"] == "第二页" for c in seen[0]["cells"])
    assert any(c["sheet"] == "第一页" and c["cell"] == "A120" for c in seen[0]["cells"])
    assert sum(item["uncovered"] for item in revised["model"]["sheet_overview"]) == 21
    assert revised["model"]["truncated"] is True


def test_concurrent_identical_confirmations_never_create_two_templates(review_store):
    from concurrent.futures import ThreadPoolExecutor

    client = review_store.client
    source = sample()
    upload = {
        "file": (
            "sample.xlsx",
            source,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
    ).json()
    data = {
        "review_id": preview["review_id"],
        "proposal_version": preview["proposal"]["version"],
        "candidate_id": "model_initial_1",
        "publish_to_tenant": "true",
        "selections": "[]",
        "name": "并发模板",
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: client.post("/api/templates/reviewed-excel/save", data=data), range(2)
            )
        )
    assert any(r.status_code == 200 for r in results)
    assert all(r.status_code in (200, 409) for r in results)
    with review_store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 1


def test_concurrent_feedback_keeps_first_committed_version(review_store, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app.application.reviewed_excel_template import make_proposals

    client = review_store.client
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("sample.xlsx", sample())},
        data={"expected_actor": "1:7"},
    ).json()
    entered, release = threading.Event(), threading.Event()
    calls = []

    def fake(review, parent_version, feedback, **kwargs):
        calls.append(feedback)
        entered.set()
        assert release.wait(timeout=10)
        proposal = make_proposals(review)
        proposal["model"] = {"status": "returned"}
        proposal["version"] = hashlib.sha256(feedback.encode()).hexdigest()
        proposal["parent_version"] = parent_version
        return proposal

    monkeypatch.setattr(routes, "refine_proposal", fake)
    common = {"review_id": preview["review_id"], "parent_version": preview["proposal"]["version"]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            client.post,
            "/api/templates/reviewed-excel/refine",
            data={**common, "feedback": "first"},
        )
        assert entered.wait(timeout=10)
        second = client.post(
            "/api/templates/reviewed-excel/refine", data={**common, "feedback": "second"}
        )
        release.set()
        winner = first.result(timeout=10)
    assert winner.status_code == 200, winner.text
    assert second.status_code == 409 and calls == ["first"]
    history = client.get(f"/api/templates/reviewed-excel/reviews/{preview['review_id']}").json()
    assert len(history["versions"]) == len(preview["versions"]) + 1
    assert history["versions"][-1]["version"] == winner.json()["proposal"]["version"]


def test_invalid_or_excessive_upload_is_rejected(review_store):
    client = review_store.client
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview",
            data={"expected_actor": "1:7"},
            files={"file": ("bad.xlsx", b"not an xlsx")},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview",
            data={"expected_actor": "1:7"},
            files={"file": ("bad.xlsm", sample())},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview",
            files={"file": ("big.xlsx", b"x" * (20 * 1024 * 1024 + 1))},
            data={"expected_actor": "1:7"},
        ).status_code
        == 413
    )


def test_revocation_during_model_or_before_write_never_commits(review_store, monkeypatch):
    from fastapi import HTTPException

    from app.application.elt.llm_assist_runtime import LlmAssistResult

    store = review_store
    client = store.client
    upload = {
        "file": (
            "sample.xlsx",
            sample(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
    ).json()

    writable = client.post(
        "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
    ).json()

    sent = []

    def revoke_model(*_args, **_kwargs):
        sent.append(1)
        store.actor["manage"] = False
        return LlmAssistResult(
            used_llm=True, data={"candidates": [{"clear": [], "reason": "保留"} for _ in range(3)]}
        )

    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_llm_complete", revoke_model
    )
    form = {
        "review_id": preview["review_id"],
        "parent_version": preview["proposal"]["version"],
        "feedback": "保留",
        "consent": "true",
        "sample_authorized": "true",
    }
    assert client.post("/api/templates/reviewed-excel/refine", data=form).status_code == 403
    assert len(sent) == 1  # No audit call after permission was revoked.
    history_url = f"/api/templates/reviewed-excel/reviews/{preview['review_id']}"
    assert len(client.get(history_url).json()["versions"]) == len(preview["versions"])
    store.actor["manage"] = True

    def deny_before_write(_request, _expected):
        raise HTTPException(status_code=403, detail="权限已撤销")

    monkeypatch.setattr(routes, "_recheck", deny_before_write)
    save = {
        "review_id": writable["review_id"],
        "proposal_version": writable["proposal"]["version"],
        "candidate_id": "model_initial_1",
        "publish_to_tenant": "true",
        "selections": "[]",
        "name": "撤权测试",
    }
    assert client.post("/api/templates/reviewed-excel/save", data=save).status_code == 403
    assert client.get(history_url).json()["status"] == "template_review_model_pending"
    assert (
        client.get(f"/api/templates/reviewed-excel/reviews/{writable['review_id']}").json()[
            "status"
        ]
        == "template_review_ready"
    )
    with store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 0


@pytest.mark.parametrize("failure", ["mkdir", "open", "write"])
def test_local_save_failure_releases_only_own_locks_and_can_retry(
    review_store, monkeypatch, failure
):
    import os

    from app.application import document_template_operations

    client, body = review_store.client, sample()
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", body)},
    ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in item["sheets"]
        for region in sheet["regions"]
    ]
    confirmed = client.post(
        url + "/confirm", data={"version": item["version"], "labels_json": json.dumps(labels)}
    )
    assert confirmed.status_code == 200
    region = confirmed.json()["sheets"][0]["regions"][0]
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        data={
            "expected_actor": "1:7",
            "classification_id": item["classification_id"],
            "classification_version": confirmed.json()["version"],
            "region_sheet": "报价",
            "region_range": region["range"],
        },
        files={"file": ("sample.xlsx", body)},
    )
    assert preview.status_code == 200, preview.text
    review = preview.json()
    candidate = review["proposal"]["candidates"][0]
    payload = {
        "review_id": review["review_id"],
        "proposal_version": review["proposal"]["version"],
        "candidate_id": candidate["id"],
        "selections": json.dumps(candidate["clear"]),
        "name": "合成模板",
        "publish_to_tenant": "true",
    }
    real_mkdir, real_open, real_fdopen = Path.mkdir, os.open, os.fdopen
    calls = []
    with monkeypatch.context() as m:
        m.setattr(
            document_template_operations,
            "run_archive_template_create",
            lambda *a, **kw: calls.append("called"),
        )
        if failure == "mkdir":

            def fail_mkdir(path, *args, **kwargs):
                if "templates/reviewed_excel" in Path(path).as_posix():
                    raise OSError("synthetic mkdir failure")
                return real_mkdir(path, *args, **kwargs)

            m.setattr(Path, "mkdir", fail_mkdir)
        elif failure == "open":

            def fail_open(path, *args, **kwargs):
                if "templates/reviewed_excel" in Path(path).as_posix():
                    raise OSError("synthetic open failure")
                return real_open(path, *args, **kwargs)

            m.setattr(os, "open", fail_open)
        else:

            class FailingWriter:
                def __init__(self, wrapped):
                    self.wrapped = wrapped

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.wrapped.close()

                def write(self, _data):
                    raise OSError("synthetic write failure")

            def fail_write(fd, *args, **kwargs):
                stream = real_fdopen(fd, *args, **kwargs)
                return FailingWriter(stream)

            m.setattr(os, "fdopen", fail_write)
        failed = client.post("/api/templates/reviewed-excel/save", data=payload)
    assert failed.status_code == 503 and "模板未提交" in failed.json()["detail"]
    assert calls == []
    with review_store.engine.connect() as conn:
        statuses = dict(
            conn.execute(
                text("SELECT id, status FROM elt_runs WHERE id IN (:review, :classification)"),
                {"review": review["review_id"], "classification": item["classification_id"]},
            ).all()
        )
    assert statuses[review["review_id"]] == "template_review_ready"
    assert statuses[item["classification_id"]] == "classification_ready"
    destination = review_store.root / "templates" / "reviewed_excel" / "1"
    assert not destination.exists() or not list(destination.glob("*.xlsx"))
    retried = client.post("/api/templates/reviewed-excel/save", data=payload)
    assert retried.status_code == 200, retried.text


def test_failed_save_does_not_unlock_another_review_owner(review_store):
    from fastapi import HTTPException

    from app.infrastructure.tenant_scope import tenant_scope

    client, body = review_store.client, sample()
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", body)},
    ).json()["files"][0]
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        data={"expected_actor": "1:7"},
        files={"file": ("sample.xlsx", body)},
    ).json()
    review_id, classification_id = preview["review_id"], item["classification_id"]
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE elt_runs SET status='template_review_saving', draft_json='new-owner' WHERE id=:id"
            ),
            {"id": review_id},
        )
        conn.execute(
            text("UPDATE elt_runs SET status='classification_template_saving' WHERE id=:id"),
            {"id": classification_id},
        )
    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        with pytest.raises(HTTPException) as error:
            routes._release_failed_review(
                db, review_id, 1, 7, "stale-owner", "{}", classification_id
            )
        assert error.value.status_code == 409
    with review_store.engine.connect() as conn:
        statuses = dict(
            conn.execute(
                text("SELECT id, status FROM elt_runs WHERE id IN (:review, :classification)"),
                {"review": review_id, "classification": classification_id},
            ).all()
        )
    assert statuses == {
        review_id: "template_review_saving",
        classification_id: "classification_template_saving",
    }


def test_unknown_legacy_commit_outcome_is_not_replayed(review_store, monkeypatch):
    from app.application import document_template_operations

    client = TestClient(
        review_store.client.app, raise_server_exceptions=False, cookies=review_store.client.cookies
    )
    review_store.bootstrap_client(client)
    upload = {
        "file": (
            "sample.xlsx",
            sample(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", files=upload, data={"expected_actor": "1:7"}
    ).json()
    data = {
        "review_id": preview["review_id"],
        "proposal_version": preview["proposal"]["version"],
        "candidate_id": "model_initial_1",
        "publish_to_tenant": "true",
        "selections": "[]",
        "name": "未知回执",
    }
    actual = document_template_operations.run_archive_template_create

    def lost_receipt(payload):
        result, code = actual(payload)
        assert result["success"] and code == 200
        raise RuntimeError("synthetic receipt loss")

    monkeypatch.setattr(document_template_operations, "run_archive_template_create", lost_receipt)
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 500
    assert client.post("/api/templates/reviewed-excel/save", data=data).status_code == 409
    history = client.get(f"/api/templates/reviewed-excel/reviews/{preview['review_id']}").json()
    assert history["status"] == "template_review_saving"
    with review_store.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 1


@pytest.mark.parametrize("count", [1, 20, 200, 201])
def test_classification_batch_file_limit(review_store, count):
    files = [("files", (f"{i}.xlsx", sample())) for i in range(count)]
    response = review_store.client.post(
        "/api/templates/reviewed-excel/classify", files=files, data={"expected_actor": "1:7"}
    )
    if count == 201:
        assert response.status_code == 400
        assert "200" in response.json()["detail"]
        with review_store.engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM elt_runs WHERE target_type='template_classification'"
                    )
                ).scalar_one()
                == 0
            )
    else:
        assert response.status_code == 200
        assert len(response.json()["files"]) == count


def test_classification_empty_batch_is_rejected(review_store):
    response = review_store.client.post(
        "/api/templates/reviewed-excel/classify", data={"expected_actor": "1:7"}
    )
    assert response.status_code in (400, 422)


def test_semantic_large_workbook_discloses_unread_regions_and_merge_omissions(monkeypatch):
    import json

    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import classify_semantic_workbook

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws.title = "混合"
    selected_indices = {round(index * 249 / 99) for index in range(100)} | {0, 249}
    unseen = [index + 1 for index in range(200, 249) if index not in selected_indices]
    business_row, legend_row = unseen[-2:]
    for row in range(1, 251):
        ws.cell(row, 1, f"合成记录{row}")
    ws["A1"] = "报价单"
    ws.cell(business_row, 1, "采购订单")
    ws.cell(legend_row, 1, "图例：单位为件")
    for row in range(1, 111):
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=4)
    out = BytesIO()
    wb.save(out)
    seen = []

    def fake(messages, schema, max_tokens, **_model_kwargs):
        seen.append(json.loads(messages[1]["content"]))
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "混合",
                        "range": "A1:D1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "混合", "cell": "A1"}],
                        "dependencies": [],
                        "reason": "标题",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    result = classify_semantic_workbook(inspect_workbook(out.getvalue()))
    coverage = result["coverage"][0]
    assert (
        f"A{business_row}" not in coverage["unread"]
        and f"A{business_row}" in coverage["unassigned"]
    )
    assert f"A{legend_row}" not in coverage["unread"] and f"A{legend_row}" in coverage["unassigned"]
    assert coverage["merged_sent"] == 110 and coverage["merged_omitted"] == 0
    assert len(seen[0]["sheets"][0]["merged"]) == 110
    assert {f"A{business_row}", f"A{legend_row}"} <= {cell["cell"] for cell in seen[0]["cells"]}
    assert result["budget"]["unread"] == 0


def test_evidence_fairness_hidden_and_empty_sheets():
    from app.application.reviewed_excel_classification import (
        classify_review_workbook,
        plan_semantic_batches,
    )
    from app.application.reviewed_excel_evidence import build_structure_map

    wb = Workbook()
    wb.remove(wb.active)
    for i in range(70):
        ws = wb.create_sheet(f"S{i:02}")
        ws["A1"], ws["A2"] = "报价单", f"数据{i}"
    wb["S69"].sheet_state = "hidden"
    wb["S69"].row_dimensions[2].hidden = True
    wb["S69"].column_dimensions["A"].hidden = True
    wb.create_sheet("空白")
    output = BytesIO()
    wb.save(output)
    review = inspect_workbook(output.getvalue())
    rules = classify_review_workbook(review)
    structure = build_structure_map(review, rules)
    batches, _ = plan_semantic_batches(review, 1)
    assert len(batches) == 1
    chosen = batches[0]
    assert len(chosen) == 140
    assert {cell["sheet"] for cell in chosen} == {f"S{i:02}" for i in range(70)}
    hidden = next(sheet for sheet in structure if sheet["sheet"] == "S69")
    assert (
        hidden["sheet_state"] == "hidden"
        and hidden["hidden_rows"] == [2]
        and hidden["hidden_columns"] == ["A"]
    )
    assert next(sheet for sheet in structure if sheet["sheet"] == "空白")["nonempty_cells"] == 0


def test_semantic_sequential_batches_budget_and_conflict(monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import classify_semantic_workbook

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "4")
    review = inspect_workbook(large_quotation(rows=8001))
    calls = []
    region = {
        "sheet": "报价",
        "range": "A1:A1",
        "labels": ["quotation"],
        "evidence": [{"sheet": "报价", "cell": "A1"}],
        "dependencies": [],
        "reason": "标题",
    }

    def same_result(messages, schema, tokens, **_model_kwargs):
        calls.append(messages)
        return LlmAssistResult(used_llm=True, data={"regions": [region]})

    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete", same_result
    )
    result = classify_semantic_workbook(review)
    assert len(calls) == result["budget"]["calls"] == 4
    assert result["budget"]["unread"] > 0
    assert result["coverage"][0]["sent"] + result["budget"]["unread"] == 8001
    assert len(result["regions"]) == 1
    assert len(result["input_summaries"]) == 4
    assert all("input_sha256" in summary for summary in result["input_summaries"])
    calls.clear()

    def conflict(messages, schema, tokens, **_model_kwargs):
        calls.append(messages)
        changed = region if len(calls) == 1 else {**region, "range": "A1:A2"}
        return LlmAssistResult(used_llm=True, data={"regions": [changed]})

    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete", conflict
    )
    with pytest.raises(ValueError, match="分批模型区域冲突"):
        classify_semantic_workbook(review)
    assert len(calls) == 2
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "5")
    with pytest.raises(ValueError, match="调用预算"):
        classify_semantic_workbook(review)


def test_unprocessed_rule_regions_remain_separately_reviewable(review_store, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws.title = "混合"
    ws["A1"], ws["A8"] = "报价单", "采购订单"
    wb.create_sheet("其他")["A1"] = "未知"
    out = BytesIO()
    wb.save(out)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("mixed.xlsx", out.getvalue())},
    ).json()["files"][0]

    def fake(messages, schema, tokens, **_model_kwargs):
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "其他",
                        "range": "A1:A1",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "待确认",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    result = client.post(
        f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/analyze",
        data={"version": item["version"], "sample_authorized": "true"},
    )
    assert result.status_code == 200, result.text
    regions = result.json()["sheets"][0]["regions"]
    assert [region["range"] for region in regions] == ["A1:A7", "A8:A8"]
    assert all(
        region["labels"] == ["unknown"] and region["needs_confirmation"] for region in regions
    )


def test_unresolved_fragments_never_cut_merged_cells():
    from app.application.reviewed_excel_evidence import unresolved_fragments

    candidate = {"range": "A1:D6", "evidence": [], "header_cells": [], "merged_ranges": []}
    fragments = unresolved_fragments(candidate, [{"range": "A1:D2"}], ["B3:C4"])
    assert [item["range"] for item in fragments] == ["A3:D6"]
    assert fragments[0]["labels"] == ["unknown"]
    # A partial overlap creates a residual fragment that would cut B3:C4; omit it.
    fragments = unresolved_fragments(candidate, [{"range": "A1:B3"}], ["B3:C4"])
    from openpyxl.utils.cell import range_boundaries

    for item in fragments:
        c1, r1, c2, r2 = range_boundaries(item["range"])
        assert not (c1 <= 3 and c2 >= 2 and r1 <= 4 and r2 >= 3) or (
            c1 <= 2 <= 3 <= c2 and r1 <= 3 <= 4 <= r2
        )


def test_multibatch_failure_does_not_commit_partial_history(review_store, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "2")
    source = large_quotation(rows=4001)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", source)},
    ).json()["files"][0]
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("合成失败")
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:A1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "报价", "cell": "A1"}],
                        "dependencies": [],
                        "reason": "标题",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    response = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert response.status_code == 200 and response.json()["phase"] == "pending" and len(calls) == 1
    response = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert response.status_code == 503 and len(calls) == 2
    history = client.get(url).json()
    assert history["checkpoint"]["phase"] == "inflight" and history["checkpoint"]["completed"] == 1
    assert len(history["versions"]) == 1 and history["versions"][0]["version"] == item["version"]
    assert (
        client.post(
            url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
        ).status_code
        == 409
    )
    assert len(calls) == 2


def test_checkpoint_resume_after_stop_and_expiry(review_store, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_evidence import plan_semantic_batches
    from app.fastapi_routes import reviewed_excel_template as routes

    original_planner = routes.plan_semantic_batches
    planning_calls = []

    def plan_once(*args, **kwargs):
        planning_calls.append(1)
        return original_planner(*args, **kwargs)

    monkeypatch.setattr(routes, "plan_semantic_batches", plan_once)
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "2")
    source = large_quotation(rows=4001)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", source)},
    ).json()["files"][0]
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        if schema.get("required") == ["sheets"]:
            # Sheet naming after the last batch is not a classification batch.
            return LlmAssistResult(used_llm=True, data={"sheets": []})
        calls.append(1)
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:A1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "报价", "cell": "A1"}],
                        "dependencies": [],
                        "reason": "标题",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    data = {"version": item["version"], "sample_authorized": "true"}
    first = client.post(url + "/analyze", data=data)
    assert first.status_code == 200 and first.json()["checkpoint"]["completed"] == 1
    with review_store.engine.connect() as conn:
        persisted = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        ).scalar_one()
    checkpoint_state = json.loads(persisted)["analysis_checkpoint"]
    assert '"input_messages"' not in persisted
    assert len(checkpoint_state["results"][0]["input_summary"]["input_sha256"]) == 64
    # Ending the request is a batch-boundary stop. The persisted checkpoint survives a new client/session.
    history = client.get(url).json()
    expected_total = len(plan_semantic_batches(inspect_workbook(source), 2, neutral=True)[0])
    assert history["checkpoint"]["phase"] == "ready"
    assert history["checkpoint"]["total"] == expected_total
    assert expected_total >= 2
    assert len(calls) == 1
    resumed = client.post(url + "/analyze", data=data)
    assert resumed.status_code == 200 and len(calls) == 2
    for completed in range(2, expected_total):
        resumed = client.post(url + "/analyze", data={**data, "continue_authorized": "true"})
        assert resumed.status_code == 200 and len(calls) == completed + 1
    assert len(calls) == expected_total and client.get(url).json()["checkpoint"] is None
    assert (
        len(planning_calls) == 1
    )  # Continuations restore coordinates, not expensive full planning.
    # A separate checkpoint cannot resume after the original upload expires.
    item2 = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample2.xlsx", source)},
    ).json()["files"][0]
    url2 = f"/api/templates/reviewed-excel/classifications/{item2['classification_id']}"
    data2 = {"version": item2["version"], "sample_authorized": "true"}
    assert client.post(url2 + "/analyze", data=data2).json()["phase"] == "pending"
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE elt_uploads SET expires_at=:expiry WHERE id=(SELECT upload_id FROM elt_runs WHERE id=:id)"
            ),
            {
                "expiry": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                "id": item2["classification_id"],
            },
        )
    assert client.post(url2 + "/analyze", data=data2).status_code == 410
    assert len(calls) == expected_total + 1
    assert len(planning_calls) == 2


def test_concurrent_checkpoint_resume_never_sends_twice(review_store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "2")
    source = large_quotation(rows=4001)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", source)},
    ).json()["files"][0]
    entered, release = Event(), Event()
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        calls.append(1)
        if len(calls) == 2:
            entered.set()
            assert release.wait(5)
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:A1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "报价", "cell": "A1"}],
                        "dependencies": [],
                        "reason": "标题",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    data = {"version": item["version"], "sample_authorized": "true"}
    assert client.post(url + "/analyze", data=data).json()["phase"] == "pending"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, url + "/analyze", data=data)
        assert entered.wait(5)
        second = pool.submit(client.post, url + "/analyze", data=data)
        polled = second.result(timeout=5)
        assert polled.status_code == 202 and polled.json()["phase"] == "inflight"
        release.set()
        assert first.result(timeout=5).status_code == 200
    assert len(calls) == 2


def test_dense_sheet_tail_block_is_sampled_without_keyword_classification(monkeypatch):
    import json

    LlmAssistResult, classify_semantic_workbook, wb, ws = _shared_setup_case_0(
        monkeypatch, case_value_1="往来资料", case_value_2="4"
    )
    for row in range(3, 39):
        for col in range(1, 13):
            ws.cell(row, col, f"合成记录{row}-{col}")
    ws["A22"], ws["B22"] = "品名", "数量"
    tail = {
        "A41": "备料确认",
        "A42": "供方",
        "B42": "需方",
        "C42": "交期",
        "D42": "付款方式",
        "E42": "订单号",
        "A43": "远泽工贸",
        "B43": "星港项目",
    }
    for address, value in tail.items():
        ws[address] = value
    ws["A45"] = "合成备注"
    ws.merge_cells("H41:M43")
    ws["H41"] = "共享图例"
    out = BytesIO()
    wb.save(out)
    captured = []

    def fake(messages, schema, tokens, **_model_kwargs):
        captured.append((json.loads(messages[1]["content"]), tokens))
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "往来资料",
                        "range": "A1:M45",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "待确认",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    result = classify_semantic_workbook(inspect_workbook(out.getvalue()))
    payload, output_tokens = captured[0]
    sent = {cell["cell"] for payload, _ in captured for cell in payload["cells"]}
    assert set(tail) <= sent
    assert "structure_map" not in payload and "rule_hints" not in payload
    assert "实际发送" not in payload["cells"][0]["value"]
    assert not result["coverage"][0]["unread"] and len(sent) == 442
    assert sum(p["batch_coverage"][0]["sent_nonempty"] for p, _ in captured) == 442
    assert all(p["batch_coverage"][0]["total_nonempty"] == 442 for p, _ in captured)
    source_values = {
        (cell["sheet"], cell["cell"]): cell["value"]
        for cell in inspect_workbook(out.getvalue())["cells"]
    }
    assert {
        (cell["sheet"], cell["cell"]): cell["value"]
        for payload, _ in captured
        for cell in payload["cells"]
    } == source_values
    assert all(4000 <= tokens <= 16000 for _, tokens in captured)


def test_semantic_finish_length_rejected_without_retry(monkeypatch):
    import json

    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_template import classify_semantic_workbook

    for name, value in {
        "FHD_TEMPLATE_LLM_PROVIDER": "mimo",
        "FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS": "1",
        "FHD_TEMPLATE_MIMO_BASE_URL": "https://token-plan-cn.xiaomimimo.com/v1",
        "FHD_TEMPLATE_MIMO_MODEL": "mimo-v2.6-flash",
        "MIMO_API_KEY": "synthetic-placeholder",
        "FHD_ELT_LLM": "on",
    }.items():
        monkeypatch.setenv(name, value)
    seen = []

    async def fake(self, messages, **kwargs):
        seen.append(kwargs["max_tokens"])
        return {
            "choices": [
                {"finish_reason": "length", "message": {"content": json.dumps({"regions": []})}}
            ]
        }

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: SessionMarketProvider(7, "synthetic-market", timeout_seconds=1),
    )
    with pytest.raises(ValueError, match="截断"):
        classify_semantic_workbook(inspect_workbook(sample()))
    assert len(seen) == 1 and 3000 <= seen[0] <= 4000


def test_preview_budget_covers_the_worst_case_and_length_is_not_resent(monkeypatch):
    from app.application.elt.errors import ModelAnswerTruncated
    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_template import make_proposals, refine_proposal

    monkeypatch.setenv("FHD_ELT_LLM", "on")
    seen = []

    async def fake(self, messages, **kwargs):
        seen.append(kwargs["max_tokens"])
        return {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: SessionMarketProvider(7, "synthetic-market", timeout_seconds=1),
    )
    review = inspect_workbook(sample())
    with pytest.raises(ModelAnswerTruncated):
        refine_proposal(
            review, make_proposals(review)["version"], "生成候选", owner_id=7, initial=True
        )
    assert len(seen) == 1 and seen[0] >= 1400


def test_real_failure_outside_region_evidence_is_rejected(monkeypatch):
    LlmAssistResult, classify_semantic_workbook, wb, ws = _shared_setup_case_0(
        monkeypatch, case_value_1="往来资料", case_value_2="1"
    )
    for address in ["H20", "L20", "M21", "H21", "L19", "H22", "M40"]:
        ws[address] = "合成数据"
    out = BytesIO()
    wb.save(out)
    outside = [{"sheet": "往来资料", "cell": cell} for cell in ["H20", "L20", "M21", "H21", "L19"]]

    def fake(messages, schema, tokens, **_model_kwargs):
        assert "every evidence coordinate MUST be inside" in messages[0]["content"]
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "往来资料",
                        "range": "H22:M40",
                        "labels": ["unknown"],
                        "evidence": outside,
                        "dependencies": [],
                        "reason": "合成复现",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    with pytest.raises(ValueError, match="模型证据不在区域内"):
        classify_semantic_workbook(inspect_workbook(out.getvalue()))


def test_repeated_generic_header_does_not_establish_purchase(monkeypatch):
    LlmAssistResult, classify_semantic_workbook, wb, ws = _shared_setup_case_0(
        monkeypatch, case_value_1="往来资料", case_value_2="1"
    )
    for address, value in {
        "A1": "报价单",
        "A3": "品名",
        "B3": "数量",
        "C3": "单价",
        "A22": "品名",
        "B22": "数量",
        "C22": "单价",
        "A41": "供方",
        "B41": "需方",
        "C41": "订单号",
        "A45": "数据",
        "H41": "图例",
    }.items():
        ws[address] = value
    ws.merge_cells("H41:M43")
    out = BytesIO()
    wb.save(out)

    def ref(cell):
        return {"sheet": "往来资料", "cell": cell}

    def fake(messages, schema, tokens, **_model_kwargs):
        prompt = messages[0]["content"]
        assert "repeated table header" in prompt and "dependencies" in prompt
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "往来资料",
                        "range": "A1:F20",
                        "labels": ["quotation"],
                        "evidence": [ref("A1")],
                        "dependencies": [],
                        "reason": "报价标题",
                    },
                    {
                        "sheet": "往来资料",
                        "range": "A22:F40",
                        "labels": ["purchase"],
                        "evidence": [ref("A22"), ref("B22"), ref("C22")],
                        "dependencies": [ref("A1")],
                        "reason": "重复表头",
                    },
                    {
                        "sheet": "往来资料",
                        "range": "A41:F45",
                        "labels": ["purchase"],
                        "evidence": [ref("A41"), ref("B41"), ref("C41")],
                        "dependencies": [ref("H41")],
                        "reason": "双方",
                    },
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    regions = classify_semantic_workbook(inspect_workbook(out.getvalue()))["regions"]
    assert regions[0]["labels"] == ["quotation"]
    assert regions[1]["labels"] == ["unknown"] and regions[1]["suggested_labels"] == ["purchase"]
    assert regions[1]["continuation_context"]["parent_range"] == "A1:F20"
    assert regions[1]["continuation_context"]["parent_header_row"] == 3
    assert regions[1]["continuation_context"]["header_row"] == 22
    assert regions[2]["labels"] == ["purchase"] and regions[2]["dependencies"] == [ref("H41")]


def test_no_lexical_classification_gate_for_non_repeated_regions(monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import classify_semantic_workbook

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "1")
    examples = [
        ("purchase", "供方需方交期", "无订单号采购仍为候选"),
        ("purchase", "买方与订单号的报价", "模型错误仍仅为候选"),
        ("purchase", "本单不是采购订单", "否定不能由词面证明正确"),
        ("purchase", "采购部门员工考勤", "跨类别词面不代表正确"),
        ("delivery", "车辆交接", "非字面术语待审"),
        ("attendance", "到岗离岗", "非字面术语待审"),
        ("quotation", "价格建议", "非字面术语待审"),
        ("template", "共享说明", "非字面术语待审"),
    ]
    for label, value, reason in examples:
        wb = Workbook()
        ws = wb.active
        ws.title = "样本"
        ws["A1"] = value
        out = BytesIO()
        wb.save(out)

        def fake(messages, schema, tokens, **_model_kwargs):
            return LlmAssistResult(
                used_llm=True,
                data={
                    "regions": [
                        {
                            "sheet": "样本",
                            "range": "A1:A1",
                            "labels": [label],
                            "evidence": [{"sheet": "样本", "cell": "A1"}],
                            "dependencies": [],
                            "reason": reason,
                        }
                    ]
                },
            )

        monkeypatch.setattr(
            "app.application.reviewed_excel_template._template_platform_complete", fake
        )
        region = classify_semantic_workbook(inspect_workbook(out.getvalue()))["regions"][0]
        assert region["labels"] == [label] and region["needs_confirmation"] is True
        assert "suggested_labels" not in region
        if "不是" in value:
            assert "否定描述" in region["context_warning"]


@pytest.mark.parametrize("shifted_value", ["参数", "单位"])
def test_relationship_payload_shows_observed_header_positions_without_guessing(
    monkeypatch, shifted_value
):
    import json

    LlmAssistResult, classify_semantic_workbook, wb, ws = _shared_setup_case_0(
        monkeypatch, case_value_1="往来资料", case_value_2="1"
    )
    for address, value in {
        "A1": "报价单",
        "B5": "参数",
        "C5": "数量",
        "C22": "数量",
        "D22": shifted_value,
        "A41": "采购订单",
        "H41": "共享图例",
        "A45": "尾部",
    }.items():
        ws[address] = value
    ws.merge_cells("H41:M43")
    out = BytesIO()
    wb.save(out)
    captured = []

    def fake(messages, schema, tokens, **_model_kwargs):
        captured.append(json.loads(messages[1]["content"]))
        assert "observations, not proof" in messages[0]["content"]
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "往来资料",
                        "range": "A1:M45",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "需确认",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    result = classify_semantic_workbook(inspect_workbook(out.getvalue()))
    assert "relationship_context" not in captured[0]
    sent = {cell["cell"]: cell["value"] for cell in captured[0]["cells"]}
    assert sent["C5"] == sent["C22"] == "数量"
    assert sent["D22"] == shifted_value and sent["H41"] == "共享图例"
    assert "H41:M43" in captured[0]["sheets"][0]["merged"]
    assert result["regions"][0]["labels"] == ["unknown"]


def test_relationship_observations_do_not_invent_links_or_hidden_values():
    from app.application.reviewed_excel_evidence import build_relationship_context

    def region(area):
        return {"range": area, "evidence": [], "possible_shared_context": []}

    structure = [
        {
            "sheet": "无标题",
            "nonempty_cells": 5,
            "regions": [region("A1:C5"), region("A6:C10")],
            "merged_regions": [],
        }
    ]
    cells = [
        {"sheet": "无标题", "cell": address, "value": value, "kind": "review"}
        for address, value in [("A1", "甲"), ("B1", "乙"), ("A6", "丙"), ("B6", "丁")]
    ]
    context = build_relationship_context(structure, cells)
    sheet = context["sheets"][0]
    assert sheet["candidate_adjacencies"][0]["row_gap"] == 0
    assert sheet["sent_row_matches"] == [] and sheet["possible_context_refs"] == []
    assert sheet["unread_nonempty"] == 1
    assert "do not prove" in context["limitation"]


def test_same_headers_different_business_are_not_automatically_joined():
    from app.application.reviewed_excel_evidence import flag_repeated_header_conflicts

    def region(area, label):
        return {
            "sheet": "混合",
            "range": area,
            "labels": [label],
            "evidence": [],
            "needs_confirmation": True,
        }

    regions = [region("A1:B5", "quotation"), region("A6:B10", "attendance")]
    cells = [
        {"sheet": "混合", "cell": address, "value": value, "kind": "review"}
        for address, value in [("A1", "姓名"), ("B1", "日期"), ("A6", "姓名"), ("B6", "日期")]
    ]
    observed = flag_repeated_header_conflicts(regions, cells)
    assert observed[1]["labels"] == ["unknown"]
    assert observed[1]["suggested_labels"] == ["attendance"]
    assert "可能是续表" in observed[1]["context_warning"]
    assert regions[1]["labels"] == ["attendance"]


def test_unsent_shared_note_is_an_index_not_model_evidence():
    from app.application.reviewed_excel_evidence import build_relationship_context

    structure = [
        {
            "sheet": "表",
            "nonempty_cells": 2,
            "merged_regions": ["D9:F10"],
            "regions": [
                {
                    "range": "A1:F10",
                    "evidence": [{"cell": "A1", "matched": "标题"}],
                    "possible_shared_context": [{"cell": "D9", "kind": "可能的共享说明"}],
                }
            ],
        }
    ]
    cells = [{"sheet": "表", "cell": "A1", "value": "标题", "kind": "review"}]
    context = build_relationship_context(structure, cells)
    refs = context["sheets"][0]["possible_context_refs"]
    assert next(ref for ref in refs if ref["cell"] == "D9")["value_sent"] is False
    assert next(ref for ref in refs if ref["cell"] == "A1")["value_sent"] is True
    assert context["sheets"][0]["unread_nonempty"] == 1
    assert "D9:F10" in context["sheets"][0]["merged_ranges"]
    assert all("value" not in ref for ref in refs)


def test_adjacent_unrelated_suggestions_are_not_merged_or_relabelled():
    from app.application.reviewed_excel_evidence import flag_repeated_header_conflicts

    regions = [
        {
            "sheet": "表",
            "range": "A1:B5",
            "labels": ["quotation"],
            "evidence": [],
            "needs_confirmation": True,
        },
        {
            "sheet": "表",
            "range": "A6:B10",
            "labels": ["attendance"],
            "evidence": [],
            "needs_confirmation": True,
        },
    ]
    cells = [
        {"sheet": "表", "cell": address, "value": value, "kind": "review"}
        for address, value in [("A1", "项目"), ("B1", "价格"), ("A6", "姓名"), ("B6", "日期")]
    ]
    observed = flag_repeated_header_conflicts(regions, cells)
    assert [region["labels"] for region in observed] == [["quotation"], ["attendance"]]
    assert len(observed) == 2 and all(region["needs_confirmation"] for region in observed)


def test_overlong_cell_refuses_whole_plan_without_dropping_evidence(monkeypatch):
    from app.application.reviewed_excel_template import classify_semantic_workbook

    wb = Workbook()
    ws = wb.active
    ws["A1"], ws["A2"], ws["A3"] = "title", "x" * 4001, "tail"
    out = BytesIO()
    wb.save(out)
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *args, **_kwargs: pytest.fail("oversized plan must not call provider"),
    )
    with pytest.raises(ValueError, match="单行"):
        classify_semantic_workbook(inspect_workbook(out.getvalue()))


def test_budget_pause_continues_on_next_request_without_extra_consent_or_resend(
    review_store, monkeypatch
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "1")
    source = large_quotation(rows=4001)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", source)},
    ).json()["files"][0]
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        if schema.get("required") == ["sheets"]:
            # Sheet naming after the last batch is not a classification batch.
            return LlmAssistResult(used_llm=True, data={"sheets": []})
        calls.append(1)
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:A1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "报价", "cell": "A1"}],
                        "dependencies": [],
                        "reason": "标题",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    data = {"version": item["version"], "sample_authorized": "true"}
    first = client.post(url + "/analyze", data=data)
    assert first.status_code == 200 and first.json()["phase"] == "paused"
    total = first.json()["checkpoint"]["total"]
    assert first.json()["checkpoint"]["remaining"] == total - 1 and len(calls) == 1
    second = client.post(url + "/analyze", data=data)
    assert second.status_code == 200 and len(calls) == 2
    for completed in range(2, total):
        second = client.post(url + "/analyze", data=data)
        assert second.status_code == 200 and len(calls) == completed + 1
    assert second.json()["coverage"][0]["sent"] == 4001 and len(calls) == total


def test_oversized_single_row_refused_before_provider_and_checkpoint(review_store, monkeypatch):
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "超" * 4001
    out = BytesIO()
    wb.save(out)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", out.getvalue())},
    ).json()["files"][0]
    calls = []
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *args, **_kwargs: calls.append(1),
    )
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    response = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert response.status_code == 400 and "未调用模型" in response.json()["detail"]
    assert client.get(url).json()["checkpoint"] is None and not calls


def test_large_contiguous_batches_retain_title_and_shared_note(monkeypatch):
    import json

    LlmAssistResult, classify_semantic_workbook, wb, ws = _shared_setup_case_0(
        monkeypatch, case_value_1="大表", case_value_2="4"
    )
    for row in range(1, 4002):
        ws.cell(row, 1, f"合成记录{row}")
    ws["A1"], ws["H4002"] = "报价单", "图例：单位为件"
    out = BytesIO()
    wb.save(out)
    captured = []

    def fake(messages, schema, tokens, **_model_kwargs):
        captured.append(json.loads(messages[1]["content"]))
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "大表",
                        "range": "A1:A1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "大表", "cell": "A1"}],
                        "dependencies": [{"sheet": "大表", "cell": "H4002"}],
                        "reason": "标题和图例",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    result = classify_semantic_workbook(inspect_workbook(out.getvalue()))
    assert 2 <= len(captured) <= 4 and result["budget"]["unread"] == 0
    assert all({"A1", "H4002"} <= {cell["cell"] for cell in batch["cells"]} for batch in captured)
    assert next(cell["context_only"] for cell in captured[0]["cells"] if cell["cell"] == "H4002")
    assert next(cell["context_only"] for cell in captured[1]["cells"] if cell["cell"] == "A1")
    from app.application.reviewed_excel_evidence import MAX_MODEL_CELLS

    assert all(len(batch["cells"]) <= MAX_MODEL_CELLS for batch in captured)
    assert result["coverage"][0]["sent"] == 4002


def test_full_width_row_does_not_create_empty_batch_or_drop_cells():
    from app.application.reviewed_excel_classification import plan_semantic_batches
    from app.application.reviewed_excel_evidence import MAX_MODEL_CELLS

    wb = Workbook()
    ws = wb.active
    ws["A1"] = "报价单"
    for col in range(1, MAX_MODEL_CELLS + 1):
        ws.cell(2, col, f"值{col}")
    ws["A3"] = "图例：合成"
    out = BytesIO()
    wb.save(out)
    batches, _ = plan_semantic_batches(inspect_workbook(out.getvalue()), 2)
    assert all(batches) and all(len(batch) <= MAX_MODEL_CELLS for batch in batches)
    assert any(
        sum(cell["cell"].endswith("2") for cell in batch) == MAX_MODEL_CELLS for batch in batches
    )


def test_fragment_links_are_candidates_not_label_based_merges():
    from app.application.reviewed_excel_evidence import (
        candidate_fragment_links,
        flag_repeated_header_conflicts,
    )

    def region(area, label, dependencies=None):
        return {
            "sheet": "表",
            "range": area,
            "labels": [label],
            "evidence": [],
            "dependencies": dependencies or [],
            "needs_confirmation": True,
        }

    first = region("A1:B5", "quotation")
    second = region("A6:B10", "quotation")
    assert candidate_fragment_links([first, second])["items"] == []
    cells = [
        {"sheet": "表", "cell": coord, "value": value, "kind": "review"}
        for coord, value in [("A1", "品名"), ("B1", "数量"), ("A6", "品名"), ("B6", "数量")]
    ]
    observed = flag_repeated_header_conflicts([first, second], cells)
    links = candidate_fragment_links(observed)["items"]
    assert len(observed) == 2 and [item["labels"] for item in observed] == [
        ["quotation"],
        ["quotation"],
    ]
    assert (
        len(links) == 1
        and links[0]["status"] == "candidate"
        and links[0]["repeated_header_observed"]
    )
    # A shared dependency is a candidate even for different labels, not proof of one document.
    ref = {"sheet": "表", "cell": "H20"}
    different = candidate_fragment_links(
        [region("A1:B5", "quotation", [ref]), region("D1:E5", "delivery", [ref])]
    )
    assert different["items"][0]["shared_dependencies"] == [ref]
    assert different["items"][0]["status"] == "candidate"


def test_fragment_links_distinguish_conflicting_document_identity():
    from app.application.reviewed_excel_evidence import candidate_fragment_links

    dependency = {"sheet": "表", "cell": "H1"}
    first = {
        "sheet": "表",
        "range": "A1:F10",
        "labels": ["quotation"],
        "dependencies": [dependency],
    }
    second = {
        "sheet": "表",
        "range": "A11:F20",
        "labels": ["quotation"],
        "dependencies": [dependency],
    }

    def cells(second_number):
        return [
            {"sheet": "表", "cell": ref, "value": value, "kind": "text"}
            for ref, value in [
                ("A2", "订单号"),
                ("B2", "PO-01"),
                ("A12", "订单号"),
                ("B12", second_number),
            ]
        ]

    conflict = candidate_fragment_links([first, second], cells("PO-02"))["items"][0]
    assert conflict["status"] == "identity_conflict"
    assert conflict["identity_conflicts"][0]["first_cell"] == "B2"
    assert conflict["identity_conflicts"][0]["second_cell"] == "B12"
    matching = candidate_fragment_links([first, second], cells("PO-01"))["items"][0]
    assert matching["status"] == "candidate" and matching["identity_matches"]
    assert candidate_fragment_links([first, second], [])["items"][0]["status"] == "candidate"
    for label, left, right in [("客户", "甲", "乙"), ("日期", "2026-01-01", "2026-01-02")]:
        evidence = [
            {"sheet": "表", "cell": ref, "value": value, "kind": "text"}
            for ref, value in [("A2", label), ("B2", left), ("A12", label), ("B12", right)]
        ]
        assert (
            candidate_fragment_links([first, second], evidence)["items"][0]["status"]
            == "identity_conflict"
        )
    # Ambiguous repeated identity keys are not evidence of either equality or conflict.
    ambiguous = cells("PO-02") + [
        {"sheet": "表", "cell": "A3", "value": "订单号", "kind": "text"},
        {"sheet": "表", "cell": "B3", "value": "PO-03", "kind": "text"},
    ]
    assert candidate_fragment_links([first, second], ambiguous)["items"][0]["status"] == "candidate"


def test_value_extent_is_display_only_and_keeps_original_region():
    from app.application.reviewed_excel_evidence import value_extent

    region = {"sheet": "表", "range": "A1:F40"}
    cells = [
        {"sheet": "表", "cell": "B3", "value": "表头"},
        {"sheet": "表", "cell": "D20", "value": "=1+1"},
        {"sheet": "表", "cell": "G35", "value": "outside"},
    ]
    assert value_extent(region, cells) == "B3:D20"
    assert region["range"] == "A1:F40"
    assert value_extent(region, []) is None


def test_fragment_identity_conflict_is_preserved_across_batches():
    from app.application.reviewed_excel_classification import combine_semantic_batches
    from app.application.reviewed_excel_template import inspect_workbook

    wb = Workbook()
    sheet = wb.active
    sheet.title = "表"
    for coord, value in [
        ("A2", "订单号"),
        ("B2", "PO-1"),
        ("A12", "订单号"),
        ("B12", "PO-2"),
        ("H1", "共享标题"),
    ]:
        sheet[coord] = value
    out = BytesIO()
    wb.save(out)
    review = inspect_workbook(out.getvalue())
    first = [cell for cell in review["cells"] if cell["cell"] in {"A2", "B2", "H1"}]
    second = [cell for cell in review["cells"] if cell["cell"] in {"A12", "B12", "H1"}]

    def result(area):
        return {
            "regions": [
                {
                    "sheet": "表",
                    "range": area,
                    "labels": ["quotation"],
                    "evidence": [],
                    "dependencies": [{"sheet": "表", "cell": "H1"}],
                }
            ],
            "coverage": [{"sheet": "表", "merged_sent": 0}],
            "input_summary": {},
        }

    combined = combine_semantic_batches(
        review, [first, second], [result("A1:F10"), result("A11:F12")], 2
    )
    assert combined["fragment_links"]["items"][0]["status"] == "identity_conflict"
    assert [region["range"] for region in combined["regions"]] == ["A1:F10", "A11:F12"]


def test_cross_batch_document_ids_are_namespaced_and_links_need_evidence():
    from app.application.reviewed_excel_classification import combine_semantic_batches

    wb = Workbook()
    ws = wb.active
    ws.title = "表"
    ws["A1"], ws["A5"], ws["H1"] = "第一片段", "续片", "共享标题"
    out = BytesIO()
    wb.save(out)
    review = inspect_workbook(out.getvalue())

    def result(area):
        region = {
            "sheet": "表",
            "range": area,
            "labels": ["quotation"],
            "evidence": [],
            "dependencies": [{"sheet": "表", "cell": "H1"}],
        }
        return {
            "regions": [region],
            "coverage": [{"sheet": "表", "merged_sent": 0}],
            "input_summary": {},
            "logical_documents": [
                {
                    "document_id": "d1",
                    "fragments": [{"sheet": "表", "range": area}],
                    "status": "candidate",
                }
            ],
        }

    batches = [
        [cell for cell in review["cells"] if cell["cell"] in ("A1", "H1")],
        [cell for cell in review["cells"] if cell["cell"] in ("A5", "H1")],
    ]
    combined = combine_semantic_batches(review, batches, [result("A1:A1"), result("A5:A5")], 2)
    assert [document["document_id"] for document in combined["suggested_documents"]] == [
        "batch-1:d1",
        "batch-2:d1",
    ]
    assert (
        combined["suggested_document_count"] is None
        and combined["document_count_status"] == "partial"
    )
    assert combined["fragment_links"]["items"][0]["shared_dependencies"] == [
        {"sheet": "表", "cell": "H1"}
    ]
    assert combined["fragment_links"]["items"][0]["status"] == "candidate"


def test_user_document_groups_are_versioned_split_and_stale_safe(review_store, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws.title = "报价"
    for cell, value in [
        ("H1", "总标题"),
        ("A2", "订单号"),
        ("B2", "P1"),
        ("A3", "品名"),
        ("B3", "数量"),
        ("A8", "订单号"),
        ("B8", "P1"),
        ("A9", "品名"),
        ("B9", "数量"),
    ]:
        ws[cell] = value
    out = BytesIO()
    wb.save(out)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", out.getvalue())},
    ).json()["files"][0]

    def fake(*args, **_model_kwargs):
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": area,
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "报价", "cell": evidence}],
                        "dependencies": [{"sheet": "报价", "cell": "H1"}],
                        "reason": "合成",
                    }
                    for area, evidence in [("A2:B3", "A2"), ("A8:B9", "A8")]
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    analyzed = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    ).json()
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in analyzed["sheets"]
        for region in sheet["regions"]
    ]
    edge = {"sheet": "报价", "first": "A2:B3", "second": "A8:B9"}
    data = {
        "version": analyzed["version"],
        "labels_json": json.dumps(labels),
        "links_json": json.dumps([edge]),
    }
    confirmed = client.post(url + "/confirm", data=data)
    assert confirmed.status_code == 200, confirmed.text
    version = confirmed.json()["version"]
    group = confirmed.json()["logical_documents"][0]
    assert (
        group["source_sha256"] == item["sha256"]
        and group["classification_version"] == analyzed["version"]
    )
    assert group["fragments"] == [
        {"sheet": "报价", "range": "A2:B3"},
        {"sheet": "报价", "range": "A8:B9"},
    ]
    assert client.get(url).json()["versions"][-1]["logical_documents"] == [group]
    assert client.post(url + "/confirm", data=data).status_code == 409
    split = client.post(url + "/confirm", data={**data, "version": version, "links_json": "[]"})
    assert split.status_code == 200 and split.json()["logical_documents"] == []


def test_document_group_rejects_transitive_identity_conflicts_and_unknown():
    from app.application.reviewed_excel_classification_store import _confirmed_documents

    ranges = ["A1:B3", "A4:B6", "A7:B9"]
    sheets = [
        {"sheet": "表", "regions": [{"range": area, "labels": ["quotation"]} for area in ranges]}
    ]
    links = {
        "items": [
            {"sheet": "表", "first": ranges[i], "second": ranges[i + 1], "status": "candidate"}
            for i in range(2)
        ]
    }
    selected = [{key: link[key] for key in ("sheet", "first", "second")} for link in links["items"]]
    cells = [
        {"sheet": "表", "cell": coordinate, "value": value, "kind": "review"}
        for coordinate, value in [("A1", "订单号"), ("B1", "A"), ("A7", "订单号"), ("B7", "B")]
    ]
    with pytest.raises(ValueError, match="身份冲突"):
        _confirmed_documents("hash", "version", sheets, links, selected, cells)
    sheets[0]["regions"][1]["labels"] = ["unknown"]
    with pytest.raises(ValueError, match="未知"):
        _confirmed_documents("hash", "version", sheets, links, selected, cells)
    with pytest.raises(ValueError, match="失效"):
        _confirmed_documents(
            "hash",
            "version",
            sheets,
            links,
            [{"sheet": "表", "first": "A1:B3", "second": "A7:B9"}],
            cells,
        )


def _workbook_with_print_area(area, *, index="3", extra_file=None, second_document=False):
    from xml.etree import ElementTree as ET
    from zipfile import ZIP_DEFLATED, ZipFile

    wb = Workbook()
    for name in ["表二", "表三", "报价"]:
        wb.create_sheet(name)
    wb["报价"]["A1"] = "报价单"
    if second_document:
        wb["报价"]["A25"] = "第二片段"
    out = BytesIO()
    wb.save(out)
    source = out.getvalue()
    patched = BytesIO()
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with ZipFile(BytesIO(source)) as old, ZipFile(patched, "w", ZIP_DEFLATED) as new:
        for item in old.infolist():
            payload = old.read(item.filename)
            if item.filename == "xl/workbook.xml":
                root = ET.fromstring(payload)
                names = root.find(f"{{{ns}}}definedNames")
                if names is None:
                    names = ET.SubElement(root, f"{{{ns}}}definedNames")
                entry = ET.SubElement(
                    names,
                    f"{{{ns}}}definedName",
                    {"name": "_xlnm.Print_Area", "localSheetId": index},
                )
                entry.text = area
                payload = ET.tostring(root, encoding="utf-8")
            new.writestr(item, payload)
        if extra_file:
            new.writestr(extra_file, b"synthetic")
    return patched.getvalue()


@pytest.mark.parametrize("area", ["报价!$1:$19", "报价!$A:$C", "报价!$1:$19,报价!$25:$30"])
def test_whole_row_print_area_readable_and_preserved_in_whole_workbook(review_store, area):
    body = _workbook_with_print_area(area)
    info = inspect_workbook(body)
    assert any(
        (cell["sheet"], cell["cell"], cell["value"]) == ("报价", "A1", "报价单")
        for cell in info["cells"]
    )
    assert info["read_only_print_areas"] == [{"sheet": "报价", "value": area}]
    cleaned = clean_workbook(body, info["sha256"], [])
    assert inspect_workbook(cleaned)["read_only_print_areas"] == [{"sheet": "报价", "value": area}]
    response = review_store.client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("print-area.xlsx", body)},
    )
    assert response.status_code == 200 and response.json()["files"][0]["status"] == "classified"
    assert response.json()["files"][0]["read_only_print_areas"]


@pytest.mark.parametrize("area", ["报价!$1:$19", "报价!$A:$C", "报价!$1:$19,报价!$25:$30"])
def test_document_print_area_requires_explicit_mapping(area):
    from app.application.reviewed_excel_template import derive_document_workbook

    body = _workbook_with_print_area(area)
    fragments = [{"sheet": "报价", "range": "A1:A1"}]
    with pytest.raises(ValueError, match="明确选择"):
        derive_document_workbook(body, fragments)
    derived = derive_document_workbook(body, fragments, print_area_mode="selected")
    wb = load_workbook(BytesIO(derived))
    assert wb.sheetnames == ["报价"] and str(wb["报价"].print_area) == "'报价'!$A$1"
    assert inspect_workbook(body)["read_only_print_areas"][0]["value"] == area


def test_concurrent_workbook_warnings_stay_with_their_source():
    from concurrent.futures import ThreadPoolExecutor

    from app.application.reviewed_excel_template import derive_document_workbook

    original = _workbook_with_print_area("报价!$1:$19")
    derived = derive_document_workbook(
        original, [{"sheet": "报价", "range": "A1:A1"}], print_area_mode="selected"
    )
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(inspect_workbook, [original, derived] * 8))
    assert all(
        bool(result["read_only_print_areas"]) == (index % 2 == 0)
        for index, result in enumerate(results)
    )


def test_multi_area_maps_each_selected_fragment_without_expansion():
    from openpyxl.utils.cell import range_boundaries

    from app.application.reviewed_excel_template import derive_document_workbook

    body = _workbook_with_print_area("报价!$1:$19,报价!$25:$30", second_document=True)
    fragments = [{"sheet": "报价", "range": "A1:A1"}, {"sheet": "报价", "range": "A25:A25"}]
    derived = derive_document_workbook(body, fragments, print_area_mode="selected")
    ws = load_workbook(BytesIO(derived))["报价"]
    assert sorted(range_boundaries(str(area)) for area in ws._print_area.ranges) == [
        (1, 1, 1, 1),
        (1, 25, 1, 25),
    ]
    expanded = derive_document_workbook(
        body, [{"sheet": "报价", "range": "A1:A25"}], print_area_mode="selected"
    )
    assert str(load_workbook(BytesIO(expanded))["报价"].print_area) == "'报价'!$A$1:$A$25"


def test_explicit_mapping_includes_document_outside_old_print_area_without_other_content():
    from openpyxl.utils.cell import range_boundaries

    from app.application.reviewed_excel_template import derive_document_workbook

    body = _workbook_with_print_area("报价!$1:$19", second_document=True)
    fragments = [{"sheet": "报价", "range": "A25:A25"}]
    with pytest.raises(ValueError, match="明确选择"):
        derive_document_workbook(body, fragments)
    selected = derive_document_workbook(body, fragments, print_area_mode="selected")
    sheet = load_workbook(BytesIO(selected))["报价"]
    assert sheet["A1"].value is None and sheet["A25"].value == "第二片段"
    assert [range_boundaries(str(area)) for area in sheet._print_area.ranges] == [(1, 25, 1, 25)]
    assert inspect_workbook(body)["read_only_print_areas"][0]["value"] == "报价!$1:$19"
    both = derive_document_workbook(
        body, [{"sheet": "报价", "range": "A1:A1"}, *fragments], print_area_mode="selected"
    )
    ranges = load_workbook(BytesIO(both))["报价"]._print_area.ranges
    assert sorted(range_boundaries(str(area)) for area in ranges) == [(1, 1, 1, 1), (1, 25, 1, 25)]


def test_signature_outside_old_rectangular_print_area_is_only_added_with_consent():
    from app.application.reviewed_excel_template import derive_document_workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "送货"
    ws["A1"] = "送货单"
    ws["A24"] = "签字栏"
    ws.print_area = "A1:A23"
    out = BytesIO()
    wb.save(out)
    body = out.getvalue()
    fragments = [{"sheet": "送货", "range": "A1:A24"}]
    default = load_workbook(BytesIO(derive_document_workbook(body, fragments)))["送货"]
    assert str(default.print_area) == "'送货'!$A$1:$A$23" and default["A24"].value == "签字栏"
    selected = load_workbook(
        BytesIO(derive_document_workbook(body, fragments, print_area_mode="selected"))
    )["送货"]
    assert str(selected.print_area) == "'送货'!$A$1:$A$24" and selected["A24"].value == "签字栏"
    assert str(load_workbook(BytesIO(body))["送货"].print_area) == "'送货'!$A$1:$A$23"


def test_product_saves_document_outside_original_print_with_explicit_choice(
    review_store, monkeypatch
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    original = _workbook_with_print_area("报价!$1:$19", second_document=True)
    physical = {
        "sheet": "报价",
        "range": "A25:A25",
        "labels": ["quotation"],
        "evidence": [{"sheet": "报价", "cell": "A25"}],
        "dependencies": [],
        "reason": "合成",
    }
    model = {
        "physical_regions": [physical],
        "logical_documents": [
            {"document_id": "d1", "fragments": [{"sheet": "报价", "range": "A25:A25"}]}
        ],
        "layout_references": [],
    }
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *args, **_kwargs: LlmAssistResult(used_llm=True, data=model),
    )
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", original)},
    ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    analysis = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert analysis.status_code == 200, analysis.text
    result = analysis.json()
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in result["sheets"]
        for region in sheet["regions"]
    ]
    confirmed = client.post(
        url + "/confirm", data={"version": result["version"], "labels_json": json.dumps(labels)}
    )
    assert confirmed.status_code == 200, confirmed.text
    params = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": confirmed.json()["version"],
        "region_sheet": "报价",
        "region_range": "A25:A25",
    }
    blocked = client.post(
        "/api/templates/reviewed-excel/preview",
        data=params,
        files={"file": ("sample.xlsx", original)},
    )
    assert blocked.status_code == 400 and "明确选择" in blocked.json()["detail"]
    preview = client.post(
        "/api/templates/reviewed-excel/preview",
        data={**params, "print_area_mode": "selected"},
        files={"file": ("sample.xlsx", original)},
    )
    assert preview.status_code == 200, preview.text
    review = preview.json()
    assert review["selected_region"]["source_print_areas"][0]["value"] == "报价!$1:$19"
    assert review["selected_region"]["derived_print_area"] == "'报价'!$A$25"
    assert review["selected_region"]["print_area_mode"] == "selected"
    candidate = review["proposal"]["candidates"][0]
    saved = client.post(
        "/api/templates/reviewed-excel/save",
        data={
            "review_id": review["review_id"],
            "proposal_version": review["proposal"]["version"],
            "candidate_id": candidate["id"],
            "selections": json.dumps(candidate["clear"]),
            "name": "原打印区外的文档",
            "publish_to_tenant": "true",
        },
    )
    assert saved.status_code == 200, saved.text
    template_id = saved.json()["template_id"].split(":")[1]
    download = client.get(f"/api/templates/reviewed-excel/{template_id}/download")
    assert download.status_code == 200
    sheet = load_workbook(BytesIO(download.content))["报价"]
    assert sheet["A1"].value is None and sheet["A25"].value == "第二片段"
    assert str(sheet.print_area) == "'报价'!$A$25"
    assert inspect_workbook(original)["read_only_print_areas"][0]["value"] == "报价!$1:$19"


def _nine_batch_workbook(*, hidden_first=True):
    wb = Workbook()
    # Counts sized for MAX_MODEL_CELLS=2000 to keep the historical 9-batch fairness shape
    # (was 1900/600/600/265 under the prior 500-cell pack budget).
    for index, count in enumerate((7600, 2400, 2400, 1060)):
        ws = wb.active if index == 0 else wb.create_sheet()
        ws.title = f"表{index}"
        if index == 0 and hidden_first:
            ws.sheet_state = "hidden"
        for row in range(1, count + 1):
            ws.cell(row, 1, f"合成记录{row}")
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def test_nine_batch_plan_is_fair_across_sheets_and_preserves_each_sheet_order():
    from app.application.reviewed_excel_classification import plan_semantic_batches

    batches, budget = plan_semantic_batches(inspect_workbook(_nine_batch_workbook()), 4)
    assert len(batches) == 9 and budget == 4
    assert [batch[0]["sheet"] for batch in batches[:4]] == ["表0", "表1", "表2", "表3"]
    for name in ("表0", "表1", "表2", "表3"):
        rows = [
            int(cell["cell"][1:])
            for batch in batches
            for cell in batch
            if cell["sheet"] == name and not cell.get("context_only")
        ]
        assert rows == sorted(rows)


def test_classification_default_budget_handles_four_batches_without_repeated_pause(monkeypatch):
    from app.application.reviewed_excel_classification import plan_semantic_batches

    monkeypatch.delenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", raising=False)
    batches, budget = plan_semantic_batches(inspect_workbook(_nine_batch_workbook()), neutral=True)
    assert len(batches) >= 4
    assert budget == 4


@pytest.mark.parametrize("per_round", [3, 4])
@pytest.mark.parametrize("hidden_first", [False, True])
def test_nine_batch_real_route_pauses_resumes_and_namespaces_model_ids(
    review_store, monkeypatch, per_round, hidden_first
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", str(per_round))
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        payload = json.loads(messages[1]["content"])
        primary = [cell for cell in payload["cells"] if not cell["context_only"]]
        sheet = primary[0]["sheet"]
        rows = [int(cell["cell"][1:]) for cell in primary]
        area = f"A{min(rows)}:A{max(rows)}"
        evidence = primary[0]["cell"]
        calls.append((sheet, area))
        return LlmAssistResult(
            used_llm=True,
            data={
                "physical_regions": [
                    {
                        "sheet": sheet,
                        "range": area,
                        "labels": ["quotation"],
                        "evidence": [{"sheet": sheet, "cell": evidence}],
                        "dependencies": [],
                        "reason": "合成",
                    }
                ],
                "logical_documents": [
                    {"document_id": "same-id", "fragments": [{"sheet": sheet, "range": area}]}
                ],
                "layout_references": [],
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("synthetic.xlsx", _nine_batch_workbook(hidden_first=hidden_first))},
    ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    form = {"version": item["version"], "own_file_authorized": "true"}
    from app.application.reviewed_excel_evidence import (
        plan_semantic_batches,
        prepare_auto_slice_review,
    )

    planned, _ = plan_semantic_batches(
        prepare_auto_slice_review(
            inspect_workbook(_nine_batch_workbook(hidden_first=hidden_first)),
            skip_hidden_sheets=True,
        ),
        per_round,
        neutral=True,
    )
    total = len(planned)
    assert total == (5 if hidden_first else 9)
    for index in range(total):
        response = client.post(
            url + "/analyze",
            data={
                **form,
                **({"continue_authorized": "true"} if index and index % per_round == 0 else {}),
            },
        )
        assert response.status_code == 200, response.text
        if index < total - 1 and (index + 1) % per_round == 0:
            assert (
                response.json()["phase"] == "paused"
                and response.json()["checkpoint"]["remaining"] == total - 1 - index
            )
        elif index < total - 1:
            assert response.json()["phase"] == "pending"
        if index == 1:
            assert client.get(url).json()["checkpoint"]["completed"] == 2
    result = response.json()
    assert len(calls) == total
    assert [sheet for sheet, _ in calls] == [batch[0]["sheet"] for batch in planned]
    assert (
        result["suggested_document_count"] is None and result["document_count_status"] == "partial"
    )
    assert len({doc["document_id"] for doc in result["suggested_documents"]}) == total
    assert all(not item["unread"] for item in result["coverage"])
    saved = client.get(url).json()
    assert saved["checkpoint"] is None
    assert saved["versions"][-1]["source_scope"]["sheets"] == [
        f"表{index}" for index in range(1 if hidden_first else 0, 4)
    ]
    authorization = saved["versions"][-1]["model_authorization"]
    assert (
        authorization["kind"] == "account_session"
        and authorization["source_sha256"] == item["sha256"]
    )
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in result["sheets"]
        for region in sheet["regions"]
    ]
    if hidden_first:
        blocked = client.post(
            url + "/confirm",
            data={
                "version": result["version"],
                "labels_json": json.dumps(
                    labels + [{"sheet": "表0", "range": "A1", "labels": ["quotation"]}]
                ),
                "independent_confirmed": "true",
            },
        )
        assert blocked.status_code == 400, blocked.text
    confirmed = client.post(
        url + "/confirm",
        data={
            "version": result["version"],
            "labels_json": json.dumps(labels),
            "independent_confirmed": "true",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["confirmed_document_count"] == total


def test_nine_batch_concurrent_resume_does_not_resend(review_store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "4")
    entered, release, calls = Event(), Event(), []

    def fake(messages, schema, tokens, **_model_kwargs):
        primary = [
            cell for cell in json.loads(messages[1]["content"])["cells"] if not cell["context_only"]
        ]
        calls.append(1)
        if len(calls) == 5:
            entered.set()
            assert release.wait(10)
        rows = [int(cell["cell"][1:]) for cell in primary]
        sheet = primary[0]["sheet"]
        return LlmAssistResult(
            used_llm=True,
            data={
                "physical_regions": [
                    {
                        "sheet": sheet,
                        "range": f"A{min(rows)}:A{max(rows)}",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": sheet, "cell": primary[0]["cell"]}],
                        "dependencies": [],
                        "reason": "合成",
                    }
                ],
                "logical_documents": [],
                "layout_references": [],
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("synthetic.xlsx", _nine_batch_workbook())},
    ).json()["files"][0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    data = {"version": item["version"], "own_file_authorized": "true"}
    for index in range(4):
        result = client.post(url + "/analyze", data=data)
        assert result.status_code == 200
    assert result.json()["phase"] == "paused"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            client.post, url + "/analyze", data={**data, "continue_authorized": "true"}
        )
        assert entered.wait(10)
        second = pool.submit(
            client.post, url + "/analyze", data={**data, "continue_authorized": "true"}
        )
        polled = second.result(timeout=10)
        assert polled.status_code == 202 and polled.json()["phase"] == "inflight"
        release.set()
        assert first.result(timeout=10).status_code == 200
    assert len(calls) == 5


def test_two_documents_print_mapping_product_save_and_readback(review_store):
    from xml.etree import ElementTree as ET
    from zipfile import ZIP_DEFLATED, ZipFile

    wb = Workbook()
    ws = wb.active
    ws.title = "报价"
    for cell, value in [
        ("A1", "报价单"),
        ("A2", "数量"),
        ("B2", 4),
        ("C2", "=B2*2"),
        ("A8", "采购订单"),
        ("B9", "不能进入报价模板"),
    ]:
        ws[cell] = value
    ws.column_dimensions["B"].width = 26
    ws.row_dimensions[2].height = 28
    ws.oddHeader.center.text = "固定页眉"
    ws.page_setup.orientation = "landscape"
    ws.page_margins.left = 0.45
    source = BytesIO()
    wb.save(source)
    body = BytesIO()
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with ZipFile(BytesIO(source.getvalue())) as old, ZipFile(body, "w", ZIP_DEFLATED) as new:
        for entry in old.infolist():
            data = old.read(entry.filename)
            if entry.filename == "xl/workbook.xml":
                root = ET.fromstring(data)
                names = root.find(f"{{{ns}}}definedNames")
                if names is None:
                    names = ET.SubElement(root, f"{{{ns}}}definedNames")
                node = ET.SubElement(
                    names, f"{{{ns}}}definedName", {"name": "_xlnm.Print_Area", "localSheetId": "0"}
                )
                node.text = "报价!$1:$19"
                data = ET.tostring(root, encoding="utf-8")
            new.writestr(entry, data)
    original = body.getvalue()
    source_hash = hashlib.sha256(original).hexdigest()
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", original)},
    ).json()["files"][0]
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in item["sheets"]
        for region in sheet["regions"]
    ]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    confirmed = client.post(
        url + "/confirm", data={"version": item["version"], "labels_json": json.dumps(labels)}
    )
    assert confirmed.status_code == 200, confirmed.text
    params = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": confirmed.json()["version"],
        "region_sheet": "报价",
        "region_range": "A1:C7",
    }
    blocked = client.post(
        "/api/templates/reviewed-excel/preview",
        data=params,
        files={"file": ("sample.xlsx", original)},
    )
    assert blocked.status_code == 400 and "明确选择" in blocked.json()["detail"]
    response = client.post(
        "/api/templates/reviewed-excel/preview",
        data={**params, "print_area_mode": "selected"},
        files={"file": ("sample.xlsx", original)},
    )
    assert response.status_code == 200, response.text
    review = response.json()
    assert review["selected_region"]["source_print_areas"] == [
        {"sheet": "报价", "value": "报价!$1:$19"}
    ]
    assert review["selected_region"]["derived_print_area"] == "'报价'!$A$1:$C$7"
    candidate = review["proposal"]["candidates"][0]
    saved = client.post(
        "/api/templates/reviewed-excel/save",
        data={
            "review_id": review["review_id"],
            "proposal_version": review["proposal"]["version"],
            "candidate_id": candidate["id"],
            "selections": json.dumps(candidate["clear"]),
            "name": "报价打印测试",
            "publish_to_tenant": "true",
        },
    )
    assert saved.status_code == 200, saved.text
    template_id = saved.json()["template_id"].split(":")[1]
    download = client.get(f"/api/templates/reviewed-excel/{template_id}/download")
    assert download.status_code == 200
    sheet = load_workbook(BytesIO(download.content), data_only=False)["报价"]
    assert sheet["B9"].value is None and sheet["C2"].value == "=B2*2"
    assert sheet.oddHeader.center.text == "固定页眉" and sheet.page_setup.orientation == "landscape"
    assert sheet.page_margins.left == 0.45 and sheet.column_dimensions["B"].width == 26
    assert sheet.row_dimensions[2].height == 28 and str(sheet.print_area) == "'报价'!$A$1:$C$7"
    assert hashlib.sha256(original).hexdigest() == source_hash


@pytest.mark.parametrize(
    "area,index",
    [
        ("报价!$0:$3", "3"),
        ("别表!$1:$19", "3"),
        ("报价!$19:$1", "3"),
        ("报价!$1:$19,", "3"),
        ("OFFSET(报价!$A$1,0,0,1,1)", "3"),
        ("报价!$1:$19", "100"),
    ],
)
def test_invalid_print_area_is_never_silently_allowed(area, index):
    with pytest.raises((ValueError, TypeError)):
        inspect_workbook(_workbook_with_print_area(area, index=index))


@pytest.mark.parametrize(
    "extra_file",
    ["xl/vbaProject.bin", "xl/externalLinks/externalLink1.xml", "xl/embeddings/oleObject1.bin"],
)
def test_print_area_does_not_bypass_unsupported_embedded_content(extra_file):
    with pytest.raises(ValueError):
        inspect_workbook(_workbook_with_print_area("报价!$1:$19", extra_file=extra_file))


def test_known_print_warning_does_not_hide_unrelated_warning(monkeypatch):
    import warnings

    from app.application import reviewed_excel_template as service

    original = service.load_workbook

    def loader(*args, **kwargs):
        result = original(*args, **kwargs)
        warnings.warn("unsupported custom extension", UserWarning, stacklevel=1)
        return result

    monkeypatch.setattr(service, "load_workbook", loader)
    with pytest.raises(ValueError, match="无法保证保真"):
        inspect_workbook(_workbook_with_print_area("报价!$1:$19"))


def test_semantic_contract_distinguishes_fragments_documents_and_layout(monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_classification import _classify_semantic_batch

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws.title = "流水"
    for row in (1, 4, 7, 10):
        ws.cell(row, 1, "业务记录")
    ws.merge_cells("A13:C13")
    out = BytesIO()
    wb.save(out)
    review = inspect_workbook(out.getvalue())
    areas = ["A1:C3", "A4:C6", "A7:C9", "A10:C12"]
    physical = [
        {
            "sheet": "流水",
            "range": area,
            "labels": ["quotation"],
            "evidence": [{"sheet": "流水", "cell": f"A{row}"}],
            "dependencies": [],
            "reason": "内容",
        }
        for area, row in zip(areas, (1, 4, 7, 10), strict=True)
    ]
    result = {
        "physical_regions": physical,
        "logical_documents": [
            {"document_id": "d1", "fragments": [{"sheet": "流水", "range": area} for area in areas]}
        ],
        "layout_references": [{"sheet": "流水", "range": "A13:C13"}],
    }
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *args, **_kwargs: LlmAssistResult(used_llm=True, data=result),
    )
    parsed = _classify_semantic_batch(review)
    assert len(parsed["regions"]) == 4 and parsed["logical_document_count"] == 1
    assert parsed["layout_references"] == [{"sheet": "流水", "range": "A13:C13"}]
    physical[0]["evidence"] = [{"sheet": "流水", "cell": "A1 业务记录"}]
    with pytest.raises(ValueError, match="证据"):
        _classify_semantic_batch(review)
    physical[0]["evidence"] = [{"sheet": "流水", "cell": "A13"}]
    with pytest.raises(ValueError, match="证据"):
        _classify_semantic_batch(review)
    physical[0]["evidence"] = [{"sheet": "流水", "cell": "A1"}]
    result["logical_documents"].append(
        {"document_id": "d2", "fragments": [{"sheet": "流水", "range": areas[0]}]}
    )
    with pytest.raises(ValueError, match="重复"):
        _classify_semantic_batch(review)
    result["logical_documents"].pop()
    result["layout_references"] = [{"sheet": "流水", "range": "A13"}]
    with pytest.raises(ValueError, match="布局引用"):
        _classify_semantic_batch(review)
    result["layout_references"] = []
    result["sheetcount"] = 1
    with pytest.raises(ValueError, match="结构无效"):
        _classify_semantic_batch(review)


def test_provider_accepts_explicit_empty_document_and_layout_arrays(monkeypatch):
    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_template import _template_platform_complete

    for name, value in {
        "FHD_TEMPLATE_MIMO_BASE_URL": "https://token-plan-cn.xiaomimimo.com/v1",
        "FHD_TEMPLATE_MIMO_MODEL": "mimo-v2.6-flash",
        "MIMO_API_KEY": "synthetic-placeholder",
        "FHD_ELT_LLM": "on",
    }.items():
        monkeypatch.setenv(name, value)

    async def fake(self, messages, **kwargs):
        payload = {
            "physical_regions": [{"sheet": "表"}],
            "logical_documents": [],
            "layout_references": [],
        }
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: SessionMarketProvider(7, "synthetic-market", timeout_seconds=1),
    )
    schema = {
        "type": "object",
        "required": ["physical_regions", "logical_documents", "layout_references"],
        "additionalProperties": False,
        "properties": {
            "physical_regions": {"type": "array", "items": {"type": "object"}},
            "logical_documents": {"type": "array"},
            "layout_references": {"type": "array"},
        },
    }
    assert _template_platform_complete([], schema, 100).data["logical_documents"] == []


def test_template_schema_validates_required_empty_arrays_and_nested_constraints():
    from app.application.reviewed_excel_template import _validate_template_schema

    ref = {
        "type": "object",
        "required": ["sheet", "cell"],
        "additionalProperties": False,
        "properties": {"sheet": {"type": "string"}, "cell": {"type": "string"}},
    }
    schema = {
        "type": "object",
        "required": ["regions", "layout_references", "clear"],
        "additionalProperties": False,
        "properties": {
            "regions": {"type": "array", "minItems": 1, "items": ref},
            "layout_references": {"type": "array", "items": ref},
            "clear": {"type": "array", "items": ref},
        },
    }
    good = {"regions": [{"sheet": "表", "cell": "A1"}], "layout_references": [], "clear": []}
    assert _validate_template_schema(schema, good)
    assert not _validate_template_schema(
        schema, {key: value for key, value in good.items() if key != "layout_references"}
    )
    assert not _validate_template_schema(schema, {**good, "regions": []})
    assert not _validate_template_schema(schema, {**good, "clear": "not-array"})
    assert not _validate_template_schema(schema, {**good, "regions": [{"sheet": "表"}]})
    assert not _validate_template_schema(
        schema, {**good, "regions": [{"sheet": "表", "cell": "A1", "extra": 1}]}
    )
    assert not _validate_template_schema({**schema, "unexpectedConstraint": True}, good)


def test_classification_provider_schema_with_empty_layout_and_strict_region(monkeypatch):
    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.application.reviewed_excel_classification import _classify_semantic_batch

    for name, value in {
        "FHD_TEMPLATE_LLM_PROVIDER": "mimo",
        "FHD_TEMPLATE_MIMO_BASE_URL": "https://token-plan-cn.xiaomimimo.com/v1",
        "FHD_TEMPLATE_MIMO_MODEL": "mimo-v2.6-flash",
        "MIMO_API_KEY": "synthetic-placeholder",
        "FHD_ELT_LLM": "on",
    }.items():
        monkeypatch.setenv(name, value)
    review = inspect_workbook(sample())
    region = {
        "sheet": "报价",
        "range": "A1:C4",
        "labels": ["quotation"],
        "evidence": [{"sheet": "报价", "cell": "A1"}],
        "dependencies": [],
        "reason": "合成",
    }
    good = {"physical_regions": [region], "logical_documents": [], "layout_references": []}
    responses = [
        good,
        {key: value for key, value in good.items() if key != "layout_references"},
        {**good, "physical_regions": []},
        {**good, "physical_regions": [{**region, "extra": True}]},
        {
            **good,
            "physical_regions": [{**region, "evidence": [{"sheet": "报价", "cell": "A1 值说明"}]}],
        },
    ]

    async def fake(self, messages, **kwargs):
        payload = responses.pop(0)
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(payload, ensure_ascii=False)},
                }
            ]
        }

    monkeypatch.setattr(SessionMarketProvider, "chat_completion", fake)
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: SessionMarketProvider(7, "synthetic-market", timeout_seconds=1),
    )
    assert _classify_semantic_batch(review)["layout_references"] == []
    for _ in range(4):
        with pytest.raises(ValueError):
            _classify_semantic_batch(review)


def test_document_derivation_preserves_coordinates_layout_and_rejects_external_reference():
    from app.application.reviewed_excel_template import derive_document_workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "混合"
    ws["A1"] = "报价单"
    ws["A2"] = "实例"
    ws["B2"] = 2
    ws["C2"] = "=B2*2"
    ws.merge_cells("A1:C1")
    ws.column_dimensions["B"].width = 24
    ws.row_dimensions[2].height = 30
    ws["A8"] = "另一份采购"
    ws["B8"] = "不应出现"
    ws.print_area = "A1:C3"
    wb.create_sheet("其他")["A1"] = "不应出现"
    source = BytesIO()
    wb.save(source)
    body = source.getvalue()
    before = hashlib.sha256(body).hexdigest()
    output = derive_document_workbook(body, [{"sheet": "混合", "range": "A1:C3"}])
    result = load_workbook(BytesIO(output), data_only=False)
    assert result.sheetnames == ["混合"]
    sheet = result["混合"]
    assert sheet["A1"].value == "报价单" and sheet["C2"].value == "=B2*2"
    assert sheet["A8"].value is None and sheet["B8"].value is None
    assert sheet.column_dimensions["B"].width == 24 and sheet.row_dimensions[2].height == 30
    assert str(sheet.merged_cells) == "A1:C1" and str(sheet.print_area) == "'混合'!$A$1:$C$3"
    assert hashlib.sha256(body).hexdigest() == before
    ws["C2"] = "=B8*2"
    changed = BytesIO()
    wb.save(changed)
    supported = load_workbook(
        BytesIO(
            derive_document_workbook(changed.getvalue(), [{"sheet": "混合", "range": "A1:C3"}])
        ),
        data_only=False,
    )
    assert supported["混合"]["C2"].value == "='依赖支撑'!B8*2"
    assert supported["依赖支撑"]["B8"].value == "不应出现"


def test_document_derivation_blocks_uncertain_print_merge_and_dynamic_formula():
    from app.application.reviewed_excel_template import derive_document_workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "表"
    ws["A1"] = "标题"
    ws["C1"] = "说明"
    ws["A2"] = '=INDIRECT("A1")'
    ws["A6"] = "其他"
    ws.print_area = "A1:C6"
    out = BytesIO()
    wb.save(out)
    part = [{"sheet": "表", "range": "A1:C3"}]
    with pytest.raises(ValueError, match="打印区域"):
        derive_document_workbook(out.getvalue(), part)
    ws.print_area = "A1:C3"
    out = BytesIO()
    wb.save(out)
    with pytest.raises(ValueError, match="公式函数"):
        derive_document_workbook(out.getvalue(), part)
    ws["A2"] = "内容"
    ws.merge_cells("B3:B5")
    out = BytesIO()
    wb.save(out)
    # Partial merge overlap is exported with flatten receipt, not a hard reject.
    flattened = derive_document_workbook(out.getvalue(), part)
    assert isinstance(flattened, (bytes, bytearray)) and len(flattened) > 0


def test_model_document_to_template_library_roundtrip(review_store, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws.title = "混合"
    for cell, value in [
        ("A1", "报价单"),
        ("A2", "客户"),
        ("B2", "合成客户"),
        ("C2", "=1+1"),
        ("A8", "采购订单"),
        ("B9", "不应进入报价模板"),
    ]:
        ws[cell] = value
    ws.merge_cells("A1:C1")
    ws.column_dimensions["B"].width = 24
    ws.print_area = "A1:C3"
    out = BytesIO()
    wb.save(out)
    body = out.getvalue()
    source_hash = hashlib.sha256(body).hexdigest()
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", body)},
    ).json()["files"][0]

    def fake(*args, **_model_kwargs):
        return LlmAssistResult(
            used_llm=True,
            data={
                "physical_regions": [
                    {
                        "sheet": "混合",
                        "range": area,
                        "labels": [label],
                        "evidence": [{"sheet": "混合", "cell": cell}],
                        "dependencies": [],
                        "reason": "合成",
                    }
                    for area, label, cell in [
                        ("A1:C3", "quotation", "A1"),
                        ("A8:C9", "purchase", "A8"),
                    ]
                ],
                "logical_documents": [
                    {"document_id": "quote", "fragments": [{"sheet": "混合", "range": "A1:C3"}]},
                    {"document_id": "order", "fragments": [{"sheet": "混合", "range": "A8:C9"}]},
                ],
                "layout_references": [{"sheet": "混合", "range": "A1:C1"}],
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    analyzed = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert analyzed.status_code == 200, analyzed.text
    result = analyzed.json()
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in result["sheets"]
        for region in sheet["regions"]
    ]
    confirmed = client.post(
        url + "/confirm", data={"version": result["version"], "labels_json": json.dumps(labels)}
    )
    assert confirmed.status_code == 200, confirmed.text
    params = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": confirmed.json()["version"],
        "region_sheet": "混合",
        "region_range": "A1:C3",
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", data=params, files={"file": ("sample.xlsx", body)}
    )
    assert preview.status_code == 200, preview.text
    review = preview.json()
    assert review["selected_region"]["source_sha256"] == source_hash
    assert len(review["proposal"]["result_previews"]) == 3
    candidate = review["proposal"]["candidates"][0]
    candidate_url = f"/api/templates/reviewed-excel/reviews/{review['review_id']}/versions/{review['proposal']['version']}/candidates/{candidate['id']}/download"
    download = client.get(candidate_url)
    assert download.status_code == 200
    document = load_workbook(BytesIO(download.content), data_only=False)
    assert document["混合"]["A8"].value is None and document["混合"]["B9"].value is None
    assert (
        document["混合"]["C2"].value == "=1+1"
        and document["混合"].column_dimensions["B"].width == 24
    )
    save_data = {
        "review_id": review["review_id"],
        "proposal_version": review["proposal"]["version"],
        "candidate_id": candidate["id"],
        "selections": json.dumps(candidate["clear"]),
        "name": "合成报价",
        "publish_to_tenant": "true",
    }
    # Simulate classification changing after the review lease commits but before the library write.
    with review_store.engine.begin() as conn:
        original_draft = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        ).scalar_one()
    recheck = routes._recheck

    def change_version(request, expected):
        recheck(request, expected)
        changed = json.loads(original_draft)
        changed["versions"][-1]["version"] = "changed-after-review-lease"
        with review_store.engine.begin() as conn:
            conn.execute(
                text("UPDATE elt_runs SET draft_json=:draft WHERE id=:id"),
                {"id": item["classification_id"], "draft": json.dumps(changed, ensure_ascii=False)},
            )

    monkeypatch.setattr(routes, "_recheck", change_version)
    rejected = client.post("/api/templates/reviewed-excel/save", data=save_data)
    assert rejected.status_code == 409
    with review_store.engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM templates")).scalar_one() == 0
        conn.execute(
            text("UPDATE elt_runs SET draft_json=:draft WHERE id=:id"),
            {"id": item["classification_id"], "draft": original_draft},
        )
    monkeypatch.setattr(routes, "_recheck", recheck)
    from fastapi import HTTPException

    from app.application import document_template_operations
    from app.application.elt.service_support import load_json
    from app.application.reviewed_excel_classification_store import (
        _classification_cas,
        _classification_run,
    )
    from app.infrastructure.tenant_scope import tenant_scope

    actual_create = document_template_operations.run_archive_template_create

    def attempt_concurrent_classification(payload):
        with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
            classification = _classification_run(db, item["classification_id"], 1, 7)
            old = classification.draft_json
            changed = load_json(old, {})
            changed["versions"][-1]["version"] = "concurrent-change"
            with pytest.raises(HTTPException) as conflict:
                _classification_cas(db, classification, old, changed)
            assert conflict.value.status_code == 409
        return actual_create(payload)

    monkeypatch.setattr(
        document_template_operations, "run_archive_template_create", attempt_concurrent_classification
    )
    saved = client.post("/api/templates/reviewed-excel/save", data=save_data)
    assert saved.status_code == 200, saved.text
    template_id = saved.json()["template_id"].split(":")[1]
    reopened = client.get(f"/api/templates/reviewed-excel/{template_id}/download")
    assert (
        reopened.status_code == 200
        and load_workbook(BytesIO(reopened.content))["混合"]["B9"].value is None
    )
    assert hashlib.sha256(body).hexdigest() == source_hash
    reconfirmed = client.post(
        url + "/confirm",
        data={"version": confirmed.json()["version"], "labels_json": json.dumps(labels)},
    )
    assert reconfirmed.status_code == 200
    assert client.get(candidate_url).status_code == 409
    assert client.get(f"/api/templates/reviewed-excel/{template_id}/download").status_code == 200
    second = client.post(
        "/api/templates/reviewed-excel/preview",
        data={**params, "classification_version": reconfirmed.json()["version"]},
        files={"file": ("sample.xlsx", body)},
    ).json()
    second_candidate = second["proposal"]["candidates"][0]

    def lost_receipt(payload):
        result, code = actual_create(payload)
        assert result["success"] and code == 200
        raise RuntimeError("synthetic receipt loss")

    monkeypatch.setattr(document_template_operations, "run_archive_template_create", lost_receipt)
    retry_data = {
        "review_id": second["review_id"],
        "proposal_version": second["proposal"]["version"],
        "candidate_id": second_candidate["id"],
        "selections": json.dumps(second_candidate["clear"]),
        "name": "回执结果未知",
        "publish_to_tenant": "true",
    }
    no_raise = TestClient(client.app, raise_server_exceptions=False, cookies=client.cookies)
    review_store.bootstrap_client(no_raise)
    assert no_raise.post("/api/templates/reviewed-excel/save", data=retry_data).status_code == 500
    assert client.post("/api/templates/reviewed-excel/save", data=retry_data).status_code == 409
    assert (
        client.post(
            url + "/confirm",
            data={"version": reconfirmed.json()["version"], "labels_json": json.dumps(labels)},
        ).status_code
        == 409
    )
    assert client.get(url).json()["template_write_state"] == "locked"
    with review_store.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT status FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
            ).scalar_one()
            == "classification_template_saving"
        )


def test_model_multifragment_document_is_a_real_candidate(review_store, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    wb = Workbook()
    ws = wb.active
    ws.title = "表"
    for cell, value in [("A1", "报价单"), ("A3", "部分一"), ("B4", "其他内容"), ("A5", "部分二")]:
        ws[cell] = value
    out = BytesIO()
    wb.save(out)
    body = out.getvalue()
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", body)},
    ).json()["files"][0]
    physical = [
        {
            "sheet": "表",
            "range": area,
            "labels": ["quotation"],
            "evidence": [{"sheet": "表", "cell": ref}],
            "dependencies": [],
            "reason": "合成",
        }
        for area, ref in [("A1:A3", "A1"), ("A5:A5", "A5")]
    ]
    model = {
        "physical_regions": physical,
        "logical_documents": [
            {
                "document_id": "doc1",
                "fragments": [{"sheet": "表", "range": "A1:A3"}, {"sheet": "表", "range": "A5:A5"}],
            }
        ],
        "layout_references": [],
    }
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        lambda *args, **_kwargs: LlmAssistResult(used_llm=True, data=model),
    )
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    analyzed = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert analyzed.status_code == 200, analyzed.text
    result = analyzed.json()
    assert (
        result["suggested_document_count"] is None and result["document_count_status"] == "partial"
    )
    link = result["fragment_links"]["items"][0]
    assert link["model_group_suggested"] and link["shared_dependencies"] == []
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in result["sheets"]
        for region in sheet["regions"]
    ]
    edge = {key: link[key] for key in ("sheet", "first", "second")}
    confirm = client.post(
        url + "/confirm",
        data={
            "version": result["version"],
            "labels_json": json.dumps(labels),
            "links_json": json.dumps([edge]),
        },
    )
    assert confirm.status_code == 200, confirm.text
    params = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": confirm.json()["version"],
        "region_sheet": "表",
        "region_range": "A1:A3",
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", data=params, files={"file": ("sample.xlsx", body)}
    )
    assert preview.status_code == 200, preview.text
    review = preview.json()
    assert len(review["selected_region"]["fragments"]) == 2
    candidate = review["proposal"]["candidates"][0]
    url = f"/api/templates/reviewed-excel/reviews/{review['review_id']}/versions/{review['proposal']['version']}/candidates/{candidate['id']}/download"
    download = client.get(url)
    document = load_workbook(BytesIO(download.content))["表"]
    assert (
        document["A3"].value == "部分一"
        and document["A5"].value == "部分二"
        and document["B4"].value is None
    )


def test_legacy_prompt_history_remains_but_is_not_copied_to_new_confirmation(review_store):
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", sample())},
    ).json()["files"][0]
    with review_store.engine.begin() as conn:
        raw = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        ).scalar_one()
        state = json.loads(raw)
        state["versions"][0]["input_messages"] = [{"role": "user", "content": "旧历史合成内容"}]
        conn.execute(
            text("UPDATE elt_runs SET draft_json=:draft WHERE id=:id"),
            {"draft": json.dumps(state, ensure_ascii=False), "id": item["classification_id"]},
        )
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in item["sheets"]
        for region in sheet["regions"]
    ]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    result = client.post(
        url + "/confirm", data={"version": item["version"], "labels_json": json.dumps(labels)}
    )
    assert result.status_code == 200
    versions = client.get(url).json()["versions"]
    assert versions[0]["input_messages"][0]["content"] == "旧历史合成内容"
    assert "input_messages" not in versions[1]


@pytest.mark.parametrize("commit_unknown", [False, True])
def test_archive_classification_cleans_only_uncommitted_upload_copy(
    review_store, monkeypatch, commit_unknown
):
    from sqlalchemy.orm import Session

    from app.db.models.elt import EltRun
    from app.fastapi_routes.reviewed_excel import archive as archive_routes

    body = sample()
    client = review_store.client
    assert (
        client.post(
            "/api/templates/reviewed-excel/archive-quota",
            data={"expected_actor": "1:7", "limit_bytes": 1000000},
        ).status_code
        == 200
    )
    if commit_unknown:
        original_commit = Session.commit

        def commit_then_lose_receipt(db):
            classification = any(
                isinstance(item, EltRun) and item.target_type == "template_classification"
                for item in db.new
            )
            original_commit(db)
            if classification:
                raise RuntimeError("synthetic lost commit receipt")

        monkeypatch.setattr(Session, "commit", commit_then_lose_receipt)
    else:

        def fail_after_upload(*args, **kwargs):
            raise ValueError("synthetic failure before commit")

        monkeypatch.setattr(archive_routes, "_classification_version", fail_after_upload)
    url = "/api/templates/reviewed-excel/archive-classify"
    data = {"expected_actor": "1:7", "request_key": "copy-cleanup"}
    if commit_unknown:
        failure = client.post(url, data=data, files={"file": ("sample.xlsx", body)})
        assert failure.status_code == 500
        assert failure.json()["stage"] == "archive-classify"
    else:
        response = client.post(url, data=data, files={"file": ("sample.xlsx", body)})
        assert response.status_code == 400
    copies = list((review_store.root / "elt" / "uploads").rglob("*.xlsx"))
    assert len(copies) == int(commit_unknown)
    originals = list((review_store.root / "business-archive" / "1" / "7").iterdir())
    assert len(originals) == 1
    from app.application.elt.archive_store import _ENVELOPE_MAGIC, _decrypt_or_migrate
    from app.db.models.elt_archive import EltArchiveVersion

    disk = originals[0].read_bytes()
    assert disk.startswith(_ENVELOPE_MAGIC) and body not in disk
    with review_store.engine.connect() as connection:
        row = connection.execute(
            text("SELECT size_bytes, sha256 FROM elt_archive_versions WHERE storage_path = :p"),
            {"p": str(originals[0])},
        ).one()
    version = EltArchiveVersion(size_bytes=row.size_bytes, sha256=row.sha256)
    plain = _decrypt_or_migrate(
        disk,
        path=originals[0],
        archive_root=review_store.root / "business-archive",
        version=version,
    )
    assert plain == body
    with review_store.engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM elt_uploads")).scalar_one() == int(
            commit_unknown
        )
        classification_id = connection.execute(
            text("SELECT classification_id FROM elt_archive_versions")
        ).scalar_one()
        assert bool(classification_id) is commit_unknown
    if commit_unknown:
        assert copies[0].read_bytes() == body
        replay = client.post(url, data=data, files={"file": ("sample.xlsx", body)})
        assert replay.status_code == 200
        assert replay.json()["classification_id"] == classification_id


@pytest.mark.parametrize("entry", ["classify", "preview", "model"])
def test_reviewed_excel_never_returns_underlying_exception_payload(
    entry, review_store, monkeypatch
):
    sensitive = "synthetic-secret-at-/private/customer-workbook.xlsx"

    def fail(*args, **kwargs):
        raise ValueError(sensitive)

    files = {"file": ("sample.xlsx", sample())}
    data = {"expected_actor": "1:7"}
    if entry == "model":
        monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
        monkeypatch.setattr(routes, "refine_proposal", fail)
        data.update({"model_opt_in": "true", "sample_authorized": "true"})
    else:
        monkeypatch.setattr(routes, "inspect_workbook", fail)
    if entry == "classify":
        response = review_store.client.post(
            "/api/templates/reviewed-excel/classify",
            data=data,
            files={"files": files["file"]},
        )
        assert response.status_code == 200
        assert response.json()["files"][0]["status"] == "unsupported"
    else:
        response = review_store.client.post(
            "/api/templates/reviewed-excel/preview", data=data, files=files
        )
        assert response.status_code == (503 if entry == "model" else 400)
        if entry == "model":
            assert (
                response.json()["detail"]["code"] == "model_processing_failed"
                and "proposal" not in response.json()
            )
    assert sensitive not in response.text
    assert "文件或请求无法处理" in response.text


def test_auto_slice_api_without_confirmation_and_owner_isolation(review_store, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    source = sample()
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("sample.xlsx", source)},
    ).json()["files"][0]
    path = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"

    def fake(messages, schema, max_tokens, **_model_kwargs):
        data = {
            "physical_regions": [
                {
                    "sheet": "报价",
                    "range": "A1:C4",
                    "labels": ["unknown"],
                    "evidence": [],
                    "dependencies": [],
                    "reason": "不确定类型",
                }
            ],
            "logical_documents": [
                {"document_id": "fixture", "fragments": [{"sheet": "报价", "range": "A1:C4"}]}
            ],
            "layout_references": [],
        }
        return LlmAssistResult(used_llm=True, data=data)

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    analyzed = client.post(
        path + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert analyzed.status_code == 200, analyzed.text
    value = analyzed.json()
    assert not value["confirmed"]
    route = path + "/auto-slices/" + value["version"]
    listing = client.get(route)
    assert listing.status_code == 200, listing.text
    result = listing.json()["slices"]
    assert len(result) == 1 and result[0]["basis"] == "model_group" and not result[0]["confirmed"]
    download = client.get(route + "/0")
    assert download.status_code == 200
    assert result[0]["filename"].endswith(".xlsx")
    assert "filename*=UTF-8''" in download.headers["content-disposition"]
    assert hashlib.sha256(download.content).hexdigest() == result[0]["sha256"]
    assert load_workbook(BytesIO(download.content)).sheetnames == ["报价"]
    assert client.get(path + "/auto-slices/" + item["version"]).status_code == 409
    review_store.actor["tenant"] = 2
    assert client.get(route).status_code == 404
    review_store.actor["tenant"] = 1
    review_store.actor["read"] = False
    assert client.get(route + "/0").status_code == 403


def test_model_cannot_create_region_or_evidence_from_context_only(monkeypatch):
    from app.application.elt.errors import ReviewedExcelError
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_classification import _classify_semantic_batch

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    review = inspect_workbook(sample())
    first = next(cell for cell in review["cells"] if cell["cell"] == "A1")
    second = next(cell for cell in review["cells"] if cell["cell"] == "B2")
    third = next(cell for cell in review["cells"] if cell["cell"] == "A3")
    review["cells"] = [first, {**second, "context_only": True}]
    region = {
        "sheet": "报价",
        "range": "B2:B2",
        "labels": ["unknown"],
        "evidence": [],
        "dependencies": [],
        "reason": "仅重复上下文",
    }

    def fake(messages, schema, tokens, **_model_kwargs):
        return LlmAssistResult(
            used_llm=True,
            data={"physical_regions": [region], "logical_documents": [], "layout_references": []},
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    with pytest.raises(ReviewedExcelError, match="仅包含上下文或未读内容"):
        _classify_semantic_batch(review)
    region.update(range="A1:C4", evidence=[{"sheet": "报价", "cell": "B2"}])
    review["full_cells"] = [first]
    with pytest.raises(ReviewedExcelError, match="证据仅为重复上下文"):
        _classify_semantic_batch(review)
    region["evidence"] = []
    review["full_cells"] = [first, second]
    clipped = _classify_semantic_batch(review)["regions"][0]
    assert clipped["range"] == "A1:C1" and clipped["model_original_range"] == "A1:C4"
    assert clipped["open_fragment"]
    review["cells"].append(third)
    review["full_cells"].append(third)
    with pytest.raises(ReviewedExcelError, match="包含本批未读内容"):
        _classify_semantic_batch(review)


@pytest.mark.parametrize("group_not_sent", [False, True])
def test_auto_group_resume_budget_and_download_multibatch(
    review_store, monkeypatch, group_not_sent
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "2")
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        payload = json.loads(messages[1]["content"])
        if "ranges" in payload:
            if group_not_sent and "not_sent" not in calls:
                from app.application.reviewed_excel_audit import ModelRequestNotSent

                calls.append("not_sent")
                raise ModelRequestNotSent("配置未完成；未调用模型")
            calls.append("group")
        else:
            calls.append("batch")
        return LlmAssistResult(used_llm=True, data=synthetic_document_answer(payload))

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("batch.xlsx", large_quotation(rows=2001))},
    ).json()["files"][0]
    path = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    form = {"version": item["version"], "sample_authorized": "true", "auto_group": "true"}
    first = client.post(path + "/analyze", data=form)
    assert first.status_code == 200 and first.json()["phase"] == "pending"
    second = client.post(path + "/analyze", data=form)
    assert second.status_code == 200 and second.json()["phase"] == "paused"
    assert calls == ["batch", "batch"]
    from app.application.reviewed_excel_evidence import plan_semantic_batches

    total = len(
        plan_semantic_batches(inspect_workbook(large_quotation(rows=2001)), 2, neutral=True)[0]
    )
    done = client.post(path + "/analyze", data={**form, "continue_authorized": "true"})
    while done.status_code == 200 and done.json().get("phase") in {"pending", "paused"}:
        done = client.post(path + "/analyze", data={**form, "continue_authorized": "true"})
    if group_not_sent:
        assert done.status_code == 503, done.text
        checkpoint = client.get(path).json()["checkpoint"]
        assert checkpoint["phase"] == "ready" and checkpoint["completed"] == total
        assert checkpoint["calls_in_round"] == total % 2
        done = client.post(path + "/analyze", data=form)
        calls.remove("not_sent")
    assert done.status_code == 200, done.text
    data = done.json()
    assert calls == ["batch"] * total + ["group"]
    assert data["budget"]["grouping_calls"] == 1 and not data["confirmed"]
    assert all(
        summary["reference_response"] and summary["reference_index"]
        for summary in data["input_summaries"]
    )
    assert len(data["suggested_documents"]) == 1
    url = path + "/auto-slices/" + data["version"]
    listing = client.get(url)
    assert listing.status_code == 200, listing.text
    assert len(listing.json()["slices"]) == 1
    download = client.get(url + "/0")
    assert download.status_code == 200
    book = load_workbook(BytesIO(download.content))
    assert book["报价"]["A2001"].value is not None


def test_audit_response_is_committed_before_parsing_and_is_owner_scoped(review_store, monkeypatch):
    import base64

    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_audit import response_capture

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("合成.xlsx", sample())},
    ).json()["files"][0]
    raw = b'{"usage":{"total_tokens":12},"choices":[]}'

    def fake(messages, schema, tokens, **_model_kwargs):
        response_capture()(raw, 200, "synthetic-req")
        return LlmAssistResult(
            used_llm=True,
            provider="openai",
            model="synthetic-model",
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:C4",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "fixture",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    result = client.post(
        url + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert result.status_code == 200, result.text
    assert result.json()["actual_model_providers"] == ["openai"]
    assert result.json()["input_summaries"][0]["model"] == "synthetic-model"
    assert result.json()["structure_map_source"] == "program_observation_not_sent_to_model"
    with review_store.engine.connect() as conn:
        persisted = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        ).scalar_one()
    record = json.loads(persisted)["model_audit"][0]
    assert record["state"] == "answered_valid" and record["request_id"] == "synthetic-req"
    assert base64.b64decode(record["response_base64"]) == raw
    assert record["usage"] == {"total_tokens": 12}
    assert record["classification_version"] == item["version"]
    assert "Authorization" not in persisted
    review_store.actor["tenant"] = 2
    assert client.get(url).status_code == 404


def test_audit_write_failure_blocks_replay(review_store, monkeypatch):
    from fastapi import HTTPException

    from app.application.reviewed_excel_audit import response_capture

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("合成.xlsx", sample())},
    ).json()["files"][0]
    real_cas = routes._classification_cas

    def fail_response(db, run, old, state):
        if state.get("model_audit", []) and state["model_audit"][-1]["state"] == "streaming":
            raise HTTPException(status_code=409, detail="synthetic write failure")
        return real_cas(db, run, old, state)

    monkeypatch.setattr(routes, "_classification_cas", fail_response)
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        calls.append(1)
        response_capture()(b'{"choices":[]}', 200, "synthetic-req")
        raise AssertionError("must stop on failed audit")

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/analyze"
    data = {"version": item["version"], "sample_authorized": "true"}
    assert client.post(url, data=data).status_code == 409
    assert client.post(url, data=data).status_code == 409
    assert len(calls) == 1
    with review_store.engine.connect() as conn:
        persisted = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        ).scalar_one()
    assert json.loads(persisted)["model_audit"][-1]["state"] == "sent"


def test_completed_invalid_response_is_counted_and_next_request_retries_without_extra_consent(
    review_store, monkeypatch
):
    from app.application.elt.errors import ReviewedExcelError
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_audit import response_capture

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    monkeypatch.setenv("FHD_TEMPLATE_CLASSIFICATION_MAX_CALLS", "2")
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("合成.xlsx", large_quotation(rows=4001))},
    ).json()["files"][0]
    calls = []

    def fake(messages, schema, tokens, **_model_kwargs):
        calls.append(1)
        response_capture()(b'{"choices":[],"usage":{"total_tokens":1}}', 200, "synthetic")
        if len(calls) > 1:
            raise ReviewedExcelError("synthetic incomplete")
        return LlmAssistResult(
            used_llm=True,
            data={
                "regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:A1",
                        "labels": ["quotation"],
                        "evidence": [{"sheet": "报价", "cell": "A1"}],
                        "dependencies": [],
                        "reason": "fixture",
                    }
                ]
            },
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    sent = []
    complete = routes._classify_semantic_batch

    def spy(*args, **kwargs):
        if not kwargs.get("prepare_only"):
            sent.append(kwargs.get("repair"))
        return complete(*args, **kwargs)

    monkeypatch.setattr(routes, "_classify_semantic_batch", spy)
    base = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    form = {"version": item["version"], "sample_authorized": "true"}
    assert client.post(base + "/analyze", data=form).status_code == 200
    # An answered but invalid batch is a known outcome: it queues a repair round, not a lock.
    rejected = client.post(base + "/analyze", data=form)
    assert rejected.status_code == 200 and rejected.json()["phase"] == "paused"
    assert rejected.json()["repair"] == {
        "round": 1,
        "max_rounds": 2,
        "reason": "synthetic incomplete",
    }
    checkpoint = client.get(base).json()["checkpoint"]
    assert checkpoint["phase"] == "paused" and checkpoint["completed"] == 1
    assert checkpoint["calls_in_round"] == 2 and len(calls) == 2
    second = client.post(base + "/analyze", data=form)
    assert second.status_code == 200 and second.json()["repair"]["round"] == 2
    assert sent[-1][0]["role"] == "assistant" and "synthetic incomplete" in sent[-1][1]["content"]
    exhausted = client.post(base + "/analyze", data=form)
    assert exhausted.status_code == 422 and len(calls) == 4
    assert exhausted.json()["detail"]["outcome"] == "answered_invalid"
    assert exhausted.json()["detail"]["retryable"] is False
    assert client.get(base).json()["checkpoint"]["phase"] == "failed"
    # After the bound it fails closed with the reason and sends nothing more.
    closed = client.post(base + "/analyze", data=form)
    assert closed.status_code == 422 and "synthetic incomplete" in closed.text and len(calls) == 4
    audit = json.loads(
        review_store.engine.connect()
        .execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        )
        .scalar_one()
    )["model_audit"]
    assert [r.get("outcome") for r in audit[1:]] == ["answered_invalid"] * 3


def test_archived_model_slice_can_be_selected_for_template_without_coordinate_confirmation(
    review_store, monkeypatch
):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_audit import response_capture

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO elt_archive_quotas (tenant_id, limit_bytes, reserved_bytes) VALUES (1, 1000000, 0)"
            )
        )
    body = sample()
    client = review_store.client
    archived = client.post(
        "/api/templates/reviewed-excel/archive-classify",
        data={"expected_actor": "1:7", "request_key": "synthetic-auto-flow"},
        files={"file": ("合成.xlsx", body)},
    )
    assert archived.status_code == 200, archived.text
    item = archived.json()

    def fake(messages, schema, tokens, **_model_kwargs):
        data = synthetic_document_answer(json.loads(messages[1]["content"]))
        response_capture()(
            json.dumps({"choices": [], "usage": {}}, ensure_ascii=False).encode(), 200, "synthetic"
        )
        return LlmAssistResult(used_llm=True, model="synthetic", provider="synthetic", data=data)

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    path = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    analyzed = client.post(
        path + "/analyze",
        data={"version": item["version"], "sample_authorized": "true", "auto_group": "true"},
    )
    assert analyzed.status_code == 200, analyzed.text
    latest = analyzed.json()
    assert not latest["confirmed"]
    slices = client.get(path + "/auto-slices/" + latest["version"])
    assert slices.status_code == 200 and len(slices.json()["slices"]) == 1
    params = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": latest["version"],
        "auto_slice_index": "0",
    }
    preview = client.post(
        "/api/templates/reviewed-excel/preview", data=params, files={"file": ("合成.xlsx", body)}
    )
    assert preview.status_code == 200, preview.text
    review = preview.json()
    assert review["selected_region"]["selection_basis"] == "model_group"
    assert review["selected_region"]["archive_version_id"]
    candidate = review["proposal"]["candidates"][0]
    saved = client.post(
        "/api/templates/reviewed-excel/save",
        data={
            "review_id": review["review_id"],
            "proposal_version": review["proposal"]["version"],
            "candidate_id": candidate["id"],
            "selections": json.dumps(candidate["clear"]),
            "name": "合成模板",
            "publish_to_tenant": "true",
        },
    )
    assert saved.status_code == 200, saved.text
    template_id = saved.json()["template_id"].split(":")[-1]
    output = client.get("/api/templates/reviewed-excel/" + template_id + "/download")
    assert output.status_code == 200
    assert load_workbook(BytesIO(output.content)).sheetnames == ["报价"]
    assert client.get(path).json()["versions"][-1]["confirmed"] is False
    review_store.actor["tenant"] = 2
    assert (
        client.post(
            "/api/templates/reviewed-excel/preview",
            data={**params, "expected_actor": "2:7"},
            files={"file": ("合成.xlsx", body)},
        ).status_code
        == 404
    )


def test_auto_slice_blocks_unassigned_cells_until_the_model_allows_them(review_store, monkeypatch):
    """Unassigned cells stop slicing unless the model itself says the documents can be sliced."""
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("合成.xlsx", sample())},
    ).json()["files"][0]
    base = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"

    def incomplete(messages, schema, tokens, **_model_kwargs):
        return LlmAssistResult(
            used_llm=True,
            model="synthetic",
            data={
                "physical_regions": [
                    {
                        "sheet": "报价",
                        "range": "A1:C1",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "仅分类首格，其余原件不可静默遗漏",
                    }
                ],
                "logical_documents": [
                    {
                        "document_id": "only-first",
                        "fragments": [{"sheet": "报价", "range": "A1:C1"}],
                    }
                ],
                "layout_references": [],
            },
        )

    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete", incomplete
    )
    response = client.post(
        base + "/analyze", data={"version": item["version"], "sample_authorized": "true"}
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["coverage"][0]["unassigned"]
    endpoint = base + "/auto-slices/" + result["version"]
    listing = client.get(endpoint)
    assert listing.status_code == 400 and "完整覆盖" in listing.text
    download = client.get(endpoint + "/0")
    assert download.status_code == 400 and "完整覆盖" in download.text


@pytest.mark.parametrize(
    "fault", ["off", "missing_provider", "unconfigured_provider", "resolution_error"]
)
def test_unsent_model_configuration_does_not_lock_classification(review_store, monkeypatch, fault):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_audit import ModelRequestNotSent, response_capture

    monkeypatch.setenv("FHD_ELT_LLM", "off" if fault == "off" else "on")
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete",
        review_store.platform_complete,
    )

    async def unavailable(*args, **kwargs):
        raise ModelRequestNotSent("synthetic account route unavailable")

    provider = (
        None
        if fault == "missing_provider"
        else SimpleNamespace(
            is_configured=fault != "unconfigured_provider", chat_completion=unavailable
        )
    )
    monkeypatch.setattr(
        "app.application.elt.llm_session_provider.current_owner_market_provider",
        lambda **_: provider,
    )
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("synthetic.xlsx", sample())},
    ).json()["files"][0]
    base = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    form = {"version": item["version"]}
    failed = client.post(base + "/analyze", data=form)
    assert failed.status_code == 503, failed.text
    assert failed.json()["detail"]["code"] == "model_configuration_error"
    checkpoint = client.get(base).json()["checkpoint"]
    assert checkpoint["phase"] == "ready" and checkpoint["calls_in_round"] == 0
    with review_store.engine.connect() as conn:
        state = json.loads(
            conn.execute(
                text("SELECT draft_json FROM elt_runs WHERE id=:id"),
                {"id": item["classification_id"]},
            ).scalar_one()
        )
    assert state["model_audit"][-1]["state"] == "not_sent"

    def repaired(messages, schema, tokens, **kwargs):
        response_capture()(b'{"choices":[]}', 200, "synthetic")
        sheet = json.loads(messages[1]["content"])["cells"][0]["sheet"]
        return LlmAssistResult(
            used_llm=True,
            provider="platform",
            model="synthetic",
            data={
                "regions": [
                    {
                        "sheet": sheet,
                        "range": "A1:C4",
                        "labels": ["unknown"],
                        "evidence": [],
                        "dependencies": [],
                        "reason": "synthetic repaired response",
                    }
                ],
            },
        )

    monkeypatch.setenv("FHD_ELT_LLM", "on")
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete", repaired
    )
    retry = client.post(base + "/analyze", data=form)
    assert retry.status_code == 200, retry.text


@pytest.mark.parametrize(
    "budget_version", [None, "previous-budget", "missing-plan", "tampered-plan"]
)
def test_checkpoint_budget_change_is_409_preserving_original_audit(
    review_store, monkeypatch, budget_version
):
    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("synthetic.xlsx", large_quotation())},
    ).json()["files"][0]
    calls = []

    def unknown(*args, **_model_kwargs):
        calls.append(1)
        raise ValueError("synthetic unknown outcome")

    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_platform_complete", unknown
    )
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/analyze"
    data = {"version": item["version"], "sample_authorized": "true"}
    assert client.post(url, data=data).status_code == 503
    with review_store.engine.begin() as conn:
        raw = conn.execute(
            text("SELECT draft_json FROM elt_runs WHERE id=:id"), {"id": item["classification_id"]}
        ).scalar_one()
        state = json.loads(raw)
        if budget_version == "missing-plan":
            state["analysis_checkpoint"]["phase"] = "ready"
            state["analysis_checkpoint"].pop("coordinate_plan")
        elif budget_version == "tampered-plan":
            state["analysis_checkpoint"]["phase"] = "ready"
            state["analysis_checkpoint"]["coordinate_plan"][0][0][1] = "Z9999"
        elif budget_version is None:
            state["analysis_checkpoint"].pop("budget_version")
        else:
            state["analysis_checkpoint"]["budget_version"] = budget_version
        original = json.dumps(state, ensure_ascii=False)
        conn.execute(
            text("UPDATE elt_runs SET draft_json=:draft WHERE id=:id"),
            {"draft": original, "id": item["classification_id"]},
        )
    result = client.post(
        url, data={**data, "continue_authorized": "true", "retry_authorized": "true"}
    )
    assert result.status_code == 409
    assert (
        "坐标计划" if budget_version in {"missing-plan", "tampered-plan"} else "预算版本"
    ) in result.json()["detail"]
    assert len(calls) == 1
    with review_store.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT draft_json FROM elt_runs WHERE id=:id"),
                {"id": item["classification_id"]},
            ).scalar_one()
            == original
        )


def candidate_form(client, body):
    result = client.post(
        "/api/templates/reviewed-excel/classify",
        files={"files": ("synthetic.xlsx", body)},
        data={"expected_actor": "1:7"},
    ).json()["files"][0]
    labels = [
        {"sheet": sheet["sheet"], "range": region["range"], "labels": region["labels"]}
        for sheet in result["sheets"]
        for region in sheet["regions"]
    ]
    confirmed = client.post(
        f"/api/templates/reviewed-excel/classifications/{result['classification_id']}/confirm",
        data={"version": result["version"], "labels_json": json.dumps(labels)},
    ).json()
    return {
        "expected_actor": "1:7",
        "use_login_notice": "true",
        "classification_id": result["classification_id"],
        "classification_version": confirmed["version"],
        "region_sheet": confirmed["sheets"][0]["sheet"],
        "region_range": confirmed["sheets"][0]["regions"][0]["range"],
    }


@pytest.mark.parametrize("not_sent", [False, True])
def test_required_model_failure_has_no_success_or_saved_rule_candidates(
    account_session_client, review_store, monkeypatch, not_sent
):
    from unittest.mock import Mock

    from app.application.elt.errors import ReviewedExcelError
    from app.application.reviewed_excel_audit import ModelRequestNotSent

    client, _, _ = account_session_client
    fault = (
        ModelRequestNotSent("平台模型尚未配置")
        if not_sent
        else ReviewedExcelError("模型响应不完整；未自动重试")
    )
    send = Mock(side_effect=fault)
    monkeypatch.setattr(routes, "refine_proposal", send)
    body = sample()
    form = candidate_form(client, body)
    response = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", body)},
        data=form,
    )
    assert response.status_code == 503, response.text
    result = response.json()
    assert "success" not in result and "proposal" not in result
    assert result["detail"]["code"] == (
        "model_configuration_error" if not_sent else "model_processing_failed"
    )
    assert result["detail"]["retryable"] is not_sent
    assert result["detail"]["outcome_unknown"] is not not_sent
    send.assert_called_once()
    retried = client.post(
        "/api/templates/reviewed-excel/preview", files={"file": ("synthetic.xlsx", body)}, data=form
    )
    assert retried.status_code == (503 if not_sent else 409), retried.text
    assert send.call_count == (2 if not_sent else 1)
    with review_store.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM elt_runs WHERE target_type='template_review'")
            ).scalar_one()
            == 0
        )


def synthetic_candidate_result(*_args, **_kwargs):
    from app.application.elt.llm_assist_runtime import LlmAssistResult

    return LlmAssistResult(
        used_llm=True,
        provider="platform",
        model="mimo-v2.6-flash",
        data=(
            {"clear": [], "reason": "synthetic audit"}
            if _args and _args[0][0]["content"].startswith("Independently audit")
            else {"candidates": [{"clear": [], "reason": "synthetic"} for _ in range(3)]}
        ),
    )


@pytest.mark.parametrize("not_sent", [False, True])
def test_refine_claim_releases_only_unsent_and_blocks_unknown_direct_replay(
    account_session_client, monkeypatch, not_sent
):
    from unittest.mock import Mock

    from app.application.elt.errors import ReviewedExcelError
    from app.application.reviewed_excel_audit import ModelRequestNotSent

    client, _, _ = account_session_client
    body = sample()
    form = candidate_form(client, body)
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_llm_complete", synthetic_candidate_result
    )
    preview = client.post(
        "/api/templates/reviewed-excel/preview", files={"file": ("synthetic.xlsx", body)}, data=form
    ).json()
    payload = {
        "review_id": preview["review_id"],
        "parent_version": preview["proposal"]["version"],
        "feedback": "synthetic change",
        "use_login_notice": "true",
    }
    fault = (
        ModelRequestNotSent("synthetic unsent")
        if not_sent
        else ReviewedExcelError("synthetic invalid response")
    )
    model = Mock(side_effect=fault)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    first = client.post("/api/templates/reviewed-excel/refine", data=payload)
    assert first.status_code == 503, first.text
    second = client.post("/api/templates/reviewed-excel/refine", data=payload)
    assert second.status_code == (503 if not_sent else 409), second.text
    assert model.call_count == (2 if not_sent else 1)
    history = client.get(f"/api/templates/reviewed-excel/reviews/{preview['review_id']}").json()
    assert history["status"] == (
        "template_review_ready" if not_sent else "template_review_model_pending"
    )
    assert len(history["versions"]) == len(preview["versions"])
    initial_replay = client.post(
        "/api/templates/reviewed-excel/preview", files={"file": ("synthetic.xlsx", body)}, data=form
    )
    assert initial_replay.status_code == (200 if not_sent else 409), initial_replay.text
    assert model.call_count == (2 if not_sent else 1)


def test_preview_render_failure_records_answered_call_and_allows_regeneration(
    account_session_client, monkeypatch
):
    from unittest.mock import Mock

    client, _, _ = account_session_client
    workbook = load_workbook(BytesIO(sample()))
    workbook.copy_worksheet(workbook.active).title = "第二"
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    body = stream.getvalue()
    form = candidate_form(client, body)
    model = Mock(side_effect=synthetic_candidate_result)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    with monkeypatch.context() as failure:
        failure.setattr(
            routes,
            "_build_candidate_previews",
            Mock(side_effect=RuntimeError("synthetic-private-render-fault")),
        )
        first = client.post(
            "/api/templates/reviewed-excel/preview",
            files={"file": ("synthetic.xlsx", body)},
            data=form,
        )
    assert first.status_code == 500
    second = client.post(
        "/api/templates/reviewed-excel/preview", files={"file": ("synthetic.xlsx", body)}, data=form
    )
    assert second.status_code == 200 and model.call_count == 4
    # A separate document remains processable; a lost successful response reuses its stored result.
    other = {**form, "region_sheet": "第二"}
    saved = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", body)},
        data=other,
    )
    assert saved.status_code == 200, saved.text
    replay = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", body)},
        data=other,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["review_id"] == saved.json()["review_id"] and model.call_count == 6


def test_document_review_has_three_model_candidates_and_unchanged_scoped_original(
    account_session_client, review_store, monkeypatch
):
    from unittest.mock import Mock

    client, _, _ = account_session_client
    workbook = load_workbook(BytesIO(sample()))
    workbook.copy_worksheet(workbook.active).title = "第二"
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    body = stream.getvalue()
    form = candidate_form(client, body)
    model = Mock(side_effect=synthetic_candidate_result)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    first = client.post(
        "/api/templates/reviewed-excel/preview", files={"file": ("synthetic.xlsx", body)}, data=form
    ).json()
    second = client.post(
        "/api/templates/reviewed-excel/preview",
        files={"file": ("synthetic.xlsx", body)},
        data={**form, "region_sheet": "第二"},
    ).json()
    assert first["review_id"] != second["review_id"] and model.call_count == 4
    for response, sheet in [(first, form["region_sheet"]), (second, "第二")]:
        proposal = response["proposal"]
        assert proposal["model"]["status"] == "returned"
        assert len(proposal["candidates"]) == len(proposal["result_previews"]) == 3
        assert [preview["candidate_id"] for preview in proposal["result_previews"]] == [
            candidate["id"] for candidate in proposal["candidates"]
        ]
        path = f"/api/templates/reviewed-excel/reviews/{response['review_id']}"
        with review_store.engine.connect() as db:
            source_path = db.execute(
                text(
                    "SELECT storage_path FROM elt_uploads JOIN elt_runs ON elt_runs.upload_id=elt_uploads.id WHERE elt_runs.id=:id"
                ),
                {"id": response["review_id"]},
            ).scalar_one()
        original = Path(source_path).read_bytes()
        assert hashlib.sha256(original).hexdigest() == response["sha256"]
        source = load_workbook(BytesIO(original), data_only=False)
        try:
            assert source.sheetnames == [sheet]
            assert source[sheet]["B2"].value == "示例客户" and source[sheet]["C3"].value == "=B3*2"
        finally:
            source.close()
        assert client.get(path).json()["selected_region"] == response["selected_region"]
    first_path = f"/api/templates/reviewed-excel/reviews/{first['review_id']}"
    second_path = f"/api/templates/reviewed-excel/reviews/{second['review_id']}"
    feedback = client.post(
        "/api/templates/reviewed-excel/refine",
        data={
            "review_id": first["review_id"],
            "parent_version": first["proposal"]["version"],
            "feedback": "只调整第一份模板",
            "current": "[]",
            "use_login_notice": "true",
        },
    )
    assert feedback.status_code == 200, feedback.text
    assert len(client.get(first_path).json()["versions"]) == len(first["versions"]) + 1
    assert client.get(second_path).json()["versions"] == second["versions"]
    revised = feedback.json()["proposal"]
    save = {
        "review_id": first["review_id"],
        "proposal_version": revised["version"],
        "candidate_id": "original",
        "selections": "[]",
        "name": "第一份模板",
        "publish_to_tenant": "true",
    }
    assert client.post("/api/templates/reviewed-excel/save", data=save).status_code == 409
    saved = client.post(
        "/api/templates/reviewed-excel/save",
        data={**save, "candidate_id": revised["candidates"][0]["id"]},
    )
    assert saved.status_code == 200, saved.text
    assert client.get(first_path).json()["status"] == "template_review_saved"
    assert client.get(second_path).json()["status"] == "template_review_ready"
    review_store.actor["id"] = 8
    assert client.get(first_path).status_code == 404


def saved_model_review(client, monkeypatch):
    body = sample()
    form = candidate_form(client, body)
    monkeypatch.setattr(
        "app.application.reviewed_excel_template._template_llm_complete", synthetic_candidate_result
    )
    result = client.post(
        "/api/templates/reviewed-excel/preview", files={"file": ("synthetic.xlsx", body)}, data=form
    ).json()
    saved = client.post(
        "/api/templates/reviewed-excel/save",
        data={
            "review_id": result["review_id"],
            "proposal_version": result["proposal"]["version"],
            "candidate_id": result["proposal"]["candidates"][0]["id"],
            "selections": "[]",
            "name": "已存模板",
            "publish_to_tenant": "true",
        },
    )
    assert saved.status_code == 200, saved.text
    return result, saved.json()


def stored_row_snapshot(connection, table_name, row_id):
    from sqlalchemy import MetaData, Table, select

    table = Table(table_name, MetaData(), autoload_with=connection)
    projection = select(*table.columns).where(table.c.id == row_id).limit(1)
    return dict(connection.execute(projection).mappings().one())


@pytest.mark.parametrize("restricted", [False, True])
def test_saved_review_refinement_forks_immutable_version_and_replays_canonical_child(
    account_session_client, review_store, monkeypatch, restricted
):
    from unittest.mock import Mock

    client, _, _ = account_session_client
    parent, saved = saved_model_review(client, monkeypatch)
    parent_id = parent["review_id"]
    template_id = int(str(saved["template_id"]).rsplit(":", 1)[-1])
    with review_store.engine.begin() as db:
        if restricted:
            summary = json.loads(
                db.execute(
                    text("SELECT summary_json FROM elt_runs WHERE id=:id"), {"id": parent_id}
                ).scalar_one()
            )
            summary["usage_restrictions"] = [
                "仅供数据/模板测试；打印版式未验证，不得发布到企业模板库"
            ]
            db.execute(
                text("UPDATE elt_runs SET summary_json=:summary WHERE id=:id"),
                {"summary": json.dumps(summary), "id": parent_id},
            )
        before = stored_row_snapshot(db, "elt_runs", parent_id)
        template_before = stored_row_snapshot(db, "templates", template_id)
        template_bytes = Path(template_before["original_file_path"]).read_bytes()
    payload = {
        "review_id": parent_id,
        "parent_version": parent["proposal"]["version"],
        "current": "[]",
        "feedback": "只调整这份已保存模板",
        "use_login_notice": "true",
    }
    concurrent = []

    def model_reply(*args, **kwargs):
        concurrent.append(client.post("/api/templates/reviewed-excel/refine", data=payload))
        return synthetic_candidate_result(*args, **kwargs)

    model = Mock(side_effect=model_reply)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    response = client.post("/api/templates/reviewed-excel/refine", data=payload)
    assert response.status_code == 200, response.text
    child = response.json()
    assert child["review_id"] != parent_id and child["parent_review_id"] == parent_id
    assert child["parent_version"] == parent["proposal"]["version"]
    assert all(item.status_code == 409 for item in concurrent) and model.call_count == 2
    replay = client.post("/api/templates/reviewed-excel/refine", data=payload)
    assert replay.status_code == 200, replay.text
    assert (
        replay.json()["review_id"] == child["review_id"]
        and replay.json()["proposal"] == child["proposal"]
    )
    assert replay.json()["replayed"] and model.call_count == 2
    child_history = client.get(f"/api/templates/reviewed-excel/reviews/{child['review_id']}").json()
    assert child_history["status"] == "template_review_ready" and not child_history["receipt"]
    assert child_history["selected_region"] == parent["selected_region"]
    assert child_history["revision_parent"] == {
        "review_id": parent_id,
        "proposal_version": parent["proposal"]["version"],
        "template_id": saved["template_id"],
    }
    assert bool(child_history["usage_restrictions"]) is restricted
    save = {
        "review_id": child["review_id"],
        "proposal_version": child["proposal"]["version"],
        "candidate_id": child["proposal"]["candidates"][0]["id"],
        "selections": "[]",
        "name": "模板新修订",
        "private_intake": "true",
    }
    assert (
        client.post("/api/templates/reviewed-excel/save", data=save).status_code == 409
    )  # New revision requires its own explicit intake preview.
    saved_child = client.post(
        "/api/templates/reviewed-excel/save",
        data={**save, "private_intake": "false", "publish_to_tenant": "true"},
    )
    assert saved_child.status_code == (409 if restricted else 200), saved_child.text
    with review_store.engine.connect() as db:
        assert stored_row_snapshot(db, "elt_runs", parent_id) == before
        template_after = stored_row_snapshot(db, "templates", template_id)
        assert template_after == template_before
        assert Path(template_after["original_file_path"]).read_bytes() == template_bytes
        assert db.execute(text("SELECT count(*) FROM templates")).scalar_one() == (
            1 if restricted else 2
        )
    assert (
        client.post(
            "/api/templates/reviewed-excel/refine", data={**payload, "parent_version": "stale"}
        ).status_code
        == 409
    )
    review_store.actor["id"] = 8
    assert client.post("/api/templates/reviewed-excel/refine", data=payload).status_code in {
        403,
        404,
    }
    assert model.call_count == 2


@pytest.mark.parametrize("not_sent", [False, True])
def test_saved_review_refinement_failure_keeps_parent_and_deduplicates_child(
    account_session_client, review_store, monkeypatch, not_sent
):
    from unittest.mock import Mock

    from app.application.elt.errors import ReviewedExcelError
    from app.application.reviewed_excel_audit import ModelRequestNotSent

    client, _, _ = account_session_client
    parent, _ = saved_model_review(client, monkeypatch)
    parent_id = parent["review_id"]
    with review_store.engine.connect() as db:
        before = stored_row_snapshot(db, "elt_runs", parent_id)
    model = Mock(
        side_effect=ModelRequestNotSent("synthetic unsent")
        if not_sent
        else ReviewedExcelError("synthetic incomplete model output")
    )
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    payload = {
        "review_id": parent_id,
        "parent_version": parent["proposal"]["version"],
        "current": "[]",
        "feedback": "修改本模板",
        "use_login_notice": "true",
    }
    first = client.post("/api/templates/reviewed-excel/refine", data=payload)
    assert first.status_code == 503, first.text
    replay = client.post("/api/templates/reviewed-excel/refine", data=payload)
    assert replay.status_code == (503 if not_sent else 409), replay.text
    assert model.call_count == (2 if not_sent else 1)
    with review_store.engine.connect() as db:
        assert stored_row_snapshot(db, "elt_runs", parent_id) == before
        children = db.execute(
            text(
                "SELECT status, summary_json FROM elt_runs WHERE target_type='template_review' AND id<>:id"
            ),
            {"id": parent_id},
        ).all()
    assert len(children) == 1 and children[0][0] == (
        "template_review_ready" if not_sent else "template_review_model_pending"
    )
    assert json.loads(children[0][1])["revision_parent"]["review_id"] == parent_id


def test_saved_refinement_concurrent_initial_insert_elects_one_child_and_model_call(
    account_session_client, review_store, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from unittest.mock import Mock

    from sqlalchemy.orm import Session

    from app.db.models.elt import EltRun

    client, _, _ = account_session_client
    parent, _ = saved_model_review(client, monkeypatch)
    payload = {
        "review_id": parent["review_id"],
        "parent_version": parent["proposal"]["version"],
        "current": "[]",
        "feedback": "并发的同一模板修改",
        "use_login_notice": "true",
    }
    barrier = Barrier(2)
    original_get = Session.get

    def concurrent_missing_child(session, entity, ident, *args, **kwargs):
        result = original_get(session, entity, ident, *args, **kwargs)
        if entity is EltRun and ident != parent["review_id"] and result is None:
            barrier.wait(timeout=10)
        return result

    model = Mock(side_effect=synthetic_candidate_result)
    monkeypatch.setattr(Session, "get", concurrent_missing_child)
    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    with TestClient(client.app) as left, TestClient(client.app) as right:
        left.cookies.update(client.cookies)
        right.cookies.update(client.cookies)
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(
                executor.map(
                    lambda target: target.post(
                        "/api/templates/reviewed-excel/refine", data=payload
                    ),
                    [left, right],
                )
            )
    assert all(reply.status_code in {200, 409} for reply in replies), [
        reply.text for reply in replies
    ]
    successful = [reply.json() for reply in replies if reply.status_code == 200]
    assert successful and len({reply["review_id"] for reply in successful}) == 1
    assert model.call_count == 2
    with review_store.engine.connect() as db:
        assert (
            db.execute(
                text("SELECT count(*) FROM elt_runs WHERE target_type='template_review'")
            ).scalar_one()
            == 2
        )


def test_initial_model_can_clear_business_notes_without_clearing_formulas(monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import make_proposals, refine_proposal

    cells = [
        {"sheet": "出货", "cell": "A1", "value": "备注", "kind": "review"},
        {"sheet": "出货", "cell": "B1", "value": "客户本次特殊要求", "kind": "review"},
        {"sheet": "出货", "cell": "C1", "value": "=1+1", "kind": "formula"},
    ]
    review = {"sha256": "a" * 64, "sheets": ["出货"], "cells": cells, "sheet_overview": []}
    plan = {
        "clear": [{"sheet": "出货", "cell": "B1"}, {"sheet": "出货", "cell": "C1"}],
        "reason": "清理实例",
    }

    def model(messages, *_args, **_kwargs):
        if messages[0]["content"].startswith("Independently audit"):
            return LlmAssistResult(used_llm=True, data={"clear": [], "reason": "复核"})
        return LlmAssistResult(used_llm=True, data={"candidates": [plan, plan, plan]})

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    result = refine_proposal(
        review, make_proposals(review)["version"], "生成候选", owner_id=7, initial=True
    )
    assert result["candidates"][0]["clear"] == [{"sheet": "出货", "cell": "B1"}]
    assert result["protected"] == [{"sheet": "出货", "cell": "C1"}]


def test_sparse_model_plan_asks_the_model_once_about_instance_cells(monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_template import make_proposals, refine_proposal

    cells = [
        {"sheet": "出货", "cell": f"A{index}", "value": f"货品{index}", "kind": "review"}
        for index in range(1, 11)
    ]
    cells.append({"sheet": "出货", "cell": "B1", "value": "=A1", "kind": "formula"})
    review = {"sha256": "a" * 64, "sheets": ["出货"], "cells": cells, "sheet_overview": []}
    version = make_proposals(review)["version"]
    sent = []
    sparse = {"clear": [{"sheet": "出货", "cell": "A1"}], "reason": "只清备注"}
    full = {"clear": [{"sheet": "出货", "cell": f"A{i}"} for i in range(1, 11)], "reason": "实例"}

    def fake(messages, *_args, **_kwargs):
        sent.append(messages)
        if messages[0]["content"].startswith("Independently audit"):
            return LlmAssistResult(used_llm=True, data={"clear": [], "reason": "synthetic audit"})
        plan = sparse if len(sent) == 1 else full
        return LlmAssistResult(used_llm=True, data={"candidates": [plan, plan, plan]})

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", fake)
    output = refine_proposal(review, version, "生成候选", owner_id=7, initial=True)
    assert {item["cell"] for item in output["candidates"][0]["clear"]} == {
        f"A{index}" for index in range(1, 11)
    }
    assert len(sent) == 2 and "仍保留 9 个" in sent[1][-1]["content"]

    # The model keeps its sparse plan: nothing is filled in locally and nothing fails.
    sent.clear()
    full = sparse
    kept = refine_proposal(review, version, "生成候选", owner_id=7, initial=True)
    assert kept["candidates"][0]["clear"] == sparse["clear"] and len(sent) == 3


def _unknown_outcome_run(review_store, monkeypatch):
    from app.application.reviewed_excel_audit import current_call_id

    monkeypatch.setenv("FHD_TEMPLATE_LLM_PROVIDER", "mimo")
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("合成.xlsx", sample())},
    ).json()["files"][0]
    keys = []

    def fake(messages, schema, tokens, **_model_kwargs):
        keys.append(current_call_id())
        raise ValueError("合成连接中断")

    monkeypatch.setattr("app.application.reviewed_excel_template._template_platform_complete", fake)
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    data = {"version": item["version"], "sample_authorized": "true"}
    assert client.post(url + "/analyze", data=data).status_code == 503

    def audit():
        with review_store.engine.connect() as conn:
            persisted = conn.execute(
                text("SELECT draft_json FROM elt_runs WHERE id=:id"),
                {"id": item["classification_id"]},
            ).scalar_one()
        return json.loads(persisted)["model_audit"]

    return client, url, data, keys, audit


def test_unknown_outcome_stays_locked_without_market_recovery(review_store, monkeypatch):
    client, url, data, keys, audit = _unknown_outcome_run(review_store, monkeypatch)

    async def unsupported(*_args):
        return {"supported": False}

    monkeypatch.setattr(routes, "_lookup_market_call", unsupported)
    locked = client.post(url + "/analyze", data=data)
    assert locked.status_code == 409 and "明确授权" in locked.text
    assert len(keys) == 1 and audit()[-1]["state"] == "unknown"


def test_market_confirmed_recovery_resends_with_the_same_key(review_store, monkeypatch):
    client, url, data, keys, audit = _unknown_outcome_run(review_store, monkeypatch)

    async def not_found(*_args):
        return {"supported": True, "state": "not_found"}

    monkeypatch.setattr(routes, "_lookup_market_call", not_found)
    assert client.post(url + "/analyze", data=data).status_code == 503
    records = audit()
    assert len(keys) == 2 and keys[0] == keys[1] == records[-1]["call_id"]
    assert len(records) == 1 and records[-1]["attempts"] == 2


def test_user_authorized_abandon_unlocks_one_new_call(review_store, monkeypatch):
    client, url, data, keys, audit = _unknown_outcome_run(review_store, monkeypatch)
    digest = audit()[-1]["request_sha256"]
    form = {"version": data["version"], "request_sha256": digest}
    refused = client.post(url + "/analyze/abandon", data={**form, "confirm": "yes"})
    assert refused.status_code == 400
    done = client.post(url + "/analyze/abandon", data={**form, "confirm": "abandon_unknown_call"})
    assert done.status_code == 200, done.text
    assert done.json()["possible_duplicate_charge"] is True
    assert client.post(url + "/analyze", data=data).status_code == 503
    records = audit()
    assert [r["state"] for r in records] == ["abandoned", "unknown"]
    assert records[0]["abandoned_by"] == "user:7" and keys[0] != keys[1]


def test_unknown_preview_claim_locks_until_the_user_abandons_it(review_store, monkeypatch):
    from app.application.reviewed_excel_audit import current_call_id

    wb = Workbook()
    ws = wb.active
    ws.title = "生产单"
    for row in [["生产单"], ["工序", "说明"], ["切割", "合成说明"], ["焊接", "合成说明"]]:
        ws.append(row)
    output = BytesIO()
    wb.save(output)
    body = output.getvalue()
    with review_store.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO elt_archive_quotas (tenant_id, limit_bytes, reserved_bytes) VALUES (1, 1000000, 0)"
            )
        )
    client = review_store.client
    item = client.post(
        "/api/templates/reviewed-excel/archive-classify",
        data={"expected_actor": "1:7", "request_key": "synthetic-claim"},
        files={"file": ("生产单.xlsx", body)},
    ).json()
    labels = [
        {"sheet": "生产单", "range": r["range"], "labels": r["labels"]}
        for r in item["sheets"][0]["regions"]
    ]
    confirmed = client.post(
        f"/api/templates/reviewed-excel/classifications/{item['classification_id']}/confirm",
        data={"version": item["version"], "labels_json": json.dumps(labels)},
    ).json()
    keys = []

    def lost(*_args, **_kwargs):
        keys.append(current_call_id())
        raise ValueError("合成连接中断")

    monkeypatch.setattr(routes, "refine_proposal", lost)

    async def unsupported(*_args):
        return {"supported": False}

    monkeypatch.setattr(routes, "_lookup_market_call", unsupported)
    preview = {
        "expected_actor": "1:7",
        "classification_id": item["classification_id"],
        "classification_version": confirmed["version"],
        "region_sheet": "生产单",
        "region_range": labels[0]["range"],
    }

    def send():
        return client.post(
            "/api/templates/reviewed-excel/preview",
            data=preview,
            files={"file": ("生产单.xlsx", body)},
        )

    assert send().status_code == 503
    assert send().status_code == 409 and len(keys) == 1 and keys[0]
    url = f"/api/templates/reviewed-excel/classifications/{item['classification_id']}"
    unsettled = client.get(url).json()["unsettled_candidate_requests"]
    assert [claim["state"] for claim in unsettled] == ["unknown"]
    abandoned = client.post(
        url + "/analyze/abandon",
        data={
            "version": confirmed["version"],
            "candidate_key": unsettled[0]["candidate_key"],
            "confirm": "abandon_unknown_call",
        },
    )
    assert abandoned.status_code == 200, abandoned.text
    assert send().status_code == 503 and len(keys) == 2 and keys[0] != keys[1]


@pytest.mark.parametrize(
    "second_status, expected",
    [("not_sent", "retryable"), ("unknown", "unknown"), ("sent", "unknown")],
)
def test_candidate_batch_claim_preserves_completed_work(review_store, second_status, expected):
    from sqlalchemy.orm import sessionmaker

    from app.application.elt.service_support import dump_json, load_json
    from app.application.reviewed_excel_classification_store import _classification_run
    from app.application.reviewed_excel_review_store import _update_candidate_claim
    from app.infrastructure.tenant_scope import tenant_scope

    item = review_store.client.post(
        "/api/templates/reviewed-excel/classify",
        data={"expected_actor": "1:7"},
        files={"files": ("synthetic.xlsx", sample())},
    ).json()["files"][0]
    with tenant_scope(1), sessionmaker(bind=review_store.engine)() as db:
        run = _classification_run(db, item["classification_id"], 1, 7)
        state = load_json(run.draft_json, {})
        state["template_candidate_requests"] = {
            "key": {
                "state": "sent",
                "call_id": "call",
                "batches": {
                    "0": {"status": "complete", "result": {"synthetic": True}},
                    "1": {"status": second_status},
                },
            }
        }
        run.draft_json = dump_json(state)
        db.commit()
        _update_candidate_claim(db, item["classification_id"], "key", 1, 7, unknown=False)
        db.expire_all()
        saved = load_json(_classification_run(db, item["classification_id"], 1, 7).draft_json, {})[
            "template_candidate_requests"
        ]["key"]
        assert saved["state"] == expected and saved["batches"]["0"]["result"] == {"synthetic": True}


@pytest.mark.parametrize("recover_immediately", [True, False])
def test_preview_retries_only_unsent_batches_after_checkpoint(
    account_session_client, review_store, monkeypatch, recover_immediately
):
    import time

    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_audit import ModelRequestNotSent, current_call_id

    client, _, _ = account_session_client
    workbook = Workbook()
    for row in range(1, 182):
        workbook.active.cell(row, 1, f"合成商品{row}")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    body = output.getvalue()
    form = candidate_form(client, body)
    keys = []
    failures_remaining = [1 if recover_immediately else 3]

    def model(messages, *_args, **_kwargs):
        key = current_call_id()
        keys.append(key)
        if "-b2-" in key and failures_remaining[0]:
            failures_remaining[0] -= 1
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with review_store.engine.connect() as db:
                    raw = db.execute(
                        text("SELECT draft_json FROM elt_runs WHERE id=:id"),
                        {"id": form["classification_id"]},
                    ).scalar_one()
                claims = json.loads(raw).get("template_candidate_requests", {})
                if any(
                    claim.get("batches", {}).get("0", {}).get("status") == "complete"
                    for claim in claims.values()
                ):
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("first batch was not checkpointed")
            raise ModelRequestNotSent("连接未建立")
        cells = json.loads(messages[1]["content"])["cells"]
        clear = [{"sheet": c["sheet"], "cell": c["cell"]} for c in cells]
        return LlmAssistResult(
            used_llm=True,
            data={"candidates": [{"clear": clear, "reason": "实例"} for _ in range(3)]},
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)

    def send():
        return client.post(
            "/api/templates/reviewed-excel/preview",
            data=form,
            files={"file": ("synthetic.xlsx", body)},
        )

    first = send()
    if recover_immediately:
        assert first.status_code == 200, first.text
        assert len(keys) == 3 and sum("-b1-" in key for key in keys) == 1
        assert any("-r2-b2-" in key for key in keys)
        return
    assert first.status_code == 503, first.text
    with review_store.engine.connect() as db:
        state = json.loads(
            db.execute(
                text("SELECT draft_json FROM elt_runs WHERE id=:id"),
                {"id": form["classification_id"]},
            ).scalar_one()
        )
    claim = next(iter(state["template_candidate_requests"].values()))
    assert claim["state"] == "retryable" and claim["batches"]["0"]["status"] == "complete"
    keys.clear()
    second = send()
    assert second.status_code == 200, second.text
    assert len(keys) == 1 and "-r4-b2-" in keys[0]


def test_preview_retries_when_all_first_batches_were_not_sent(account_session_client, monkeypatch):
    from app.application.elt.llm_assist_runtime import LlmAssistResult
    from app.application.reviewed_excel_audit import ModelRequestNotSent, current_call_id

    client, _, _ = account_session_client
    workbook = Workbook()
    for row in range(1, 182):
        workbook.active.cell(row, 1, f"合成商品{row}")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    body = output.getvalue()
    form = candidate_form(client, body)
    keys = []

    def model(messages, *_args, **_kwargs):
        key = current_call_id()
        keys.append(key)
        if "-r1-" in key:
            raise ModelRequestNotSent("连接未建立")
        cells = json.loads(messages[1]["content"])["cells"]
        clear = [{"sheet": c["sheet"], "cell": c["cell"]} for c in cells]
        return LlmAssistResult(
            used_llm=True,
            data={"candidates": [{"clear": clear, "reason": "实例"} for _ in range(3)]},
        )

    monkeypatch.setattr("app.application.reviewed_excel_template._template_llm_complete", model)
    result = client.post(
        "/api/templates/reviewed-excel/preview", data=form, files={"file": ("synthetic.xlsx", body)}
    )
    assert result.status_code == 200, result.text
    assert any("-r1-" in key for key in keys) and any("-r2-" in key for key in keys)
