from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook

from app.application.agent_orchestrator import (
    artifact_files,
    tool_permission,
    verification_readback,
)
from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2
from app.application.dataset_rag import document_readback
from app.application.tools.workflow_tools import documents
from app.db.models.permission import DEFAULT_PERMISSIONS, DEFAULT_ROLES
from app.domain.conversation.services.chat_tool_intent import is_honest_unavailable_reply
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.infrastructure.auth import agent_mod_scope
from app.mod_sdk.manifest_employee_runtime import ManifestEmployeeRuntime
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_xiaox_runtime_completion import (
    _receipt_basis_store,
    _run_receipt_task,
)

XC_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = XC_ROOT.parent


def _office_bytes(suffix: str) -> bytes:
    buffer = io.BytesIO()
    if suffix == ".docx":
        doc = Document()
        doc.add_paragraph("对账单正文")
        doc.save(buffer)
    else:
        wb = Workbook()
        ws = wb.active
        ws.append(["客户", "金额"])
        ws.append(["甲店", 100])
        wb.save(buffer)
        wb.close()
    return buffer.getvalue()


def test_generate_office_document_preserves_inline_rows_and_values():
    saved: list[tuple[bytes, str, str]] = []

    def fake_store(content: bytes, name: str, mime: str) -> str:
        saved.append((content, name, mime))
        return "token-1"

    def no_generate(_request, _fmt):
        raise AssertionError("rows/values must render directly without LLM draft")

    res = documents.generate_office_document(
        {"rows": [{"产品": "钢板", "数量": 10}, {"产品": "螺丝", "数量": 25}]},
        no_generate,
        fake_store,
    )
    assert res["success"] is True and res["file_name"].endswith(".xlsx")
    wb = load_workbook(io.BytesIO(saved[-1][0]))
    ws = wb.active
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    assert rows == [["产品", "数量"], ["钢板", 10], ["螺丝", 25]]
    wb.close()

    res_docx = documents.generate_office_document(
        {
            "rows": [{"客户": "甲店", "欠款": 1200}],
            "values": {"对账月份": "2026-12"},
            "output_format": "docx",
            "output_name": "欠款对账单",
        },
        no_generate,
        fake_store,
    )
    assert res_docx["success"] is True and res_docx["file_name"] == "欠款对账单.docx"
    doc = Document(io.BytesIO(saved[-1][0]))
    cells = [cell.text for t in doc.tables for row in t.rows for cell in row.cells]
    for expected in ("客户", "甲店", "1200", "对账月份", "2026-12"):
        assert expected in cells

    assert documents.generate_office_document({}, no_generate, fake_store) == {
        "success": False,
        "error": "missing_user_request",
    }


