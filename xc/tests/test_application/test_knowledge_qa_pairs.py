"""知识库问答对（FAQ 模式）测试。

覆盖：
- 列表 / CSV / JSON 归一化与去重、非法输入
- 问答对写入、覆盖与按租户隔离
- 问答对参与检索：问题命中、答案作为证据、元数据可追溯
- 删除只影响当前租户
- 随数据集快照持久化
- 导出/导入携带问答对
"""

from __future__ import annotations

import csv
import io
import json

import pytest

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag.qa_pairs import normalize_qa_pairs
from app.application.dataset_rag_app_service import DatasetRagApplicationService

_PAIRS = [
    {"question": "退款多久到账？", "answer": "审核通过后 1-3 个工作日原路退回。"},
    {"question": "如何开发票？", "answer": "在订单详情页点击「申请发票」。"},
]


def _service(tmp_path) -> DatasetRagApplicationService:
    return DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )


def _ctx(tenant: str = "t1", *, write: bool = True) -> DatasetAccessContext:
    permissions = {"dataset.read"}
    if write:
        permissions.add("dataset.write")
    return DatasetAccessContext(
        actor_id="alice",
        tenant_id=tenant,
        permissions=frozenset(permissions),
        is_admin=False,
    )


def _query(service: DatasetRagApplicationService, question: str, *, tenant: str = "t1") -> dict:
    return service.query(
        dataset_id="kb-faq",
        query=question,
        top_k=3,
        retrieval_mode="keyword",
        access_context=_ctx(tenant),
    )


def test_normalize_accepts_list_csv_and_json() -> None:
    assert len(normalize_qa_pairs(_PAIRS)) == 2
    assert len(normalize_qa_pairs([["问：退款？", "答：三天"], ["问：发票？", "答：订单页"]])) == 2
    csv_text = "question,answer\n退款多久到账？,1-3 个工作日\n"
    assert normalize_qa_pairs(csv_text)[0]["answer"] == "1-3 个工作日"
    tsv_text = "问题\t答案\n退款多久到账？\t1-3 个工作日\n"
    assert normalize_qa_pairs(tsv_text)[0]["question"] == "退款多久到账？"
    json_text = '[{"q": "退款多久到账？", "a": "1-3 个工作日"}]'
    assert normalize_qa_pairs(json_text)[0]["answer"] == "1-3 个工作日"
    assert normalize_qa_pairs("") == []
    assert normalize_qa_pairs(None) == []


def test_normalize_dedupes_and_rejects_unknown_shape() -> None:
    duplicated = [_PAIRS[0], dict(_PAIRS[0]), _PAIRS[1]]
    pairs = normalize_qa_pairs(duplicated)
    assert len(pairs) == 2
    assert pairs[0]["qa_id"].startswith("qa_")
    with pytest.raises(ValueError):
        normalize_qa_pairs(42)


def test_pairs_roundtrip_replace_and_append(tmp_path) -> None:
    service = _service(tmp_path)
    saved = service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())
    assert saved["success"] is True and saved["count"] == 2

    listed = service.qa_pairs("kb-faq", tenant_id="t1", access_context=_ctx())
    assert [row["question"] for row in listed["pairs"]] == ["退款多久到账？", "如何开发票？"]

    appended = service.set_qa_pairs(
        "kb-faq",
        [{"question": "支持换货吗？", "answer": "支持，七天内。"}],
        replace=False,
        access_context=_ctx(),
    )
    assert appended["total"] == 3

    replaced = service.set_qa_pairs("kb-faq", _PAIRS[:1], access_context=_ctx())
    assert replaced["total"] == 1


def test_pairs_are_isolated_per_tenant(tmp_path) -> None:
    service = _service(tmp_path)
    service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t1"))
    assert service.qa_pairs("kb-faq", tenant_id="t1", access_context=_ctx("t1"))["total"] == 2
    assert service.qa_pairs("kb-faq", tenant_id="t2", access_context=_ctx("t2"))["total"] == 0
    assert _query(service, "退款多久到账？", tenant="t2")["chunks"] == []


