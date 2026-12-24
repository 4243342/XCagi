"""Admitted document decoding and chunk segmentation."""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from app.infrastructure.rag import SemanticChunker
from app.infrastructure.rag.semantic_chunker import Chunk
from app.utils.security.safe_download_path import resolve_under_allowed_dirs


def normalize_chunk_config(strategy: str, size: int, overlap: int) -> tuple[str, int, int]:
    """Match the effective bounds of the existing document chunker."""
    strategy = "semantic" if strategy == "semantic" else "fixed"
    size = max(50, min(int(size), 5000))
    overlap = max(0, min(int(overlap), 500))
    if strategy == "fixed":
        overlap = min(overlap, size - 1)
    return strategy, size, overlap


def persist_chunk_config(metadata: dict[str, Any], strategy: str, size: int, overlap: int) -> None:
    from app.application.document_parsing.source_refresh import source_coordinates

    keys = ("chunk_strategy", "chunk_size", "chunk_overlap")
    if source_coordinates(metadata) or any(key in metadata for key in keys):
        metadata.update(zip(keys, normalize_chunk_config(strategy, size, overlap)))


def _pdf_ocr_enabled() -> bool:
    """扫描件 OCR 开关：XCAGI_PDF_OCR=off 关闭，其余（默认 auto）启用空页 OCR。"""
    from app.infrastructure.document_parsing.ocr import ocr_mode

    return ocr_mode() != "off"