def test_office_artifact_suffix_verification(tmp_path, monkeypatch):
    contents = {".docx": _office_bytes(".docx"), ".xlsx": _office_bytes(".xlsx")}
    paths: dict[str, Path] = {}

    def fake_path(_run_id, artifact_id):
        return paths[artifact_id]

    monkeypatch.setattr(artifact_files, "artifact_path", fake_path)
    monkeypatch.setattr(
        artifact_files,
        "read_verified_run_file",
        lambda _run_id, artifact: paths[artifact["artifact_id"]].read_bytes(),
    )

    def run_case(params: dict, actual_suffix: str) -> dict:
        aid = f"art_{len(paths)}"
        content = contents[actual_suffix]
        p = tmp_path / f"{aid}{actual_suffix}"
        p.write_bytes(content)
        paths[aid] = p
        run = SimpleNamespace(run_id="run_1")
        step = SimpleNamespace(
            tool_id="generate_office_document",
            action="execute",
            step_id="s1",
            node_id="n1",
            params=params,
        )
        call = SimpleNamespace(call_id="call_1")
        context = {"tenant_id": "2", "user_id": "3"}
        artifact = {
            "artifact_type": "office_document",
            "artifact_id": aid,
            "uri": f"/api/agent/runs/run_1/artifacts/{aid}",
            "name": f"{aid}{actual_suffix}",
            "mime_type": artifact_files.RUN_FILE_MIME_TYPES[actual_suffix],
            "metadata": {
                "run_id": "run_1",
                "tenant_id": "2",
                "owner_user_id": "3",
                "step_id": "s1",
                "node_id": "n1",
                "call_id": "call_1",
                "params_sha256": canonical_digest(params),
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            },
        }
        return verification_readback._files(
            run, step, call, {"success": True, "artifacts": [artifact]}, context, ""
        )

    # Word 模板未显式传 output_format 时模板填充产出 .docx，此前被误判要求 .xlsx
    assert run_case({"template_name": "客户欠款对账单模板", "values": {"客户": "甲店"}}, ".docx")[
        "status"
    ] == "verified"
    assert run_case({"template_id": "tpl-w", "output_format": "docx", "values": {}}, ".docx")[
        "status"
    ] == "verified"
    assert run_case({"template_name": "26年生产单模板", "output_format": "xlsx"}, ".xlsx")[
        "status"
    ] == "verified"
    assert run_case({"user_request": "生成对账说明"}, ".docx")["status"] == "verified"
    assert run_case({"rows": [{"客户": "甲店", "金额": 100}]}, ".xlsx")["status"] == "verified"
    assert run_case({"values": {"客户": "甲店"}}, ".xlsx")["status"] == "verified"

    for params, wrong_suffix in (
        ({"template_name": "客户欠款对账单模板", "output_format": "docx"}, ".xlsx"),
        ({"template_name": "26年生产单模板", "output_format": "xlsx"}, ".docx"),
        ({"user_request": "生成对账说明"}, ".xlsx"),
        ({"user_request": "生成对账表", "rows": [{"客户": "甲店"}]}, ".docx"),
        ({"user_request": "生成对账表", "values": {"客户": "甲店"}}, ".docx"),
        ({"output_format": "xlsx", "user_request": "生成对账表"}, ".docx"),
    ):
        rep = run_case(params, wrong_suffix)
        assert rep["status"] == "failed" and rep["code"] == "result_artifact_invalid"


def _file_doc_and_chunks() -> tuple[dict, list[dict]]:
    digest = hashlib.sha256(b"parsed spreadsheet content").hexdigest()
    doc = {
        "document_id": "doc-x",
        "source": "orders.xlsx",
        "parser": "openpyxl",
        "tenant_id": "1",
        "version": 1,
        "version_label": "v1",
        "text_length": 20,
        "chunk_count": 2,
        "metadata": {"document_content_hash": digest, "tenant_id": "1"},
    }
    chunks = [
        {
            "text": f"chunk {i} text",
            "metadata": {
                "document_id": "doc-x",
                "dataset_id": "ds1",
                "tenant_id": "1",
                "version_label": "v1",
                "document_version": 1,
                "document_content_hash": digest,
            },
        }
        for i in (0, 1)
    ]
    return doc, chunks


@pytest.fixture
def readback_env(monkeypatch, tmp_path):
    box: dict = {"snapshot": {"documents": {}, "chunks": []}, "output": {}}
    monkeypatch.setattr(document_readback, "_ensure_dataset_permission", lambda *a, **k: None)
    monkeypatch.setattr(document_readback, "document_visible_to", lambda m, a: True)
    monkeypatch.setattr(
        agent_mod_scope,
        "agent_dataset_access_context",
        lambda ctx: SimpleNamespace(actor_id=3, tenant_id=1),
    )

    def fake_reread(_key, durable_read_only=True):
        params = box["step"].params
        return {
            "inflight": False,
            "output": box["output"],
            "fingerprint": tool_permission._fingerprint(params, box["context"]),
        }

    monkeypatch.setattr(tool_permission, "_reread_claim", fake_reread)
    monkeypatch.setattr(
        tool_permission, "idempotency_scope_key", lambda *a, **k: "test-key"
    )
    repository = SimpleNamespace(
        storage_path=str(tmp_path / "datasets.json"),
        read_committed_dataset=lambda _ds_id: box["snapshot"],
    )
    box["repository"] = repository
    box["call"] = SimpleNamespace(
        metadata={
            "verification_contract": {
                "dataset_store_sha256": canonical_digest(repository.storage_path)
            }
        }
    )
    box["context"] = {"tenant_id": "1", "user_id": 3}

    def invoke(tool_id: str, action: str, params: dict, output: dict, snapshot: dict) -> dict:
        box["output"] = output
        box["snapshot"] = snapshot
        step = SimpleNamespace(tool_id=tool_id, action=action, params=params)
        box["step"] = step
        return document_readback.verify_agent_document(
            step, box["call"], output, box["context"], lambda: repository
        )

    return invoke