def test_pairs_participate_in_retrieval_without_documents(tmp_path) -> None:
    service = _service(tmp_path)
    service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())

    result = _query(service, "退款多久到账？")

    assert result["success"] is True
    assert result["chunks"], "问答对应在无文档时也能命中"
    top = result["chunks"][0]
    assert "1-3 个工作日原路退回" in top["text"]
    assert top["metadata"]["type"] == "qa"
    assert top["metadata"]["question"] == "退款多久到账？"
    assert result["grounding"] > 0.5


def test_pairs_skip_when_metadata_filter_present(tmp_path) -> None:
    service = _service(tmp_path)
    service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())

    result = service.query(
        dataset_id="kb-faq",
        query="退款多久到账？",
        top_k=3,
        retrieval_mode="keyword",
        metadata_filter={"tag": "faq"},
        access_context=_ctx(),
    )

    assert result["success"] is True
    assert result["chunks"] == []


def test_delete_clears_only_current_tenant(tmp_path) -> None:
    service = _service(tmp_path)
    service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t1"))
    service.set_qa_pairs(
        "kb-faq",
        [{"question": "t2 的问题", "answer": "t2 的答案"}],
        access_context=_ctx("t2"),
    )

    removed = service.delete_qa_pairs("kb-faq", tenant_id="t1", access_context=_ctx("t1"))

    assert removed == {"success": True, "dataset_id": "kb-faq", "removed": 2}
    assert service.qa_pairs("kb-faq", tenant_id="t1", access_context=_ctx("t1"))["total"] == 0
    assert service.qa_pairs("kb-faq", tenant_id="t2", access_context=_ctx("t2"))["total"] == 1


def test_pairs_persist_across_service_instances(tmp_path) -> None:
    _service(tmp_path).set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())
    reopened = _service(tmp_path)

    assert reopened.qa_pairs("kb-faq", tenant_id="t1", access_context=_ctx())["total"] == 2
    assert _query(reopened, "如何开发票？")["chunks"]


def test_export_import_carries_pairs(tmp_path) -> None:
    service = _service(tmp_path)
    service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())
    exported = service.export_dataset("kb-faq", tenant_id="t1", access_context=_ctx())
    assert exported["qa_pair_count"] == 2

    other = _service(tmp_path / "restored")
    restored = other.import_dataset(
        "kb-restored", exported, overwrite=True, access_context=_ctx("t1")
    )

    assert restored["success"] is True and restored["qa_pair_count"] == 2
    assert other.qa_pairs("kb-restored", tenant_id="t1", access_context=_ctx())["total"] == 2

@pytest.mark.parametrize(
    "payload",
    [
        [{"question": "missing answer"}],
        [{"unexpected": "value"}],
        [{"question": "valid", "answer": "valid"}, {"question": "invalid"}],
        "question\nonly one column",
        "question,answer\n",
        "question,answer\nvalid,answer\ninvalid",
        "question,answer,extra\nvalid,answer,extra",
        "审批规则\t仅管理员\t禁止外发",
        "订单,状态\t已完成,禁止退款",
        '问题,"未闭合',
        "问题,答案,",
        "问题\t答案\t",
        "question,answer\nvalid,answer\n,,",
        '[{"question": "missing answer"}]',
        "",
    ],
)
@pytest.mark.parametrize("replace", [True, False])
def test_invalid_faq_write_preserves_both_tenants(tmp_path, payload, replace) -> None:
    service = _service(tmp_path)
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS[:1], access_context=_ctx("t2"))["success"]
    before = (tmp_path / "datasets.json").read_bytes()
    result = service.set_qa_pairs(
        "kb-faq", payload, replace=replace, access_context=_ctx()
    )
    assert result["success"] is False
    assert (tmp_path / "datasets.json").read_bytes() == before
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == 2
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 1


@pytest.mark.parametrize("payload", [[], "[]"])
def test_explicit_empty_faq_write_clears_only_current_tenant(tmp_path, payload) -> None:
    service = _service(tmp_path)
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t2"))["success"]
    result = service.set_qa_pairs("kb-faq", payload, access_context=_ctx())
    assert result["success"] is True and result["total"] == 0
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == 0
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 2


