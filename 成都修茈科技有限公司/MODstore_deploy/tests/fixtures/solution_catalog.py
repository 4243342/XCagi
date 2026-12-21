"""Signed public solution catalogue and semantic response fixtures."""

import hashlib
import json
import zipfile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from modstore_server.models import CatalogItem, User
from tests.test_catalog_auto_publish import signing_key as signing_key


@pytest.fixture
def catalogue(tmp_path, monkeypatch, signing_key):
    from app.infrastructure.mods.package_signing import sign_members

    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path))
    engine = create_engine("sqlite://")
    from modstore_server.models import AiModelPrice, LlmBillingSettings

    AiModelPrice.__table__.create(engine)
    LlmBillingSettings.__table__.create(engine)
    User.__table__.create(engine)
    CatalogItem.__table__.create(engine)
    root = tmp_path / "files"
    root.mkdir()
    packages = []
    with Session(engine) as db:
        for mid, name, extra in (
            ("xcagi-wms", "WMS 仓储管理", {"scope": "global"}),
            (
                "finance-test",
                "FMS 财务管理",
                {"mod_category": "system", "tags": ["逐单核对实收差额"]},
            ),
            ("procurement-test", "采购管理", {"mod_category": "system"}),
            ("service-test", "客服专员", {"artifact": "employee_pack"}),
            ("apparel-test", "服装电商", {"industry": {"id": "服装电商"}}),
            ("parcel-industry", "快递配送行业包", {"industry": {"id": "快递配送"}}),
            ("table-summary", "表格汇总", {"mod_category": "foundation"}),
            ("reconcile-employee", "对账专员", {"artifact": "employee_pack"}),
            ("unclassified", "特殊整理", {}),
            ("private-hide", "甲公司归档", {"scope": "account"}),
            ("test-bundle", "旧组合", {"artifact": "bundle"}),
            ("broken-release", "损坏归档", {"mod_category": "foundation"}),
            ("unsigned-old", "未签名归档", {"mod_category": "foundation"}),
            ("unsafe-version", "失效版本", {"mod_category": "foundation", "version": "1/escape"}),
            ("changed-archive", "登记摘要失效", {"mod_category": "foundation"}),
            ("table-read-a", "读取表格 A", {"mod_category": "foundation", "tags": ["试验读取"]}),
            ("table-read-b", "读取表格 B", {"mod_category": "foundation", "tags": ["试验读取"]}),
        ):
            manifest = {
                "id": mid,
                "name": name,
                "version": "1.3.1",
                "artifact": "mod",
                "public_listing": True,
                **extra,
            }
            archive = root / (mid + ".zip")
            with zipfile.ZipFile(archive, "w") as file:
                data = json.dumps(manifest).encode()
                members = [("manifest.json", data)]
                file.writestr("manifest.json", data)
                if mid != "unsigned-old":
                    file.writestr(
                        "META-INF/signature.json", sign_members(members, manifest, signing_key)
                    )
                if mid == "changed-archive":
                    file.writestr("unapproved.txt", "file added after signing")
            sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            packages.append({**manifest, "stored_filename": archive.name, "sha256": sha})
            db.add(
                CatalogItem(
                    pkg_id=mid,
                    name=name,
                    version=manifest["version"],
                    artifact=manifest["artifact"],
                    description="支持试验读取" if "tags" in manifest else "",
                    is_public=True,
                    compliance_status="approved",
                    price={
                        "xcagi-wms": 1000,
                        "finance-test": 1200,
                        "procurement-test": 800,
                        "service-test": 500,
                        "apparel-test": 100,
                    }.get(mid, 0),
                    stored_filename=archive.name,
                    sha256=sha,
                )
            )
            if mid == "broken-release":
                archive.write_bytes(b"changed after listing")
        db.commit()
        (tmp_path / "packages.json").write_text(json.dumps({"packages": packages}))
        yield db
    engine.dispose()


CUSTOMER_QUESTION = (
    "我开了一家服装电商公司，有20个员工、3个网店和一个仓库。"
    "现在订单、库存、采购、财务都是分开管理的，经常出现库存对不上、发货错误、利润算不清楚的问题。"
    "客服每天也有很多重复工作。\n\n"
    "我想把这些业务统一起来，尽可能交给AI员工处理，你们能帮我设计一套方案吗？预算1万元左右。"
)


STANDARD = dict(scope="standard", days=[0, 0], input_k=[0, 0], output_k=[0, 0])


def _semantic_fixture(questions):
    from modstore_server.solution_manifest import planning_sources

    count = len(planning_sources(questions))
    steps = []
    for index, (action, terms) in enumerate(
        (
            ("复用已有ERP接收三个网店订单，核对库存和出货", ["WMS 仓储管理"]),
            ("核对采购需求和收货", ["采购管理"]),
            (
                "汇总收入、成本和利润",
                ["finance-test"],
            ),  # The source catalog also contains an FMS with this display name.
            ("将重复咨询交给对应岗位，异常转人工", ["客服专员"]),
            ("核对服装电商专属需求与已有模块的差异", ["服装电商"]),
        ),
        1,
    ):
        steps.append(
            {
                "action": action,
                "input": "脱敏业务数据",
                "output": "经核对的处理清单",
                "acceptance": "逐项核对业务结果并确认异常",
                "search_terms": terms,
                "sources": [min(index, count)],
                "requires": [index - 1] if index > 1 else [],
            }
        )
    return {"steps": steps, "context_sources": list(range(1, count + 1)), "delivery": STANDARD}