def test_verify_agent_document_delete_document(readback_env):
    params = {"dataset_id": "ds1", "document_id": "doc-del"}
    output = {
        "success": True,
        "dataset_id": "ds1",
        "document_id": "doc-del",
        "deleted_chunks": 2,
    }
    gone = {"documents": {}, "chunks": []}
    rep = readback_env("dataset_rag", "delete_document", params, output, gone)
    assert rep["status"] == "verified" and rep["code"] == "result_document_verified"

    still_there = {
        "documents": {"doc-del": {"document_id": "doc-del"}},
        "chunks": [{"metadata": {"document_id": "doc-del"}}],
    }
    rep_fail = readback_env("dataset_rag", "delete_document", params, output, still_there)
    assert rep_fail["status"] == "failed" and rep_fail["code"] == "result_document_chunks_changed"

    wrong_out = {**output, "document_id": "other"}
    rep_scope = readback_env("dataset_rag", "delete_document", params, wrong_out, gone)
    assert rep_scope["status"] == "failed" and rep_scope["code"] == "result_scope_mismatch"


def test_verify_agent_document_file_ingest_and_tamper(readback_env):
    doc, chunks = _file_doc_and_chunks()
    params = {"dataset_id": "ds1", "file_path": "/data/orders.xlsx"}
    output = {"success": True, "dataset_id": "ds1", "document": doc, "chunk_count": 2}
    clean = {"documents": {"doc-x": doc}, "chunks": list(chunks)}
    rep = readback_env("dataset_rag", "ingest_document", params, output, clean)
    assert rep["status"] == "verified" and rep["code"] == "result_document_verified"
    assert rep["checks"][0]["evidence"]["scope"] == "current_parsed_document_storage"

    tampered_meta = [dict(chunks[0]), dict(chunks[1])]
    tampered_meta[1] = {
        **tampered_meta[1],
        "metadata": {**tampered_meta[1]["metadata"], "document_content_hash": "0" * 64},
    }
    rep_bad_hash = readback_env(
        "dataset_rag",
        "ingest_document",
        params,
        output,
        {"documents": {"doc-x": doc}, "chunks": tampered_meta},
    )
    assert rep_bad_hash["status"] == "failed"
    assert rep_bad_hash["code"] == "result_document_chunks_changed"

    rep_missing = readback_env(
        "dataset_rag",
        "ingest_document",
        params,
        output,
        {"documents": {"doc-x": doc}, "chunks": chunks[:1]},
    )
    assert rep_missing["status"] == "failed"


def test_input_schema_and_permission_seeds():
    spec = build_tool_specs_v2()[("generate_office_document", "execute")]
    schema = spec.input_schema
    props = schema["properties"]
    assert "template" in props and props["template"]["type"] == "string"
    for key in ("template_id", "template_name", "rows", "values", "output_format"):
        assert props[key].get("description"), key
    assert "user_request" not in (schema.get("required") or [])

    codes = {item["code"] for item in DEFAULT_PERMISSIONS}
    roles = {role["name"]: set(role["permissions"]) for role in DEFAULT_ROLES}
    for code in ("tool.excel_import.office_stage", "tool.excel_import.import_records"):
        assert code in codes
        for role_name in ("user", "operator", "admin"):
            assert code in roles[role_name], (role_name, code)


def test_honest_tool_unavailable_reply_keeps_reason_without_fabrication(setup_runtime):
    reply = (
        "1. 未生成 Word（.docx）文件，也未产生可下载链接。\n"
        "2. 原因是当前环境中 `generate_office_document` 工具和动作组合未注册，"
        "平台返回 `capability_not_found`，因此无法执行文档生成；我没有虚构文件或下载链接。"
    )
    assert is_honest_unavailable_reply(reply) is True
    store = _receipt_basis_store("查询昨天上架的商品有哪些")
    result, transport = _run_receipt_task(setup_runtime, store, unavailable_reply=reply)
    assert len(transport.inputs) == 3
    assert result["ok"] is True and result["exit_status"] == "reply_completed"
    assert result.get("error_code") != "tool_evidence_missing"
    assert "工具或动作未注册或未授权" in result["output"]
    assert reply not in result["output"]