def test_faq_capacity_rejects_uncommitted_rows_and_preserves_other_tenants(tmp_path) -> None:
    from app.application.dataset_rag.qa_pairs import MAX_QA_PAIRS

    service = _service(tmp_path)
    rows = [{"question": f"Q{i}", "answer": f"A{i}"} for i in range(MAX_QA_PAIRS)]
    assert service.set_qa_pairs("kb-faq", rows[:-1], access_context=_ctx())["success"]
    final_row = [rows[-1]]
    appended = service.set_qa_pairs(
        "kb-faq", final_row, replace=False, access_context=_ctx("t2")
    )
    assert appended["success"] is True and appended["total"] == 1
    duplicate = service.set_qa_pairs(
        "kb-faq", final_row, replace=False, access_context=_ctx("t2")
    )
    assert duplicate["success"] is True and duplicate["total"] == 1
    before = (tmp_path / "datasets.json").read_bytes()
    extra = [{"question": "overflow", "answer": "not stored"}]
    for payload, context, replace in (
        (extra, _ctx(), False),
        (extra, _ctx("t2"), False),
        (rows + extra, _ctx(), True),
        (rows, _ctx(), True),
    ):
        rejected = service.set_qa_pairs(
            "kb-faq", payload, replace=replace, access_context=context
        )
        assert rejected["success"] is False
        assert (tmp_path / "datasets.json").read_bytes() == before
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == MAX_QA_PAIRS - 1
    other_pairs = reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["pairs"]
    assert other_pairs[0]["question"] == rows[-1]["question"]
    replaced = reopened.set_qa_pairs("kb-faq", extra, access_context=_ctx())
    assert replaced["success"] is True and replaced["total"] == 1
    assert _service(tmp_path).qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 1


