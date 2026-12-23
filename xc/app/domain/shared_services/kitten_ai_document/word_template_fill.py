"""用租户模板库中的 Word(.docx) 模板填充真实数据，保持原版式。

支持两类真实企业模板：

- 带 ``{{字段}}`` / ``${字段}`` / ``{% 字段 %}`` / ``[[字段]]`` 占位符的合同、函件；
- 没有占位符但含明细表格的对账单、送货单（按表头定位列，克隆模板数据行写入）。

所有写入值来自调用方提供的真实记录或 values，不编造数据；模板中找不到来源的
字段留空并放入 ``unmapped_labels``。
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import date, datetime
from io import BytesIO
from typing import Any, Callable

_PLACEHOLDER_PATTERNS = (
    re.compile(r"\{\{\s*([^}]+?)\s*\}\}"),
    re.compile(r"\{\%\s*([^\%]+?)\s*\%\}"),
    re.compile(r"\$\{\s*([^}]+?)\s*\}"),
    re.compile(r"\[\[\s*([^\]]+?)\s*\]\]"),
)
_FOOTER_ROW_RE = re.compile(
    r"^(合计|总计|小计|共计|总金额|总价|大写|备注[:：]|制单|审核|签收|签字|盖章|"
    r"欠款人|欠款单位|送货|负责人|经手人)|(合计|总计|小计|共计)"
)

MapLabels = Callable[[list[str]], tuple[dict[str, str], list[str]]]


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _replace_placeholders_text(
    text: str,
    values: dict[str, Any],
    used: set[str],
    missing: set[str],
) -> str:
    result = text
    for pattern in _PLACEHOLDER_PATTERNS:

        def _replace(match: re.Match[str]) -> str:
            key = str(match.group(1) or "").strip()
            if key in values:
                used.add(key)
                return _display(values[key])
            missing.add(key)
            return match.group(0)

        result = pattern.sub(_replace, result)
    return result


def _fill_paragraph(
    paragraph: Any,
    values: dict[str, Any],
    used: set[str],
    missing: set[str],
    replacements: dict[str, Any] | None = None,
) -> None:
    original = paragraph.text
    updated = _replace_placeholders_text(original, values, used, missing)
    for old_text, new_value in (replacements or {}).items():
        old = str(old_text or "")
        if old and old in updated:
            updated = updated.replace(old, _display(new_value))
    if updated == original:
        return
    runs = list(paragraph.runs)
    if not runs:
        paragraph.add_run(updated)
        return
    # 整段替换文本放入首个 run，保留该段字体/样式；清除其余 run 避免残留。
    runs[0].text = updated
    for run in runs[1:]:
        parent = run._element.getparent()
        if parent is not None:
            parent.remove(run._element)


def _set_cell_text(cell: Any, value: Any) -> None:
    text = _display(value)
    paragraphs = list(cell.paragraphs)
    for extra in paragraphs[1:]:
        parent = extra._element.getparent()
        if parent is not None:
            parent.remove(extra._element)
    paragraph = cell.paragraphs[0]
    runs = list(paragraph.runs)
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            parent = run._element.getparent()
            if parent is not None:
                parent.remove(run._element)
    elif text:
        paragraph.add_run(text)


def _unique_cells(cells: list[Any]) -> list[Any]:
    seen: set[Any] = set()
    picked: list[Any] = []
    for cell in cells:
        tc = getattr(cell, "_tc", None)
        key = tc if tc is not None else cell
        if key in seen:
            continue
        seen.add(key)
        picked.append(cell)
    return picked


def _row_texts(row: Any) -> list[str]:
    return [str(cell.text or "").strip() for cell in row.cells]


def _is_footer_row(row: Any) -> bool:
    texts = [text for text in _row_texts(row) if text]
    if not texts:
        return False
    return bool(_FOOTER_ROW_RE.match(texts[0].replace(" ", "").replace("\u3000", "")))


def _has_placeholder(text: str) -> bool:
    return any(pattern.search(text) for pattern in _PLACEHOLDER_PATTERNS)


def _fill_table(
    table: Any,
    records: list[dict[str, Any]],
    map_labels: MapLabels,
    field_mapping: dict[str, str],
    unmapped: list[str],
) -> int:
    rows = list(table.rows)
    if not rows:
        return 0
    header_index = 0
    header_labels: list[str] = []
    mapping: dict[str, str] = {}
    for index, row in enumerate(rows[:3]):
        labels = list(dict.fromkeys(text for text in _row_texts(row) if text))
        if not labels:
            continue
        candidate, _ = map_labels(labels)
        if len(candidate) > len(mapping):
            header_index, header_labels, mapping = index, labels, candidate
    if not mapping:
        return 0
    field_mapping.update(mapping)
    for label in header_labels:
        if label not in mapping and label not in unmapped:
            unmapped.append(label)

    normalized_records: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        normalized = {
            label: record.get(source_key)
            for label, source_key in mapping.items()
            if source_key in record
        }
        if any(value not in (None, "") for value in normalized.values()):
            normalized_records.append(normalized)
    if not normalized_records:
        return 0

    all_rows = list(table.rows)
    data_rows: list[Any] = []
    footer_row = None
    for row in all_rows[header_index + 1 :]:
        if _is_footer_row(row):
            footer_row = row
            break
        data_rows.append(row)

    capacity = len(data_rows)
    extra = max(len(normalized_records) - capacity, 0)
    if extra:
        if data_rows:
            template_tr = data_rows[-1]._tr
            anchor_tr = template_tr
            for _ in range(extra):
                new_tr = deepcopy(template_tr)
                anchor_tr.addnext(new_tr)
                anchor_tr = new_tr
        else:
            template_tr = (footer_row or all_rows[header_index])._tr
            for _ in range(extra):
                new_tr = deepcopy(template_tr)
                if footer_row is not None:
                    footer_row._tr.addprevious(new_tr)
                else:
                    template_tr.getparent().append(new_tr)
        data_rows = list(table.rows)[header_index + 1 : header_index + 1 + capacity + extra]

    labels_per_col = _row_texts(table.rows[header_index])
    written = 0
    filled_tc_ids: set[Any] = set()
    for offset, normalized in enumerate(normalized_records):
        if offset >= len(data_rows):
            break
        row = data_rows[offset]
        seen: set[Any] = set()
        cells = list(row.cells)
        for col_index, cell in enumerate(cells):
            if col_index >= len(labels_per_col):
                break
            tc = getattr(cell, "_tc", None)
            key = tc if tc is not None else cell
            if key in seen:
                continue
            seen.add(key)
            filled_tc_ids.add(key)
            label = labels_per_col[col_index]
            source_key = mapping.get(label)
            if source_key and label in normalized:
                _set_cell_text(cell, normalized.get(label))
            elif not _has_placeholder(str(cell.text or "")):
                # 没有数据来源的列不能保留模板里的旧样例行内容。
                _set_cell_text(cell, "")
        written += 1

    # 模板自带样例行或多余的空白行：清空文本，避免残留旧打印数据。
    for row in data_rows[len(normalized_records) :]:
        seen: set[Any] = set()
        for cell in list(row.cells):
            tc = getattr(cell, "_tc", None)
            key = tc if tc is not None else cell
            if key in seen or key in filled_tc_ids:
                continue
            seen.add(key)
            if not _has_placeholder(str(cell.text or "")):
                _set_cell_text(cell, "")
    # 合计/截止等表尾行保留静态文字标签，但清空旧金额，避免打印出过期的合计。
    if footer_row is not None:
        seen = set()
        for col_index, cell in enumerate(list(footer_row.cells)):
            if col_index == 0:
                continue
            tc = getattr(cell, "_tc", None)
            key = tc if tc is not None else cell
            if key in seen:
                continue
            seen.add(key)
            text = str(cell.text or "").strip()
            if not _has_placeholder(text) and re.search(r"[0-9０-９￥¥]", text):
                _set_cell_text(cell, "")
    return written


def _iter_all_tables(tables: list[Any]):
    for table in tables:
        yield table
        for row in table.rows:
            for cell in _unique_cells(list(row.cells)):
                yield from _iter_all_tables(list(cell.tables))


def _iter_all_paragraphs(doc: Any):
    seen: set[Any] = set()

    def walk(container: Any) -> Any:
        for paragraph in container.paragraphs:
            key = paragraph._p
            if key in seen:
                continue
            seen.add(key)
            yield paragraph
        for table in container.tables:
            for row in table.rows:
                for cell in _unique_cells(list(row.cells)):
                    yield from walk(cell)
        for section in getattr(container, "sections", []):
            for part in (section.header, section.footer):
                yield from walk(part)

    yield from walk(doc)


def fill_word_document_content(
    template_path: str,
    *,
    records: list[dict[str, Any]] | None = None,
    values: dict[str, Any] | None = None,
    replacements: dict[str, Any] | None = None,
    map_labels: MapLabels,
    field_mapping: dict[str, str] | None = None,
) -> dict[str, Any]:
    """打开 docx 模板，写入占位符值与表格明细，返回填充后的字节内容。"""
    from docx import Document

    doc = Document(template_path)
    source_records = [record for record in (records or []) if isinstance(record, dict)]
    context_values = {
        str(key): value for key, value in (values or {}).items() if value not in (None, "")
    }
    # values 未覆盖的占位符字段，尝试从首条记录或字段映射补齐。
    placeholder_tokens: list[str] = []
    for paragraph in _iter_all_paragraphs(doc):
        text = paragraph.text or ""
        for pattern in _PLACEHOLDER_PATTERNS:
            for match in pattern.finditer(text):
                token = str(match.group(1) or "").strip()
                if token and token not in placeholder_tokens:
                    placeholder_tokens.append(token)
    pending_tokens = [token for token in placeholder_tokens if token not in context_values]
    if pending_tokens and source_records:
        token_mapping, _ = map_labels(pending_tokens)
        for token in pending_tokens:
            direct = next(
                (record[token] for record in source_records if record.get(token) not in (None, "")),
                None,
            )
            if direct not in (None, ""):
                context_values[token] = direct
                continue
            source_key = token_mapping.get(token)
            if not source_key:
                continue
            value = next(
                (
                    record[source_key]
                    for record in source_records
                    if record.get(source_key) not in (None, "")
                ),
                None,
            )
            if value not in (None, ""):
                context_values[token] = value

    mapping: dict[str, str] = dict(field_mapping or {})
    unmapped: list[str] = []
    written_rows = 0
    for table in _iter_all_tables(list(doc.tables)):
        written_rows = max(
            written_rows,
            _fill_table(table, source_records, map_labels, mapping, unmapped),
        )

    used: set[str] = set()
    missing: set[str] = set()
    for paragraph in _iter_all_paragraphs(doc):
        _fill_paragraph(paragraph, context_values, used, missing, replacements)

    buffer = BytesIO()
    doc.save(buffer)
    if not written_rows and context_values:
        written_rows = 1
    return {
        "content": buffer.getvalue(),
        "written_rows": written_rows,
        "skipped_rows": max(len(source_records) - written_rows, 0),
        "field_mapping": mapping,
        "unmapped_labels": unmapped,
        "unfilled_placeholders": sorted(missing),
    }


__all__ = ["fill_word_document_content"]