def _load_excel_employee_module():
    pack_dir = XC_ROOT / "mods" / "_employees" / "excel-generate-employee"
    path = pack_dir / "backend" / "employees" / "excel_generate_employee.py"
    spec = importlib.util.spec_from_file_location("test_excel_generate_employee", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod, pack_dir


def test_excel_generate_employee_inline_rows_returns_output_path(tmp_path):
    mod, pack_dir = _load_excel_employee_module()
    ctx = {"workspace_root": str(tmp_path), "pack_root": str(pack_dir)}
    out1 = asyncio.run(
        mod.run({"rows": [{"产品": "钢板", "数量": 5}], "columns": ["产品", "数量"]}, ctx)
    )
    assert out1["ok"] is True and out1.get("error") in (None, "")
    p1 = Path(out1["output_path"])
    assert p1.is_file() and p1.suffix == ".xlsx"
    wb1 = load_workbook(p1)
    rows1 = [list(r) for r in wb1.active.iter_rows(values_only=True)]
    wb1.close()
    assert ["产品", "数量"] in rows1 and ["钢板", 5] in rows1

    out2 = asyncio.run(
        mod.run({"table_json": {"columns": ["产品"], "rows": [{"产品": "螺母"}]}}, ctx)
    )
    assert out2["ok"] is True and out2["output_path"] != out1["output_path"]
    assert Path(out1["output_path"]).is_file()

    empty = asyncio.run(mod.run({}, ctx))
    assert empty["ok"] is False and "error" in empty


def test_manifest_versions_and_handle_agent_kwargs(monkeypatch):
    excel_manifest = json.loads(
        (
            XC_ROOT
            / "mods/_employees/excel-generate-employee/manifest.json"
        ).read_text(encoding="utf-8")
    )
    excel_rs = json.loads(
        (
            XC_ROOT / "mods/_employees/excel-generate-employee/rule_spec.json"
        ).read_text(encoding="utf-8")
    )
    acc_manifest = json.loads(
        (
            REPO_ROOT
            / "成都修茈科技有限公司/MODstore_deploy/library/xc-smart-accountant/manifest.json"
        ).read_text(encoding="utf-8")
    )
    assert (
        excel_manifest["version"]
        == excel_manifest["employee_config_v2"]["identity"]["version"]
        == "1.1.2"
    )
    assert excel_manifest["description"] == excel_rs["brief"]
    assert (
        acc_manifest["version"]
        == acc_manifest["employee_config_v2"]["identity"]["version"]
        == "1.1.1"
    )

    calls: list[dict] = []

    class NarrowRunner:
        async def run(self, task, system_prompt=None):
            calls.append({"task": task, "system_prompt": system_prompt})
            return {"ok": True, "output": "ok", "rounds": 1}

    class WideRunner:
        async def run(self, task, system_prompt=None, max_tokens=None, temperature=None):
            calls.append(
                {
                    "task": task,
                    "system_prompt": system_prompt,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                }
            )
            return {"ok": True, "output": "ok", "rounds": 1}

    inst = object.__new__(ManifestEmployeeRuntime)
    inst.system_prompt = "默认提示词"
    monkeypatch.setattr(
        inst,
        "_agent_model",
        lambda _v2: {
            "system_prompt": "sys",
            "max_tokens": 321,
            "temperature": 0.2,
        },
    )
    asyncio.run(inst._handle_agent({"task": "t1"}, {"agent_runner": NarrowRunner()}, {}))
    asyncio.run(inst._handle_agent({"task": "t2"}, {"agent_runner": WideRunner()}, {}))
    assert calls[0] == {"task": "t1", "system_prompt": "sys"}
    assert calls[1] == {
        "task": "t2",
        "system_prompt": "sys",
        "max_tokens": 321,
        "temperature": 0.2,
    }