@pytest.mark.parametrize("field,limit", [("question", 500), ("answer", 5000)])
@pytest.mark.parametrize("fmt", ["list", "json", "csv", "tsv"])
@pytest.mark.parametrize("replace", [True, False])
def test_overlong_faq_write_preserves_snapshot(tmp_path, field, limit, fmt, replace) -> None:
    service = _service(tmp_path)
    pair = {"question": "问题", "answer": "答案"}
    pair[field] = "规" * limit
    assert service.set_qa_pairs("kb-faq", [pair], access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t2"))["success"]
    before = (tmp_path / "datasets.json").read_bytes()
    rows = [pair, {**pair, field: pair[field] + "禁止"}]
    if fmt == "json":
        payload = json.dumps(rows, ensure_ascii=False)
    elif fmt in {"csv", "tsv"}:
        stream = io.StringIO()
        writer = csv.writer(stream, delimiter="\t" if fmt == "tsv" else ",")
        writer.writerow(["question", "answer"])
        writer.writerows((row["question"], row["answer"]) for row in rows)
        payload = stream.getvalue()
    else:
        payload = rows
    result = service.set_qa_pairs("kb-faq", payload, replace=replace, access_context=_ctx())
    assert result["success"] is False
    assert "exceeds" in result["message"]
    assert (tmp_path / "datasets.json").read_bytes() == before
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["pairs"][0][field] == pair[field]
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 2


@pytest.mark.parametrize("field,limit", [("question", 500), ("answer", 5000)])
def test_overlong_faq_suffix_collision_rejected_before_dedupe(field, limit) -> None:
    pair = {"question": "问题", "answer": "答案"}
    rows = [{**pair, field: "规" * limit + suffix} for suffix in ("允许", "禁止")]
    with pytest.raises(ValueError, match="exceeds"):
        normalize_qa_pairs(rows, strict=True)
    assert len(normalize_qa_pairs(rows)) == 1


@pytest.mark.parametrize(
    ("payload", "question", "answer"),
    [
        ('订单,"已完成\t禁止退款"', "订单", "已完成\t禁止退款"),
        ('订单\t"已完成,禁止退款"', "订单", "已完成,禁止退款"),
        ('"订单,状态"\t"仅管理员\t禁止外发\n禁止退款"', "订单,状态", "仅管理员\t禁止外发\n禁止退款"),
        ('"订单\n状态","含有""引号"""', "订单\n状态", '含有"引号"'),
    ],
)
def test_quoted_faq_and_json_editor_roundtrip(tmp_path, payload, question, answer) -> None:
    service = _service(tmp_path)
    pair = {"question": question, "answer": answer}
    assert service.set_qa_pairs("kb-faq", [pair], access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t2"))["success"]
    before = service.qa_pairs("kb-faq", access_context=_ctx())["pairs"]
    assert service.set_qa_pairs("kb-faq", payload, access_context=_ctx())["success"]
    editor_text = json.dumps([pair], ensure_ascii=False, indent=2)
    assert service.set_qa_pairs("kb-faq", editor_text, access_context=_ctx())["success"]
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["pairs"] == before
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 2

@pytest.mark.parametrize("delimiter", [",", "\t"])
@pytest.mark.parametrize(
    "first",
    [
        ("question", "question"),
        ("answer", "answer"),
        ("问题", "问题"),
        ("答案", "答案"),
        ("q", "questions"),
        ("a", "answers"),
        ("answer", "question"),
    ],
)
@pytest.mark.parametrize("with_tail", [False, True])
def test_strict_faq_import_preserves_non_header_first_row(tmp_path, delimiter, first, with_tail) -> None:
    service = _service(tmp_path)
    rows = [first]
    if with_tail:
        rows.append(("真实问题", "真实答案"))
    stream = io.StringIO(newline="")
    csv.writer(stream, delimiter=delimiter).writerows(rows)
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t2"))["success"]
    expected = normalize_qa_pairs(rows, strict=True)
    assert service.set_qa_pairs("kb-faq", stream.getvalue(), access_context=_ctx())["success"]
    reopened = _service(tmp_path)
    stored = reopened.qa_pairs("kb-faq", access_context=_ctx())["pairs"]
    assert [{key: row[key] for key in ("qa_id", "question", "answer")} for row in stored] == expected
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 2


@pytest.mark.parametrize("delimiter", [",", "\t"])
@pytest.mark.parametrize("header", [("question", "answer"), ("问题", "答案"), (" QUESTIONS ", " Answers "), ("q", "a")])
def test_strict_faq_recognizes_ordered_header(delimiter, header) -> None:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=delimiter)
    writer.writerow(header)
    with pytest.raises(ValueError):
        normalize_qa_pairs(stream.getvalue(), strict=True)
    writer.writerow(("真实问题", "真实答案"))
    assert normalize_qa_pairs(stream.getvalue(), strict=True) == normalize_qa_pairs(
        [("真实问题", "真实答案")], strict=True
    )


@pytest.mark.parametrize("delimiter", [",", "\t"])
def test_non_strict_faq_retains_legacy_header_behavior(delimiter) -> None:
    stream = io.StringIO(newline="")
    csv.writer(stream, delimiter=delimiter).writerows([("question", "questions"), ("真实问题", "真实答案")])
    assert normalize_qa_pairs(stream.getvalue()) == normalize_qa_pairs([("真实问题", "真实答案")])


@pytest.mark.parametrize("delimiter", [",", "\t"])
@pytest.mark.parametrize("field", ["question", "answer"])
def test_strict_faq_rejects_unquoted_double_quote_without_overwriting(tmp_path, delimiter, field) -> None:
    service = _service(tmp_path)
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS[:1], access_context=_ctx("t2"))["success"]
    before = (tmp_path / "datasets.json").read_bytes()
    row = ['bad"question', "valid"] if field == "question" else ["valid", 'bad"answer']
    payload = delimiter.join(row)
    with pytest.raises(ValueError, match="unquoted double quote"):
        normalize_qa_pairs(payload, strict=True)
    assert normalize_qa_pairs(payload) == normalize_qa_pairs([row])
    header_payload = delimiter.join(["question", "answer"]) + "\n" + payload
    for invalid in (payload, header_payload):
        for replace in (True, False):
            result = service.set_qa_pairs("kb-faq", invalid, replace=replace, access_context=_ctx())
            assert result["success"] is False
            assert (tmp_path / "datasets.json").read_bytes() == before
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == 2
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 1


