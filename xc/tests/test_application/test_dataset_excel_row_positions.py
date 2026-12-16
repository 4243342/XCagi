"""Regression: Excel knowledge text must keep the original column positions."""

import json
import sys
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from app.application.dataset_rag.document_parser import DocumentParser
from app.infrastructure.rag import SemanticChunker


@pytest.fixture(params=[".xlsx", ".xls"])
def read_rows(request, tmp_path, monkeypatch):
    suffix = request.param
    parser = DocumentParser(
        chunker=SemanticChunker(), allowed_roots=[tmp_path], default_roots=lambda: []
    )

    def read(rows):
        path = tmp_path / f"prices{suffix}"
        if suffix == ".xlsx":
            wb = Workbook()
            ws = wb.active
            ws.title = "Prices"
            for row in rows:
                ws.append(row)
            wb.save(path)
            wb.close()
        else:
            # xlrd returns a rectangular row projection; isolate the binary decoder.
            ncols = max(map(len, rows))
            sheet = SimpleNamespace(
                name="Prices",
                nrows=len(rows),
                ncols=ncols,
                cell_value=lambda r, c: rows[r][c] if c < len(rows[r]) else "",
            )
            monkeypatch.setitem(
                sys.modules,
                "xlrd",
                SimpleNamespace(
                    open_workbook=lambda _: SimpleNamespace(sheets=lambda: [sheet])
                ),
            )
        return parser._extract_excel_text(path)

    return read


def test_cost_sale_distinct(read_rows):
    header = ["SKU", "cost", "sale"]
    a = read_rows([header, ["SKU-1", None, 900]])[0]
    b = read_rows([header, ["SKU-1", 900, None]])[0]
    assert a != b
    assert json.loads(a.splitlines()[2]) == ["SKU-1", None, "900"]
    assert json.loads(b.splitlines()[2]) == ["SKU-1", "900", None]


def test_leading_blank_and_zero_false(read_rows):
    text, _, metadata = read_rows([["A", "B", "C"], [None, 0, False]])
    assert json.loads(text.splitlines()[2]) == [None, "0", "False"]
    assert metadata["row_count"] == 2


def test_blank_row_skipped(read_rows):
    text, _, metadata = read_rows([["A", "B", "C"], [None, " ", None], ["x", "y", "z"]])
    assert metadata["row_count"] == 2
    assert len(text.splitlines()) == 3


def test_dense_and_embedded_tabs(read_rows):
    text, _, _ = read_rows([["A", "B"], ["x\ty", "中文"]])
    assert json.loads(text.splitlines()[1]) == ["A", "B"]
    assert json.loads(text.splitlines()[2]) == ["x\ty", "中文"]


def test_col_cap(read_rows):
    text, _, metadata = read_rows([["x"] * 99 + ["last", "outside"]])
    assert metadata["row_count"] == 1
    assert "outside" not in text and "last" in text


def test_empty_rows(read_rows):
    text, _, metadata = read_rows([[None, " "]])
    assert text == "" and metadata["row_count"] == 0