def _table_to_markdown(rows: Any, *, max_rows: int = 200) -> str:
    """Serialize table rows to Markdown without adding a table-parsing dependency."""
    all_rows = list(rows or [])
    cleaned: list[list[str]] = []
    for row in all_rows[:max_rows]:
        cells = [_clean_cell_text(cell) for cell in (row or [])]
        if any(cells):
            cleaned.append(cells)
    if not cleaned:
        return ""
    width = max(len(row) for row in cleaned)
    for row in cleaned:
        row.extend([""] * (width - len(row)))

    def escape(value: str) -> str:
        return value.replace("|", "\\|")

    lines = [
        "| " + " | ".join(escape(cell) for cell in cleaned[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in cleaned[1:]:
        lines.append("| " + " | ".join(escape(cell) for cell in row) + " |")
    if len(all_rows) > max_rows:
        lines.append(f"\n（表格已截断，仅保留前 {max_rows} 行）")
    return "\n".join(lines)


def _format_cell_value(raw: Any) -> str:
    if isinstance(raw, datetime.datetime):
        return (
            raw.strftime("%Y-%m-%d")
            if raw.time() == datetime.time()
            else raw.strftime("%Y-%m-%d %H:%M:%S")
        )
    if isinstance(raw, datetime.date):
        return raw.isoformat()
    return "" if raw is None else str(raw)


def _clean_cell_text(raw: Any) -> str:
    """把表格单元格内部换行断开的小数接回完整数字，并收敛多余空白。"""
    text = _format_cell_value(raw)
    joined = re.sub(r"(\d)\.[\s\u00a0]*\n[\s\u00a0]*(\d)", r"\1.\2", text)
    return " ".join(joined.split())


def _clean_excel_value(raw: Any) -> str:
    text = _format_cell_value(raw)
    return re.sub(r"(\d)\.[\s\u00a0]*\n[\s\u00a0]*(\d)", r"\1.\2", text).strip()


def _col_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _excel_row_text(values: Iterable[Any]) -> str:
    """Keep column positions, including blanks, through text chunking."""
    cells = [_clean_excel_value(value) for value in values]
    if not any(cells):
        return ""
    return json.dumps([cell or None for cell in cells], ensure_ascii=False)


def _json_array(line: str) -> list[Any] | None:
    stripped = line.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return None
    try:
        value = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, list) else None


class _TableBlock:
    __slots__ = ("kind", "start_line", "end_line", "label", "headers", "rows")

    def __init__(
        self,
        kind: str,
        start_line: int,
        end_line: int,
        label: str,
        headers: list[str],
        rows: list[tuple[int, int, str]],
    ) -> None:
        self.kind = kind
        self.start_line = start_line
        self.end_line = end_line
        self.label = label
        self.headers = headers
        self.rows = rows


class DocumentParser:
    """Resolve admitted paths, decode document formats, and segment text."""

    def __init__(
        self,
        *,
        chunker: SemanticChunker,
        allowed_roots: list[Path] | None,
        default_roots: Callable[[], list[Path]],
    ) -> None:
        self._chunker = chunker
        self._allowed_roots = allowed_roots
        self._default_roots = default_roots

    def _resolve_file_path(self, file_path: str) -> Path:
        return resolve_under_allowed_dirs(file_path, self._allowed_file_roots())

    def _allowed_file_roots(self) -> list[Path]:
        if self._allowed_roots is not None:
            return [Path(root).resolve() for root in self._allowed_roots]
        return self._default_roots()

    def _extract_file_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        """按格式路由：复杂文档优先 Docling，表格与文本保持原实现。"""
        from app.infrastructure.document_parsing.router import parse_document

        return parse_document(path, lambda: self._extract_legacy_file_text(path))

    def _extract_legacy_file_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        if not path.exists() or not path.is_file():
            raise ValueError(f"file not found: {path}")
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            return self._extract_pdf_text(path)
        if suffix == ".docx":
            return self._extract_docx_text(path)
        if suffix == ".pptx":
            return self._extract_pptx_text(path)
        if suffix in {".xlsx", ".xls"}:
            return self._extract_excel_text(path)
        if suffix in {".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".log"}:
            text, encoding = self._read_text_with_fallback(path)
            return (text, "text_file", {"extension": suffix, "encoding": encoding})
        if suffix in {".html", ".htm"}:
            from app.infrastructure.document_parsing.web_fetch import extract_html_text

            raw, encoding = self._read_text_with_fallback(path)
            text, title = extract_html_text(raw)
            metadata: dict[str, Any] = {"extension": suffix, "encoding": encoding}
            if title:
                metadata["title"] = title
            return (text, "trafilatura_html", metadata)
        if suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
            from app.infrastructure.document_parsing.ocr import ocr_image_text

            text = ocr_image_text(path).strip()
            if not text:
                raise ValueError(f"图片未识别到文字：{path.name}（需安装 rapidocr-onnxruntime）")
            return (text, "rapidocr", {"extension": suffix, "image_ocr": True})
        raise ValueError(f"unsupported document type: {suffix or '<none>'}")

    def _read_text_with_fallback(self, path: Path) -> tuple[str, str]:
        """Read text without adding chardet: UTF-8 first, then GB18030, then lossy UTF-8."""
        raw = path.read_bytes()
        for encoding in ("utf-8-sig", "gb18030", "utf-16"):
            try:
                return raw.decode(encoding), encoding
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace"), "utf-8(replace)"

    def _extract_pdf_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        try:
            import pdfplumber
        except ImportError as exc:
            raise RuntimeError("pdfplumber is required to ingest PDF documents") from exc
        max_pages = 500
        max_tables = 50
        max_table_rows = 200
        max_ocr_pages = 30
        pages: list[str] = []
        table_count = 0
        ocr_pages: list[int] = []
        empty_pages: list[int] = []
        with pdfplumber.open(str(path)) as pdf:
            all_pages = pdf.pages
            page_count = len(all_pages)
            for index, page in enumerate(all_pages[:max_pages], start=1):
                page_text = (page.extract_text() or "").strip()
                tables: list[str] = []
                if table_count < max_tables:
                    try:
                        raw_tables = page.extract_tables() or []
                    except (ValueError, TypeError):
                        raw_tables = []
                    for rows in raw_tables:
                        if table_count >= max_tables:
                            break
                        markdown = _table_to_markdown(rows, max_rows=max_table_rows)
                        if markdown:
                            tables.append(f"[table {table_count + 1}]\n{markdown}")
                            table_count += 1
                # 扫描件兜底：文本层为空时才 OCR，避免文本版 PDF 付多余算力
                if not page_text and len(ocr_pages) < max_ocr_pages and _pdf_ocr_enabled():
                    from app.infrastructure.document_parsing.ocr import ocr_page_text

                    page_text = ocr_page_text(page).strip()
                    if page_text:
                        ocr_pages.append(index)
                if page_text or tables:
                    block = [f"[page {index}]"]
                    if page_text:
                        block.append(page_text)
                    block.extend(tables)
                    pages.append("\n".join(block))
                else:
                    empty_pages.append(index)
        if not pages:
            raise ValueError(
                "PDF 未检测到可提取文本，可能是扫描件；"
                "安装 rapidocr-onnxruntime 后会自动 OCR，或请提供文本版 PDF"
            )
        metadata: dict[str, Any] = {
            "extension": ".pdf",
            "page_count": page_count,
            "table_count": table_count,
            "pages_without_text": len(empty_pages),
            "ocr_pages": len(ocr_pages),
        }
        warnings: list[str] = []
        if page_count > max_pages:
            warnings.append(f"仅解析前 {max_pages} 页（共 {page_count} 页）")
        if len(empty_pages) > max_ocr_pages:
            warnings.append(f"OCR 仅处理前 {max_ocr_pages} 个空页")
        if empty_pages:
            warnings.append(f"{len(empty_pages)} 页未提取到文本，可能为图片页")
        if warnings:
            metadata["parser_warnings"] = warnings
        parser_backend = "pdfplumber+ocr" if ocr_pages else "pdfplumber"
        return ("\n\n".join(pages), parser_backend, metadata)

    def _extract_docx_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        try:
            from docx import Document
        except ImportError as exc:
            raise RuntimeError("python-docx is required to ingest DOCX documents") from exc
        doc = Document(str(path))
        parts: list[str] = []
        header_count = 0
        footer_count = 0
        for section in doc.sections:
            for paragraph in section.header.paragraphs:
                text = paragraph.text.strip()
                if text:
                    parts.append(f"[页眉] {text}")
                    header_count += 1
            for paragraph in section.footer.paragraphs:
                text = paragraph.text.strip()
                if text:
                    parts.append(f"[页脚] {text}")
                    footer_count += 1
        for paragraph in doc.paragraphs:
            text = paragraph.text.strip()
            if text:
                parts.append(text)
        table_count = 0
        for table in doc.tables:
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            markdown = _table_to_markdown(rows)
            if markdown:
                table_count += 1
                parts.append(f"[table {table_count}]\n{markdown}")
        return (
            "\n".join(parts),
            "python-docx",
            {
                "extension": ".docx",
                "paragraph_count": len(doc.paragraphs),
                "table_count": table_count,
                "header_paragraph_count": header_count,
                "footer_paragraph_count": footer_count,
            },
        )

    def _extract_pptx_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        try:
            from pptx import Presentation
        except ImportError as exc:
            raise RuntimeError("python-pptx is required to ingest PPTX documents") from exc
        presentation = Presentation(str(path))
        parts: list[str] = []
        table_count = 0
        slide_count = 0

        def collect_shapes(shapes: Any, slide_index: int) -> None:
            nonlocal table_count
            for shape in shapes:
                if getattr(shape, "shape_type", None) == 6 and hasattr(shape, "shapes"):
                    collect_shapes(shape.shapes, slide_index)
                    continue
                if getattr(shape, "has_text_frame", False):
                    text = str(getattr(shape, "text", "") or "").strip()
                    if text:
                        parts.append(text)
                if getattr(shape, "has_table", False):
                    rows = [
                        [str(cell.text or "").strip() for cell in row.cells]
                        for row in shape.table.rows
                    ]
                    markdown = _table_to_markdown(rows)
                    if markdown:
                        table_count += 1
                        parts.append(f"[slide {slide_index} table {table_count}]\n{markdown}")

        for index, slide in enumerate(presentation.slides, start=1):
            slide_count += 1
            parts.append(f"[slide {index}]")
            collect_shapes(slide.shapes, index)
            notes_text = ""
            if getattr(slide, "has_notes_slide", False):
                notes_frame = getattr(slide.notes_slide, "notes_text_frame", None)
                if notes_frame is not None:
                    notes_text = str(getattr(notes_frame, "text", "") or "").strip()
            if notes_text:
                parts.append(f"[备注 {index}] {notes_text}")
        return (
            "\n".join(parts),
            "python-pptx",
            {"extension": ".pptx", "slide_count": slide_count, "table_count": table_count},
        )

    def _extract_excel_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        suffix = path.suffix.lower()
        if suffix == ".xlsx":
            return self._extract_xlsx_text(path)
        if suffix == ".xls":
            return self._extract_xls_text(path)
        raise ValueError(f"unsupported document type: {suffix or '<none>'}")

    def _extract_xlsx_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise RuntimeError("openpyxl is required to ingest XLSX documents") from exc
        max_rows_per_sheet = 5000
        max_cols = 100
        parts: list[str] = []
        sheet_count = 0
        row_count = 0
        wb = load_workbook(str(path), read_only=True, data_only=True)
        try:
            for sheet in wb.worksheets:
                sheet_count += 1
                sheet_lines: list[str] = []
                for index, row in enumerate(sheet.iter_rows(values_only=True)):
                    if index >= max_rows_per_sheet:
                        sheet_lines.append(f"... truncated after {max_rows_per_sheet} rows")
                        break
                    line = _excel_row_text((row or ())[:max_cols])
                    if line:
                        sheet_lines.append(line)
                        row_count += 1
                if sheet_lines:
                    parts.append(f"[sheet {sheet.title}]\n" + "\n".join(sheet_lines))
        finally:
            wb.close()
        return (
            "\n\n".join(parts),
            "openpyxl",
            {"extension": ".xlsx", "sheet_count": sheet_count, "row_count": row_count},
        )

    def _extract_xls_text(self, path: Path) -> tuple[str, str, dict[str, Any]]:
        try:
            import xlrd
        except ImportError as exc:
            raise RuntimeError("xlrd is required to ingest XLS documents") from exc
        max_rows_per_sheet = 5000
        max_cols = 100
        parts: list[str] = []
        sheet_count = 0
        row_count = 0
        book = xlrd.open_workbook(str(path))
        for sheet in book.sheets():
            sheet_count += 1
            sheet_lines: list[str] = []
            nrows = min(int(sheet.nrows), max_rows_per_sheet)
            for row_index in range(nrows):
                ncols = min(int(sheet.ncols), max_cols)
                line = _excel_row_text(
                    sheet.cell_value(row_index, col_index) for col_index in range(ncols)
                )
                if line:
                    sheet_lines.append(line)
                    row_count += 1
            if int(sheet.nrows) > max_rows_per_sheet:
                sheet_lines.append(f"... truncated after {max_rows_per_sheet} rows")
            if sheet_lines:
                parts.append(f"[sheet {sheet.name}]\n" + "\n".join(sheet_lines))
        return (
            "\n\n".join(parts),
            "xlrd",
            {"extension": ".xls", "sheet_count": sheet_count, "row_count": row_count},
        )

    def _split_prose(
        self, text: str, *, strategy: str, size: int, overlap: int
    ) -> list[Chunk]:
        if strategy == "semantic":
            return self._chunker.split_by_semantic(text)
        return self._chunker.split_by_fixed(text, chunk_size=size, chunk_overlap=overlap)

    def _find_table_blocks(
        self, lines: list[str], offsets: list[int]
    ) -> list[_TableBlock]:
        blocks: list[_TableBlock] = []
        n = len(lines)
        i = 0
        while i < n:
            stripped = lines[i].strip()
            if re.fullmatch(r"\[sheet .+\]", stripped):
                j = i + 1
                rows: list[tuple[int, int, str]] = []
                while j < n and lines[j].strip():
                    arr = _json_array(lines[j])
                    if arr is None:
                        break
                    pairs: list[str] = []
                    for c_idx, val in enumerate(arr, start=1):
                        if val is None:
                            continue
                        s = str(val).strip()
                        if s:
                            pairs.append(f"{_col_letter(c_idx)}={s[:150]}")
                    rows.append(
                        (offsets[j], offsets[j] + len(lines[j]), f"R{len(rows) + 1}: " + " | ".join(pairs))
                    )
                    j += 1
                if rows:
                    blocks.append(_TableBlock("json", i, j, stripped, [], rows))
                    i = j
                    continue
            if stripped.startswith("# sheet:"):
                j = i + 1
                elt_rows: list[tuple[int, int, str]] = []
                while j < n and re.match(r"^R\d+\s*\|", lines[j].strip()):
                    elt_rows.append((offsets[j], offsets[j] + len(lines[j]), lines[j].strip()))
                    j += 1
                if elt_rows:
                    blocks.append(_TableBlock("elt", i, j, stripped, [], elt_rows))
                    i = j
                    continue
            label = ""
            k = i
            if stripped.startswith("[table ") and stripped.endswith("]"):
                label = stripped
                k = i + 1
            pipe_start = k
            while k < n and lines[k].strip().startswith("|"):
                k += 1
            pipes = lines[pipe_start:k]
            if len(pipes) >= 3 and "-" in pipes[1]:
                md_rows = [
                    (
                        offsets[pipe_start + idx],
                        offsets[pipe_start + idx] + len(lines[pipe_start + idx]),
                        pipes[idx],
                    )
                    for idx in range(2, len(pipes))
                ]
                blocks.append(_TableBlock("md", i, k, label, [pipes[0], pipes[1]], md_rows))
                i = k
                continue
            i += 1
        return blocks

    def _block_chunks(self, block: _TableBlock, target: int, strategy: str) -> list[Chunk]:
        if block.kind == "json":
            best_row = max(
                block.rows[:6],
                key=lambda r: sum(
                    1
                    for part in r[2].split(" | ")
                    if re.search(r"[A-Za-z\u4e00-\u9fff]", part.split("=", 1)[-1])
                ),
            )
            ref = best_row[2][:380]
            first_row = block.rows[0][2]
            if first_row != best_row and len(first_row) < 140:
                ref = first_row[:140] + "  表头行: " + ref
            prefix = f"{block.label}\n表头/首行参考：{ref}\n"
        elif block.kind == "elt":
            prefix = f"{block.label}\n首行参考：{block.rows[0][2][:380]}\n"
        else:
            head = (block.label + "\n") if block.label else ""
            prefix = head + "\n".join(block.headers) + "\n"

        batches: list[list[tuple[int, int, str]]] = []
        cur: list[tuple[int, int, str]] = []
        cur_len = 0
        for row in block.rows:
            row_len = len(row[2]) + 1
            if cur and (cur_len + row_len > target or len(cur) >= 80):
                batches.append(cur)
                cur = []
                cur_len = 0
            cur.append(row)
            cur_len += row_len
        if cur:
            batches.append(cur)
        return [
            Chunk(
                text=prefix + "\n".join(r[2] for r in batch),
                chunk_index=0,
                char_start=batch[0][0],
                char_end=batch[-1][1],
                strategy=strategy,
            )
            for batch in batches
        ]

    def _split_table_blocks(
        self, text: str, *, strategy: str, size: int, overlap: int
    ) -> list[Chunk] | None:
        lines = text.split("\n")
        offsets: list[int] = []
        pos = 0
        for line in lines:
            offsets.append(pos)
            pos += len(line) + 1
        blocks = self._find_table_blocks(lines, offsets)
        if not blocks:
            return None

        target = max(900, min(size * 2, 1800))
        pieces: list[Chunk] = []
        cursor_char = 0
        for block in blocks:
            b_start = offsets[block.start_line]
            b_end = offsets[block.end_line - 1] + len(lines[block.end_line - 1])
            if b_start > cursor_char:
                gap = text[cursor_char:b_start]
                for pc in self._split_prose(gap, strategy=strategy, size=size, overlap=overlap):
                    pc.char_start += cursor_char
                    pc.char_end += cursor_char
                    pieces.append(pc)
            pieces.extend(self._block_chunks(block, target, strategy))
            cursor_char = max(cursor_char, b_end)
        if cursor_char < len(text) and text[cursor_char:].strip():
            tail = text[cursor_char:]
            for pc in self._split_prose(tail, strategy=strategy, size=size, overlap=overlap):
                pc.char_start += cursor_char
                pc.char_end += cursor_char
                pieces.append(pc)
        for idx, chunk in enumerate(pieces):
            chunk.chunk_index = idx
        return pieces

    def extract_spreadsheet_grid(self, path: Path) -> dict[str, Any]:
        """读取工作簿完整网格供确定性计算使用；保留物理行号索引与隐藏表标识。"""
        resolved = self._resolve_file_path(str(path))
        suffix = resolved.suffix.lower()
        sheets: list[dict[str, Any]] = []
        if suffix == ".xlsx":
            try:
                from openpyxl import load_workbook
            except ImportError as exc:
                raise RuntimeError("openpyxl is required to ingest XLSX documents") from exc
            wb = load_workbook(str(resolved), read_only=True, data_only=True, keep_links=False)
            try:
                for ws in wb.worksheets:
                    rows: list[list[Any]] = []
                    for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                        if r_idx >= 5000:
                            break
                        cells = list((row or ())[:100])
                        while cells and cells[-1] is None:
                            cells.pop()
                        clean: list[Any] = []
                        for v in cells:
                            if isinstance(v, datetime.datetime):
                                clean.append(
                                    v.strftime("%Y-%m-%d")
                                    if v.time() == datetime.time()
                                    else v.strftime("%Y-%m-%d %H:%M:%S")
                                )
                            elif isinstance(v, datetime.date):
                                clean.append(v.isoformat())
                            elif isinstance(v, str):
                                clean.append(" ".join(v.split()))
                            else:
                                clean.append(v)
                        rows.append(clean)
                    while rows and not rows[-1]:
                        rows.pop()
                    if rows:
                        sheets.append(
                            {
                                "name": ws.title,
                                "state": getattr(ws, "sheet_state", "visible") or "visible",
                                "rows": rows,
                            }
                        )
            finally:
                wb.close()
            return {"sheets": sheets}
        if suffix == ".xls":
            try:
                import xlrd
            except ImportError as exc:
                raise RuntimeError("xlrd is required to ingest XLS documents") from exc
            book = xlrd.open_workbook(str(resolved))
            for sheet in book.sheets():
                rows = []
                for r in range(min(int(sheet.nrows), 5000)):
                    vals: list[Any] = []
                    for c in range(min(int(sheet.ncols), 100)):
                        v = sheet.cell_value(r, c)
                        ctype = sheet.cell_type(r, c) if hasattr(sheet, "cell_type") else 0
                        if ctype == 3 and v:
                            try:
                                v = xlrd.xldate.xldate_as_datetime(v, book.datemode).strftime("%Y-%m-%d")
                            except (ValueError, TypeError, OverflowError):
                                pass
                        elif ctype == 0:
                            v = None
                        elif isinstance(v, str):
                            v = " ".join(v.split()) or None
                        vals.append(v)
                    while vals and vals[-1] is None:
                        vals.pop()
                    rows.append(vals)
                while rows and not rows[-1]:
                    rows.pop()
                if rows:
                    sheets.append({"name": sheet.name, "state": "visible", "rows": rows})
            return {"sheets": sheets}
        return {"sheets": []}

    def _split_text(
        self, text: str, *, strategy: str, chunk_size: int, chunk_overlap: int
    ) -> list[Chunk]:
        _, size, overlap = normalize_chunk_config(strategy, chunk_size, chunk_overlap)
        tabular = self._split_table_blocks(text, strategy=strategy, size=size, overlap=overlap)
        if tabular is not None:
            return tabular
        if strategy == "semantic":
            return self._chunker.split_by_semantic(text)
        return self._chunker.split_by_fixed(text, chunk_size=size, chunk_overlap=overlap)