@pytest.mark.parametrize("delimiter", [",", "\t"])
def test_strict_faq_accepts_escaped_double_quotes(delimiter) -> None:
    row = ['quoted "question"', 'quoted "answer"']
    stream = io.StringIO(newline="")
    csv.writer(stream, delimiter=delimiter).writerow(row)
    assert normalize_qa_pairs(stream.getvalue(), strict=True) == normalize_qa_pairs([row], strict=True)


@pytest.mark.parametrize("fmt", ["list", "json", "csv", "tsv"])
@pytest.mark.parametrize("replace", [True, False])
@pytest.mark.parametrize("rows", [
    [{"question": "A", "answer": "B\x00C"}],
    [{"question": "A\x00B", "answer": "C"}],
    [{"question": "A", "answer": "B\x00C"}, {"question": "A\x00B", "answer": "C"}],
])
def test_nul_faq_write_rejects_before_persistence(tmp_path, fmt, replace, rows) -> None:
    service = _service(tmp_path)
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS[:1], access_context=_ctx("t2"))["success"]
    before = (tmp_path / "datasets.json").read_bytes()
    if fmt == "json":
        payload = json.dumps(rows)
    elif fmt in {"csv", "tsv"}:
        stream = io.StringIO(newline="")
        csv.writer(stream, delimiter="\t" if fmt == "tsv" else ",").writerows(
            (row["question"], row["answer"]) for row in rows
        )
        payload = stream.getvalue()
    else:
        payload = rows
    with pytest.raises(ValueError, match="NUL"):
        normalize_qa_pairs(payload, strict=True)
    result = service.set_qa_pairs("kb-faq", payload, replace=replace, access_context=_ctx())
    assert result["success"] is False
    assert "NUL" in result["message"]
    assert (tmp_path / "datasets.json").read_bytes() == before
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == 2
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 1


def test_nul_faq_legacy_read_and_normal_identity_unchanged() -> None:
    rows = [{"question": "A", "answer": "B\x00C"}, {"question": "A\x00B", "answer": "C"}]
    legacy = normalize_qa_pairs(rows)
    assert len(legacy) == 2 and legacy[0]["qa_id"] == legacy[1]["qa_id"]
    normal = [{"question": "A", "answer": "B"}, {"question": "A", "answer": "B"}]
    assert normalize_qa_pairs(normal, strict=True) == normalize_qa_pairs(normal)
    assert len(normalize_qa_pairs(normal, strict=True)) == 1
    assert normalize_qa_pairs([], strict=True) == []

@pytest.mark.parametrize("payload", [
    '[{"question":"first","question":"second","answer":"valid"}]',
    '[{"question":"valid","answer":"first","answer":"second"}]',
    '{"question":"valid","answer":"valid","nested":{"key":1,"key":2}}',
    r'[{"question":"first","\u0071uestion":"second","answer":"valid"}]',
    "[" * 10000 + "0" + "]" * 10000,
    '{"question":"valid","answer":' + "[" * 10000 + "0" + "]" * 10000 + "}",
])
@pytest.mark.parametrize("replace", [True, False])
def test_ambiguous_or_recursive_faq_json_preserves_snapshot(tmp_path, payload, replace) -> None:
    service = _service(tmp_path)
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS[:1], access_context=_ctx("t2"))["success"]
    before = (tmp_path / "datasets.json").read_bytes()
    with pytest.raises(ValueError, match="qa pairs JSON is not valid"):
        normalize_qa_pairs(payload, strict=True)
    result = service.set_qa_pairs("kb-faq", payload, replace=replace, access_context=_ctx())
    assert result["success"] is False
    assert (tmp_path / "datasets.json").read_bytes() == before
    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == 2
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 1


def test_strict_faq_json_preserves_valid_and_legacy_duplicate_behavior() -> None:
    assert normalize_qa_pairs(json.dumps(_PAIRS), strict=True) == normalize_qa_pairs(_PAIRS, strict=True)
    assert normalize_qa_pairs("[]", strict=True) == []
    payload = '[{"question":"first","question":"second","answer":"valid"}]'
    assert normalize_qa_pairs(payload) == normalize_qa_pairs([("second", "valid")])


