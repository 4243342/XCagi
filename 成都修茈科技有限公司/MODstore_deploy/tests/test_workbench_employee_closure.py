"""员工上岗闭环组件：知识绑定、宿主地址回退、转人工通知触发。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from modstore_server.workbench import employee_commands as ec


def test_parse_knowledge_memories_filters_invalid():
    entries = ec._parse_knowledge_memories(
        [
            {"title": " 退款转人工 ", "category": "规则", "content": " 退款必须转人工 "},
            {"title": "空内容", "content": "  "},
            "bad",
            {"content": "无标题记忆"},
        ]
    )
    assert entries == [
        {"title": "退款转人工", "category": "规则", "content": "退款必须转人工"},
        {"title": "基础记忆", "category": "事实", "content": "无标题记忆"},
    ]


def test_resolve_fhd_base_url_prefers_explicit_then_env(monkeypatch):
    monkeypatch.setenv("FHD_BASE_URL", "http://env-host:9000/")
    assert ec._resolve_fhd_base_url("http://explicit:8000/") == "http://explicit:8000"
    assert ec._resolve_fhd_base_url("") == "http://env-host:9000"
    monkeypatch.delenv("FHD_BASE_URL", raising=False)
    assert ec._resolve_fhd_base_url(None) == ""


class _FakeUpload:
    def __init__(self, filename: str, data: bytes = b"x"):
        self.filename = filename
        self._data = data

    async def read(self) -> bytes:
        return self._data


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "modstore.db"))
    import modstore_server.models as models

    models._engine = None
    models._SessionFactory = None
    models.init_db()
    return models


@pytest.mark.asyncio
async def test_employee_bind_knowledge_writes_manifest_and_docs(tmp_path, monkeypatch, isolated_db):
    lib = tmp_path / "library"
    pack = lib / "emp-consult"
    pack.mkdir(parents=True)
    manifest = {
        "id": "emp-consult",
        "employee_config_v2": {"cognition": {"agent": {"system_prompt": "你是技术顾问"}}},
    }
    (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    recorded: list[dict] = []

    async def fake_upload_document(**kwargs):
        recorded.append({"coll_id": kwargs["coll_id"], "filename": kwargs["file"].filename})
        return {"ok": True}

    import modstore_server.knowledge_v2_documents as kb_docs

    monkeypatch.setattr(kb_docs, "upload_document", fake_upload_document)

    ports = ec.EmployeeCommandPorts(
        database=isolated_db.get_session_factory,
        library=lambda: lib,
        materialize=lambda *_a, **_k: True,
    )

    res = await ec.employee_bind_knowledge(
        "emp-consult",
        json.dumps(
            [{"title": "只答资料内问题", "category": "规则", "content": "资料外的问题说明会转人工"}]
        ),
        [_FakeUpload("manual.pdf")],
        SimpleNamespace(id=7, is_admin=False),
        ports=ports,
    )
    assert res["ok"] is True
    assert res["written"] == {"memories": 1, "files": 1}
    assert res["failed"] == []
    assert recorded[-1]["filename"] == "manual.pdf"
    assert any(
        row["filename"].startswith("memory-1-") and row["filename"].endswith(".txt")
        for row in recorded
    )

    saved = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    kb = saved["employee_config_v2"]["cognition"]["knowledge"]
    assert kb["enabled"] is True
    assert kb["collection_ids"] == [res["collection_id"]]
    assert (
        saved["employee_config_v2"]["metadata"]["knowledge_collection_id"] == res["collection_id"]
    )


@pytest.mark.asyncio
async def test_employee_bind_knowledge_persists_memories_when_embedding_unavailable(
    tmp_path, monkeypatch, isolated_db
):
    lib = tmp_path / "library"
    pack = lib / "emp-mem"
    pack.mkdir(parents=True)
    manifest = {
        "id": "emp-mem",
        "employee_config_v2": {"cognition": {"agent": {"system_prompt": "你是顾问"}}},
    }
    (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    async def failing_upload_document(**_kwargs):
        raise HTTPException(503, "知识库向量服务不可用：未配置可用 Embedding Key")

    import modstore_server.knowledge_v2_documents as kb_docs

    monkeypatch.setattr(kb_docs, "upload_document", failing_upload_document)

    ports = ec.EmployeeCommandPorts(
        database=isolated_db.get_session_factory,
        library=lambda: lib,
        materialize=lambda *_a, **_k: True,
    )

    res = await ec.employee_bind_knowledge(
        "emp-mem",
        json.dumps(
            [{"title": "退款转人工", "category": "规则", "content": "超过 500 元必须转人工"}]
        ),
        [],
        SimpleNamespace(id=7, is_admin=False),
        ports=ports,
    )
    assert res["ok"] is True
    assert res["failed"] == []
    assert res["written"] == {"memories": 1, "files": 0}
    assert res["warnings"] and "Embedding Key" in res["warnings"][0]["error"]

    saved = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    v2 = saved["employee_config_v2"]
    assert v2["memory"]["base_memories"] == [
        {"title": "退款转人工", "category": "规则", "content": "超过 500 元必须转人工"}
    ]
    assert v2["metadata"]["base_memory_count"] == 1
    assert v2["cognition"]["knowledge"]["enabled"] is True


@pytest.mark.asyncio
async def test_employee_bench_record_roundtrip(tmp_path):
    lib = tmp_path / "library"
    (lib / "emp-bench").mkdir(parents=True)
    ports = ec.EmployeeCommandPorts(
        database=lambda: None,
        library=lambda: lib,
        materialize=lambda *_a, **_k: True,
    )
    ec._save_bench_record(ports, "emp-bench", {"passed": True, "overall_score": 88.5})
    res = await ec.employee_bench_report(
        "emp-bench", SimpleNamespace(id=7, is_admin=False), ports=ports
    )
    assert res["ok"] is True
    assert res["bench"]["overall_score"] == 88.5
    empty = await ec.employee_bench_report(
        "no-such", SimpleNamespace(id=7, is_admin=False), ports=ports
    )
    assert empty["bench"] is None


@pytest.mark.asyncio
async def test_employee_bench_optimize_updates_manifest_prompt(tmp_path, monkeypatch):
    lib = tmp_path / "library"
    pack = lib / "emp-opt"
    pack.mkdir(parents=True)
    manifest = {
        "id": "emp-opt",
        "version": "1.2.3",
        "identity": {"version": "1.2.3"},
        "name": "售后客服",
        "description": "处理售后",
        "employee_config_v2": {
            "cognition": {"agent": {"system_prompt": "你是售后客服"}},
            "identity": {"version": "1.2.3"},
        },
    }
    (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    ports = ec.EmployeeCommandPorts(
        database=lambda: None, library=lambda: lib, materialize=lambda *_a, **_k: True
    )
    ec._save_bench_record(
        ports,
        "emp-opt",
        {
            "passed": False,
            "overall_score": 55,
            "six_dimension": {
                "dimensions": {
                    "requirement_clarity": {
                        "score": 52,
                        "label": "需求理解",
                        "description": "需求是否被正确理解",
                        "reasons": ["缺少明确输出格式"],
                    }
                }
            },
        },
    )

    from modstore_server.services import llm as llm_services

    monkeypatch.setattr(llm_services, "resolve_platform_bench_llm", lambda: ("litellm", "m"))

    async def fake_dispatch(*_a, **_k):
        return {
            "ok": True,
            "content": json.dumps(
                {
                    "improved_prompt": "你是售后客服，输出必须包含处理步骤",
                    "diff_explanation": "补充输出格式",
                }
            ),
        }

    monkeypatch.setattr(llm_services, "chat_dispatch_via_platform_only", fake_dispatch)
    res = await ec.employee_bench_optimize(
        "emp-opt", "requirement_clarity", SimpleNamespace(id=7, is_admin=False), ports=ports
    )
    assert res["ok"] is True
    assert res["version"] == "1.2.4"
    saved = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    assert saved["employee_config_v2"]["cognition"]["agent"]["system_prompt"] == (
        "你是售后客服，输出必须包含处理步骤"
    )
    assert saved["version"] == "1.2.4"


def test_extract_json_object_handles_fences_and_braces_in_text():
    assert ec._extract_json_object(
        '```json\n{"improved_prompt": "a}b {c", "diff_explanation": "d"}\n```'
    ) == {
        "improved_prompt": "a}b {c",
        "diff_explanation": "d",
    }
    assert ec._extract_json_object(
        '说明：{"improved_prompt":"新说明","diff_explanation":"x"}\n以上'
    ) == {
        "improved_prompt": "新说明",
        "diff_explanation": "x",
    }
    assert ec._extract_json_object('{"improved_prompt": "被截断') is None
    assert ec._extract_json_object("") is None


@pytest.mark.asyncio
async def test_employee_bench_optimize_retries_on_truncated_output(tmp_path, monkeypatch):
    lib = tmp_path / "library"
    pack = lib / "emp-retry"
    pack.mkdir(parents=True)
    (pack / "manifest.json").write_text(
        json.dumps(
            {
                "id": "emp-retry",
                "version": "1.0.9",
                "name": "客服",
                "employee_config_v2": {"cognition": {"agent": {"system_prompt": "旧说明"}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ports = ec.EmployeeCommandPorts(
        database=lambda: None, library=lambda: lib, materialize=lambda *_a, **_k: True
    )
    ec._save_bench_record(
        ports,
        "emp-retry",
        {"six_dimension": {"dimensions": {"domain_delivery": {"score": 40, "label": "领域交付"}}}},
    )

    from modstore_server.services import llm as llm_services

    monkeypatch.setattr(llm_services, "resolve_platform_bench_llm", lambda: ("litellm", "m"))
    calls = []

    async def fake_dispatch(*_a, max_tokens=None, **_k):
        calls.append(max_tokens)
        if len(calls) == 1:
            return {"ok": True, "content": '{"improved_prompt":"未闭合', "finish_reason": "length"}
        return {
            "ok": True,
            "content": "```json\n"
            + json.dumps(
                {"improved_prompt": "新说明", "diff_explanation": "重写"}, ensure_ascii=False
            )
            + "\n```",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(llm_services, "chat_dispatch_via_platform_only", fake_dispatch)
    res = await ec.employee_bench_optimize(
        "emp-retry", "domain_delivery", SimpleNamespace(id=7, is_admin=False), ports=ports
    )
    assert res["ok"] is True
    assert res["improved_prompt"] == "新说明"
    assert res["version"] == "1.1.0"
    assert calls == [6000, 8000]


@pytest.mark.asyncio
async def test_employee_bind_knowledge_requires_items(tmp_path, isolated_db):
    lib = tmp_path / "library"
    (lib / "emp-1").mkdir(parents=True)
    (lib / "emp-1" / "manifest.json").write_text("{}", encoding="utf-8")
    ports = ec.EmployeeCommandPorts(
        database=isolated_db.get_session_factory,
        library=lambda: lib,
        materialize=lambda *_a, **_k: True,
    )
    with pytest.raises(HTTPException) as exc:
        await ec.employee_bind_knowledge(
            "emp-1", "[]", [], SimpleNamespace(id=7, is_admin=False), ports=ports
        )
    assert exc.value.status_code == 400


def test_knowledge_upload_limit_allows_100mb():
    from modstore_server import knowledge_ingest

    assert knowledge_ingest.MAX_UPLOAD_BYTES >= 100 * 1024 * 1024


def test_wechat_notify_skips_without_trigger_keyword():
    from modstore_server import employee_executor_merged_mod1 as exec_mod

    actions = {
        "wechat_notify": {
            "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x",
            "trigger_keyword": "【转人工】",
        }
    }
    out = exec_mod._action_wechat_notify(actions, {"reasoning": "这是普通回答"}, "退款怎么处理")
    assert out["status"] == "skipped"
    assert "【转人工】" in out["reason"]


def test_new_draft_employee_stays_unlisted_and_labeled_draft(isolated_db):
    from modstore_server.market_shared import market_item_public
    from modstore_server.models import CatalogItem, User
    from modstore_server.workbench.catalog import store_catalog_row

    with isolated_db.get_session_factory()() as db:
        db.add(User(id=7, username="draft_author_test", password_hash="x"))
        db.flush()
        store_catalog_row(
            db,
            pack_id="draft-cs-bot",
            author_id=7,
            saved={
                "version": "1.0.0",
                "name": "草稿客服",
                "description": "尚未上架",
                "industry": "通用",
                "stored_filename": "draft-cs-bot-1.0.0.xcemp",
                "sha256": "abc123",
            },
            metadata={},
            price=0.0,
            artifact="employee_pack",
            submit=False,
        )
        db.commit()
        row = db.query(CatalogItem).filter_by(pkg_id="draft-cs-bot").one()
        assert row.is_public is False
        assert row.compliance_status == "draft"
        assert market_item_public(row) is False


@pytest.mark.asyncio
async def test_employee_push_host_saves_draft_and_pushes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pytest as _pytest
    from fastapi import HTTPException

    from modstore_server.workbench.schemas import EmployeeSyncTestRequest

    lib = tmp_path / "library"
    pack = lib / "emp-push"
    pack.mkdir(parents=True)
    (pack / "manifest.json").write_text('{"id":"emp-push","version":"1.2.3"}', encoding="utf-8")
    ports = ec.EmployeeCommandPorts(
        database=lambda: None, library=lambda: lib, materialize=lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        ec,
        "_load_registry_aligned_employee_manifest",
        lambda *_a: {"id": "emp-push", "version": "1.2.3"},
    )
    monkeypatch.setattr(
        ec,
        "_publish_pack",
        lambda *_a: {"pkg_id": "emp-push", "version": "1.2.3", "stored_filename": "p.xcemp"},
    )

    async def fake_install(base, pkg_id, version):
        return {"ok": True, "base": base, "pkg_id": pkg_id, "version": version}

    monkeypatch.setattr(ec, "_install_pack_to_host", fake_install)
    res = await ec.employee_push_host(
        EmployeeSyncTestRequest(employee_id="emp-push", fhd_base_url="http://host.local:1234"),
        SimpleNamespace(id=7),
        ports=ports,
    )
    assert res["ok"] is True and res["listed"] is False
    assert res["host_install"]["ok"] is True and res["version"] == "1.2.3"

    monkeypatch.delenv("FHD_BASE_URL", raising=False)
    with _pytest.raises(HTTPException) as exc:
        await ec.employee_push_host(
            EmployeeSyncTestRequest(employee_id="emp-push"),
            SimpleNamespace(id=7),
            ports=ports,
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_bench_auto_fix_changes_config_without_touching_scores(tmp_path, monkeypatch):
    lib = tmp_path / "library"
    pack = lib / "emp-autofix"
    pack.mkdir(parents=True)
    manifest = {
        "id": "emp-autofix",
        "version": "1.0.9",
        "name": "顾问",
        "employee_config_v2": {
            "cognition": {"agent": {"system_prompt": "旧工作说明"}},
            "actions": {"agent": {"workspace": {"requires_project_root": True}}},
        },
    }
    mf_file = pack / "manifest.json"
    mf_file.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    ports = ec.EmployeeCommandPorts(
        database=lambda: None, library=lambda: lib, materialize=lambda *_a, **_k: True
    )
    ec._save_bench_record(
        ports,
        "emp-autofix",
        {
            "six_dimension": {
                "dimensions": {
                    "executability": {"score": 35, "label": "可执行性", "reasons": ["任务失败"]}
                }
            },
            "tasks_result": [
                {"level": 1, "ok": False, "task_desc": "q", "output_preview": "需要项目根目录"}
            ],
        },
    )
    bench_bytes_before = (pack / "bench_report.json").read_bytes()

    from modstore_server.services import llm as llm_services
    from modstore_server.workbench.schemas import EmployeeBenchAutoFixBody

    monkeypatch.setattr(llm_services, "resolve_platform_bench_llm", lambda: ("litellm", "m"))

    async def fake_dispatch(*_a, **_k):
        return {
            "ok": True,
            "content": json.dumps(
                {
                    "system_prompt": "新通用工作说明：先澄清诉求，再分步处理并给出依据",
                    "disable_project_root_requirement": True,
                    "change_summary": "补充执行步骤并解除项目根限制",
                },
                ensure_ascii=False,
            ),
        }

    monkeypatch.setattr(llm_services, "chat_dispatch_via_platform_only", fake_dispatch)
    res = await ec.employee_bench_auto_fix(
        EmployeeBenchAutoFixBody(employee_id="emp-autofix"),
        SimpleNamespace(id=7),
        ports=ports,
    )
    assert res["ok"] is True and res["version"] == "1.1.0"
    saved = json.loads(mf_file.read_text(encoding="utf-8"))
    v2 = saved["employee_config_v2"]
    assert v2["cognition"]["agent"]["system_prompt"].startswith("新通用工作说明")
    assert v2["actions"]["agent"]["workspace"]["requires_project_root"] is False
    assert (pack / "bench_report.json").read_bytes() == bench_bytes_before


def test_normalize_fixed_tasks_keeps_valid_levels():
    raw = [{"level": "2", "tasks": [{"id": "a", "task_desc": "题2"}]}, {"level": 9, "tasks": []}]
    out = ec._normalize_fixed_tasks(raw)
    assert out == [{"level": 2, "tasks": [{"id": "a", "task_desc": "题2"}]}]


@pytest.mark.asyncio
async def test_sync_test_publishes_draft_before_running_bench(tmp_path, monkeypatch):
    from modstore_server.workbench.schemas import EmployeeSyncTestRequest

    lib = tmp_path / "library"
    (lib / "emp-order").mkdir(parents=True)
    (lib / "emp-order" / "manifest.json").write_text('{"id":"emp-order"}', encoding="utf-8")
    order = []

    class _CM:
        def __enter__(self):
            return object()

        def __exit__(self, *a):
            return False

    ports = ec.EmployeeCommandPorts(
        database=lambda: (lambda: _CM()),
        library=lambda: lib,
        materialize=lambda *_a, **_k: True,
    )
    monkeypatch.setattr(
        ec,
        "_load_registry_aligned_employee_manifest",
        lambda *_a: {"id": "emp-order", "name": "测试", "description": "描述"},
    )
    monkeypatch.setattr(
        ec,
        "_publish_pack",
        lambda *_a: order.append("publish")
        or {"pkg_id": "emp-order", "version": "1.0.1", "stored_filename": "a.xcemp"},
    )

    from modstore_server import employee_bench as eb
    from modstore_server.services import llm as llm_services

    monkeypatch.setattr(llm_services, "resolve_platform_bench_llm", lambda: ("litellm", "m"))

    async def fake_gen(*_a, **_k):
        return [{"level": 1, "tasks": [{"id": "1-1", "task_desc": "t"}]}]

    async def fake_bench(*_a, **_k):
        order.append("bench")
        return {"passed": True, "overall_score": 80, "tasks_result": []}

    monkeypatch.setattr(eb, "generate_bench_tasks", fake_gen)
    monkeypatch.setattr(eb, "run_and_score_bench", fake_bench)
    res = await ec.employee_sync_test(
        EmployeeSyncTestRequest(employee_id="emp-order"),
        SimpleNamespace(id=7, is_admin=False),
        ports=ports,
    )
    assert res["ok"] is True and order == ["publish", "bench"]
