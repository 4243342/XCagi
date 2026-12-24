"""知识库导入解析、分块、检索融合与精确计算的回归测试。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import openpyxl
import pytest

from app.application.dataset_rag import sheet_calc
from app.application.dataset_rag.answers import DatasetAnswers, _clean_llm_answer_text
from app.application.dataset_rag.document_parser import _clean_cell_text, _clean_excel_value
from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.infrastructure.rag.hybrid_retriever import HybridRetriever
from app.infrastructure.rag.semantic_chunker import SemanticChunker


def _make_service(tmp_path: Path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        embedder=None,
        storage_path=tmp_path / "datasets.json",
        allowed_roots=[tmp_path],
    )


def _write_xlsx(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "2026明细"
    ws.append(["日期", "品名", "金额"])
    ws.append([datetime(2026, 9, 27), "甲料", 3618])
    ws.append([])
    ws.append([datetime(2026, 9, 28), "乙料", 1382])
    hidden = wb.create_sheet("上年汇总")
    hidden.sheet_state = "hidden"
    hidden.append(["说明", "合计"])
    hidden.append(["上年", 5000])
    wb.save(path)


def test_sentence_splitter_keeps_decimals_and_dates_intact() -> None:
    chunker = SemanticChunker(min_chunk_chars=50, max_chunk_chars=200)
    text = "截止26年10月，欠款 2,756.00 元，日期 2026.10.12 对账。"
    sentences = chunker._split_sentences(text)
    assert [s["text"] for s in sentences] == [text]
    from app.infrastructure.rag.semantic_chunker import Chunk

    chunks = chunker._merge_chunks(
        [Chunk(text=text * 10, chunk_index=0, char_start=0, char_end=len(text * 10))],
        text * 10,
    )
    assert "".join(c.text for c in chunks) == text * 10
    assert all(c.text == (text * 10)[c.char_start : c.char_end] for c in chunks)


def test_semantic_chunker_splits_oversize_and_merges_tiny_tail() -> None:
    from app.infrastructure.rag.semantic_chunker import Chunk

    chunker = SemanticChunker(min_chunk_chars=100, max_chunk_chars=150)
    body = ("这是一段没有任何句末标点的超长备注文本需要按行边界安全切开" * 8) + "\n"
    tail = "尾部短句。\n"
    text = body + tail
    input_chunks = [
        Chunk(text=body, chunk_index=0, char_start=0, char_end=len(body)),
        Chunk(text=tail, chunk_index=1, char_start=len(body), char_end=len(text)),
    ]
    chunks = chunker._merge_chunks(input_chunks, text)
    assert "".join(c.text for c in chunks) == text
    assert all(len(c.text) <= 150 for c in chunks)
    assert all(c.text.strip() for c in chunks)
    assert "尾部短句" in chunks[-1].text and len(chunks[-1].text) > len(tail)


def test_cell_cleaning_repairs_wrapped_decimals_and_formats_dates() -> None:
    assert _clean_cell_text("￥2,756.\n00") == "￥2,756.00"
    assert _clean_cell_text(datetime(2026, 9, 27)) == "2026-09-27"
    assert _clean_excel_value("￥1,299.\n50\tx") == "￥1,299.50\tx"


def test_xlsx_grid_preserves_physical_rows_and_hidden_sheets(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    xlsx = tmp_path / "book.xlsx"
    _write_xlsx(xlsx)

    grid = svc._parser.extract_spreadsheet_grid(xlsx)
    sheets = {s["name"]: s for s in grid["sheets"]}
    assert set(sheets) == {"2026明细", "上年汇总"}
    assert sheets["上年汇总"]["state"] == "hidden"
    rows = sheets["2026明细"]["rows"]
    assert rows[1][2] == 3618
    assert rows[2] == []
    assert rows[3][2] == 1382

    ingest = svc.ingest_document(
        dataset_id="kb",
        source="book.xlsx",
        file_path=str(xlsx),
        tenant_id="tenant-a",
    )
    assert ingest["success"] is True
    doc = ingest["document"]
    doc_id = doc["document_id"]
    with svc._repository.lock:
        stored_doc = svc._repository.datasets["kb"].documents[doc_id]
        stored_chunks = [
            c for c in svc._repository.datasets["kb"].chunks if c.metadata.get("document_id") == doc_id
        ]
    parser_name = getattr(stored_doc, "parser", None) or (stored_doc.metadata or {}).get("parser")
    assert parser_name != "inline_text"
    assert any("3618" in c.text for c in stored_chunks)
    rel_grid = stored_doc.metadata.get("grid_file")
    assert rel_grid
    grid_path = tmp_path / rel_grid
    assert grid_path.is_file()

    deleted = svc.delete_document(dataset_id="kb", document_id=doc_id)
    assert deleted["success"] is True
    assert not grid_path.exists()


def test_filename_only_keyword_reaches_bm25_retrieval(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    svc.ingest_document(
        dataset_id="kb",
        source="alpha客户对账单.docx",
        text="截止2026年9月底下欠款金额合计 ￥964,574.00。",
        tenant_id="tenant-a",
    )
    svc.ingest_document(
        dataset_id="kb",
        source="beta客户对账单.docx",
        text="截止2026年9月底下欠款金额合计 ￥53,388.50。",
        tenant_id="tenant-a",
    )
    res = svc.query(
        dataset_id="kb",
        query="alpha客户 对账单 欠款",
        top_k=2,
        tenant_id="tenant-a",
        retrieval_mode="keyword",
        mmr_lambda=0.0,
        rerank=False,
    )
    assert res["chunks"]
    assert "alpha客户" in res["chunks"][0]["source"]


def test_nonsemantic_embedder_keeps_bm25_first_in_hybrid_rrf() -> None:
    from app.infrastructure.rag.hybrid_retriever import RetrievedChunk

    docs = [
        RetrievedChunk(text="罕见编号ZXQ900 客户甲专用合同条款", score=0.0, source="file-a", chunk_index=0, char_start=0, char_end=20, metadata={"source": "客户甲.docx", "document_id": "doc-a", "tenant_id": "t"}),
        *[RetrievedChunk(text=f"普通通用条款第{i}条 合同 欠款 编号", score=0.0, source="file-b", chunk_index=i, char_start=0, char_end=20, metadata={"source": f"无关{i}.docx", "document_id": f"doc-{i}", "tenant_id": "t"}) for i in range(1, 6)],
    ]
    decoy_vectors = [
        RetrievedChunk(text=d.text, score=0.9 - i * 0.01, source=d.source, chunk_index=d.chunk_index, char_start=0, char_end=20, metadata=d.metadata)
        for i, d in enumerate(reversed(docs))
    ]
    high_vec = HybridRetriever(mode="hybrid", vector_weight=1.0, keyword_weight=1.0, top_k_bm25=6, top_k_vector=6, vector_candidates=decoy_vectors)
    high_vec.index(docs)
    scaled_vec = HybridRetriever(mode="hybrid", vector_weight=0.05, keyword_weight=1.0, top_k_bm25=6, top_k_vector=6, vector_candidates=decoy_vectors)
    scaled_vec.index(docs)

    bm_retriever = HybridRetriever(mode="keyword", vector_weight=1.0, keyword_weight=1.0, top_k_bm25=6)
    bm_retriever.index(docs)
    expected_first_source = bm_retriever.retrieve("罕见编号ZXQ900")[0].metadata["source"]
    assert scaled_vec.retrieve("罕见编号ZXQ900")[0].metadata["source"] == expected_first_source


def test_answers_small_doc_enrichment_and_tool_call_cleanup(tmp_path: Path) -> None:
    assert _clean_llm_answer_text("<tool_call><function=shell>ls</function></tool_call>") == ""
    assert _clean_llm_answer_text("前缀<tool_call>bad</tool_call>后缀") == "前缀后缀"

    svc = _make_service(tmp_path)
    body = "经核对截止2026年9月底尚欠货款。\n具体明细如下：\n\n[table 1]\n| 月份 | 金额 |\n| --- | --- |\n| 2026年9月 | ￥964,574.00 |\n\n欠款人签字：某某。"
    svc.ingest_document(dataset_id="kb", source="客户甲.docx", text=body, tenant_id="tenant-a", chunk_strategy="fixed", chunk_size=80, chunk_overlap=0)
    svc.ingest_document(dataset_id="kb", source="客户乙.docx", text="无关内容", tenant_id="tenant-a", chunk_strategy="fixed", chunk_size=80, chunk_overlap=0)

    calls: list[str] = []

    def fake_llm(query_text: str, prompt: str) -> str:
        calls.append(prompt)
        if len(calls) == 1:
            return "<tool_call><function=name>excel_tool</function></tool_call>"
        return "最终欠款为 ￥964,574.00。"

    out = svc.answer(dataset_id="kb", query="客户甲 欠款", top_k=2, tenant_id="tenant-a", llm_call=fake_llm)
    assert len(calls) == 2
    assert "<tool_call>" not in out["answer"]
    assert "964,574.00" in out["answer"]
    assert len(out["chunks"]) <= 2


def test_sheet_calc_exact_where_date_sum_and_unsafe_expr_blocked() -> None:
    grids = [
        {
            "source": "汇总.xlsx",
            "sheets": [
                {
                    "name": "2026明细",
                    "state": "visible",
                    "rows": [
                        ["日期", "金额", "期末余额"],
                        [46292, 100.5, 100.5],
                        [46293, -20.25, 80.25],
                        [46293, 50.0, 130.25],
                    ],
                }
            ],
        }
    ]
    plan = {
        "calculations": [
            {"id": "c1", "label": "9-28金额合计", "op": "agg_col", "sheet": "2026明细", "col": "B", "agg": "sum", "where": [{"col": "A", "op": "eq", "value": "2026-09-28"}]},
            {"id": "c2", "label": "第2行起金额合计", "op": "agg_col", "sheet": "2026明细", "col": "B", "agg": "sum"},
            {"id": "c3", "label": "最早日期", "op": "agg_col", "sheet": "2026明细", "col": "A", "agg": "min", "as_date": True},
            {"id": "c4", "label": "差值", "op": "expr", "expr": "c2 - c1"},
            {"id": "evil", "label": "恶意表达式", "op": "expr", "expr": "__import__('os').system('touch /tmp/should_not_exist')"},
        ]
    }
    results, errors = sheet_calc._execute_plan(plan, grids)
    by_id = {r["id"]: r for r in results}
    assert abs(float(by_id["c1"]["value"]) - 29.75) < 1e-9
    assert by_id["c2"]["numeric_count"] == 3
    assert abs(float(by_id["c2"]["value"]) - 130.25) < 1e-9
    assert by_id["c3"].get("date_value") == "2026-09-27"
    assert abs(float(by_id["c4"]["value"]) - 100.5) < 1e-9
    assert "evil" not in by_id
    assert any("evil" in e or "expr" in e.lower() for e in errors)

    assert sheet_calc._skip_for_statement_query("客户甲对账单最终欠款是多少？") is True
    assert sheet_calc._skip_for_statement_query("2026年出货总额是多少？") is False

    # 验证跨表执行带 cell 的规划项在 compute_sheet_evidence 返回
    def fake_planner(prompt: str) -> dict:
        return {
            "calculations": [
                {"id": "f1", "label": "筛选求和", "op": "agg_col", "sheet": "2026明细", "col": "B", "agg": "sum", "where": [{"col": "A", "op": "eq", "value": "2026-09-28"}]},
                {"id": "noise", "label": "无关单元格", "op": "agg_col", "sheet": "2026明细", "col": "C", "agg": "sum"},
            ]
        }

    ev, items = sheet_calc.compute_sheet_evidence("2026年9月28日合计金额是多少？", grids, llm_call=fake_planner)
    assert "主金额列整列合计速览" not in ev or "金额" in ev
    assert any(i["id"] == "f1" for i in items)
    assert all(i["id"] != "noise" for i in items)


def test_column_profiles_keep_sparse_labeled_amount_columns() -> None:
    rows = [["日期", "购货金额/元", "期末欠款金额/元", "购货金额/元"]]
    for i in range(60):
        r = [46292 + i, 100 + i, 200 + i, None]
        if i < 4:
            r[3] = 1950
        rows.append(r)
    selected = [({"source": "澜宇示例.xlsx", "sheets": []}, {"name": "购货", "state": "visible", "rows": rows}, 10)]
    text = sheet_calc._column_profiles("二厂与六厂购货金额合计", selected)
    assert "主金额列整列合计速览" in text
    assert "列K" in text or "列D" in text  # 第4列 D 稀疏但有“购货金额/元”表头标签，必须保留


def test_sheet_evidence_never_reads_other_tenant_grids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _make_service(tmp_path)
    for tenant, source, amount in [("tenant-a", "甲明细.xlsx", 111), ("tenant-b", "乙明细.xlsx", 999999)]:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "明细"
        ws.append(["金额"])
        ws.append([amount])
        p = tmp_path / source
        wb.save(p)
        res = svc.ingest_document(dataset_id="kb", source=source, file_path=str(p), tenant_id=tenant)
        assert res["success"] is True

    seen_sources: list[str] = []

    def fake_compute(query: str, grids: list[dict]) -> tuple[str, list[dict]]:
        seen_sources.extend(str(g.get("source")) for g in grids)
        return "ok", []

    monkeypatch.setattr(sheet_calc, "compute_sheet_evidence", fake_compute)
    ev, _ = svc._compute_sheet_evidence(
        dataset_id="kb",
        query="甲明细 金额合计",
        tenant_id="tenant-a",
        version="",
        metadata_filter=None,
        access_context={"tenant_id": "tenant-a"},
        chunks=[],
    )
    assert ev == "ok"
    assert any("甲明细" in s for s in seen_sources)
    assert all("乙明细" not in s for s in seen_sources)


def test_nonsemantic_default_embedder_flag_only_for_default_embedder(tmp_path: Path) -> None:
    s_default = _make_service(tmp_path)
    assert s_default._retrieval._nonsemantic_default_embedder is True
    s_custom = DatasetRagApplicationService(
        embedder=lambda text: [1.0, 0.0],
        storage_path=tmp_path / "custom.json",
        allowed_roots=[tmp_path],
    )
    assert s_custom._retrieval._nonsemantic_default_embedder is False