@pytest.mark.parametrize("replace", [True, False])
@pytest.mark.parametrize("as_json", [False, True])
def test_nul_character_in_faq_rejected_without_mutating_snapshot(
    tmp_path, replace: bool, as_json: bool
) -> None:
    service = _service(tmp_path)
    initial = [{"question": "发货周期", "answer": "3天内发货"}]
    assert service.set_qa_pairs("kb-faq", initial, access_context=_ctx())["success"]
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t2"))["success"]
    before = (tmp_path / "datasets.json").read_bytes()

    colliding = [
        {"question": "A", "answer": "B\x00C"},
        {"question": "A\x00B", "answer": "C"},
    ]
    payload = json.dumps(colliding, ensure_ascii=False) if as_json else colliding
    result = service.set_qa_pairs("kb-faq", payload, replace=replace, access_context=_ctx())
    assert result["success"] is False
    assert "NUL" in result["message"]
    assert (tmp_path / "datasets.json").read_bytes() == before

    reopened = _service(tmp_path)
    assert reopened.qa_pairs("kb-faq", access_context=_ctx())["total"] == 1
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 2

@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("SKU", "ABc-123"), ("SKU", "abc-123")),
        (("SKU ABC", "same"), ("SKU abc", "same")),
        (("SKU", "Straße"), ("SKU", "STRASSE")),
    ],
)
@pytest.mark.parametrize("append", [False, True])
def test_case_sensitive_faq_backup_roundtrip(tmp_path, first, second, append) -> None:
    service = _service(tmp_path)
    rows = [
        {"question": question, "answer": answer}
        for question, answer in (first, second)
    ]
    expected = [
        normalize_qa_pairs([row], strict=True)[0]
        for row in rows
    ]
    assert expected[0]["qa_id"] != expected[1]["qa_id"]
    assert normalize_qa_pairs(rows, strict=True) == expected
    assert normalize_qa_pairs(rows) == expected
    assert service.set_qa_pairs("kb-faq", _PAIRS, access_context=_ctx("t2"))["success"]
    if append:
        assert service.set_qa_pairs("kb-faq", rows[:1], access_context=_ctx())["success"]
        assert service.set_qa_pairs(
            "kb-faq", rows[1:], replace=False, access_context=_ctx()
        )["success"]
    else:
        assert service.set_qa_pairs("kb-faq", rows, access_context=_ctx())["success"]
    duplicate = service.set_qa_pairs("kb-faq", rows, replace=False, access_context=_ctx())
    assert duplicate["success"] and duplicate["total"] == 2

    reopened = _service(tmp_path)
    exported = reopened.export_dataset("kb-faq", access_context=_ctx())
    assert exported["success"] and exported["qa_pair_count"] == 2
    assert exported["qa_pairs"] == [{**pair, "tenant_id": "t1"} for pair in expected]
    assert reopened.qa_pairs("kb-faq", access_context=_ctx("t2"))["total"] == 2

    target = "kb-restored"
    assert reopened.set_qa_pairs(target, _PAIRS, access_context=_ctx("t2"))["success"]
    other_before = reopened.qa_pairs(target, access_context=_ctx("t2"))["pairs"]
    restored = reopened.import_dataset(target, exported, overwrite=True, access_context=_ctx())
    assert restored["success"] and restored["qa_pair_count"] == 2
    persisted = _service(tmp_path)
    assert persisted.qa_pairs(target, access_context=_ctx())["pairs"] == exported["qa_pairs"]
    assert persisted.qa_pairs(target, access_context=_ctx("t2"))["pairs"] == other_before

    repeated = {**exported, "qa_pairs": exported["qa_pairs"] * 2, "qa_pair_count": 4}
    before = (tmp_path / "datasets.json").read_bytes()
    rejected = persisted.import_dataset(target, repeated, overwrite=True, access_context=_ctx())
    assert not rejected["success"] and rejected["error_code"] == "dataset_import_invalid"
    assert (tmp_path / "datasets.json").read_bytes() == before
