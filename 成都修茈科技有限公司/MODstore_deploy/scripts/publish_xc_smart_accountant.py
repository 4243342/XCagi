"""将 XC智能会计（xc-smart-accountant）打包并上架到公网 AI 员工市场目录。"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PKG_ID = "xc-smart-accountant"
META = {
    "name": "XC智能会计",
    "description": (
        "面向中小企业与代理记账团队的 AI 会计员工：识别票据与银行流水、草拟记账凭证、"
        "完成银企与往来对账、月末结账、报表编制与税务申报准备，内置企业会计准则、"
        "财务管理公式与经济法知识库及只读知识检索/表格分析工具，所有付款与申报均由人工复核确认。"
    ),
    "industry": "通用",
}


def _pack_dir() -> Path:
    override = os.environ.get("XC_SMART_ACCOUNTANT_PACK_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    from modstore_server.mod_scaffold_runner import modstore_library_path

    return modstore_library_path() / PKG_ID


def _load_host_signing():
    """加载宿主发布签名/验签实现（复用内置受信公钥，不引入新的信任根）。"""
    xc_override = os.environ.get("XCMAX_XC_DIR", "").strip()
    xc_dir = Path(xc_override).expanduser().resolve() if xc_override else ROOT.parents[1] / "xc"
    signing_module = xc_dir / "app" / "infrastructure" / "mods" / "package_signing.py"
    if not signing_module.is_file():
        raise RuntimeError(f"找不到宿主签名模块：{signing_module}")
    if str(xc_dir) not in sys.path:
        sys.path.insert(0, str(xc_dir))
    from app.infrastructure.mods.package_signing import (
        sign_members,
        verify_signed_package_bytes,
    )

    return sign_members, verify_signed_package_bytes


def _signing_key_path() -> tuple[Path, Path | None]:
    """获取生产 Ed25519 签名私钥；未配置密钥时 fail-closed 拒绝发布未签名包。"""
    path = os.environ.get("MODSTORE_SIGNING_PRIVATE_KEY_PATH", "").strip()
    if path:
        key_path = Path(path).expanduser()
        if not key_path.is_file():
            raise RuntimeError(f"签名私钥文件不存在：{key_path}")
        return key_path, None
    pem = os.environ.get("MODSTORE_SIGNING_PRIVATE_KEY_PEM", "").strip()
    if pem:
        fd, tmp_name = tempfile.mkstemp(prefix="xc-mod-sign-", suffix=".pem")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(pem)
        os.chmod(tmp_name, 0o600)
        return Path(tmp_name), Path(tmp_name)
    raise RuntimeError(
        "缺少 MODSTORE_SIGNING_PRIVATE_KEY_PATH / MODSTORE_SIGNING_PRIVATE_KEY_PEM，拒绝发布未签名员工包"
    )


def _sign_zip_bytes(zip_bytes: bytes, manifest: dict, private_key: Path) -> bytes:
    sign_members, verify_signed_package_bytes = _load_host_signing()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as src:
        members = [
            (info.filename, src.read(info.filename))
            for info in src.infolist()
            if not info.is_dir()
        ]
    signature_bytes = sign_members(members, manifest, private_key)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for name, content in members:
            dst.writestr(name, content)
        dst.writestr("META-INF/signature.json", signature_bytes)
    signed = out.getvalue()
    verify_signed_package_bytes(signed)
    return signed


def main() -> int:
    from modstore_server.catalog_store import (
        append_package,
        package_manifest_alignment_errors,
    )
    from modstore_server.catalog_sync import upsert_catalog_item_from_xc_package_dict
    from modstore_server.employee_asset_pipeline import build_employee_pack_zip_for_library
    from modstore_server.models import CatalogItem, User, get_session_factory, init_db

    init_db()
    sf = get_session_factory()
    pack_dir = _pack_dir()
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        print(json.dumps({"ok": False, "error": f"missing {mf_path}"}, ensure_ascii=False))
        return 1

    raw_mf = json.loads(mf_path.read_text(encoding="utf-8"))
    zip_bytes = build_employee_pack_zip_for_library(PKG_ID, raw_mf, pack_dir=pack_dir)
    key_path, key_cleanup = _signing_key_path()
    try:
        zip_bytes = _sign_zip_bytes(zip_bytes, raw_mf, key_path)
    finally:
        if key_cleanup is not None:
            key_cleanup.unlink(missing_ok=True)
    rec = {
        "id": PKG_ID,
        "name": META["name"],
        "version": str(raw_mf.get("version") or "1.0.0"),
        "description": META["description"],
        "artifact": "employee_pack",
        "industry": META["industry"],
        "release_channel": "stable",
        "commerce": {"mode": "free", "price": 0},
        "license": {"type": "personal", "verify_url": None},
    }

    with sf() as db:
        admin = db.query(User).filter(User.username == "admin").first()
        if not admin:
            admin = db.query(User).order_by(User.id.asc()).first()
        if not admin:
            print(json.dumps({"ok": False, "error": "no user in db"}, ensure_ascii=False))
            return 2
        author_id = int(admin.id)

        with tempfile.NamedTemporaryFile(suffix=".xcemp", delete=False) as tmp:
            tmp.write(zip_bytes)
            tmp_path = Path(tmp.name)
        try:
            align_errs = package_manifest_alignment_errors(rec, tmp_path)
            if align_errs:
                print(json.dumps({"ok": False, "errors": align_errs}, ensure_ascii=False))
                return 1
            saved = append_package(rec, tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        upsert_catalog_item_from_xc_package_dict(db, saved, author_id=author_id)
        row = db.query(CatalogItem).filter(CatalogItem.pkg_id == PKG_ID).first()
        if not row:
            row = CatalogItem(pkg_id=PKG_ID, author_id=author_id)
            db.add(row)
        row.version = saved.get("version") or rec["version"]
        row.name = saved.get("name") or rec["name"]
        row.description = saved.get("description") or rec["description"]
        row.price = 0.0
        row.artifact = "employee_pack"
        row.industry = saved.get("industry") or rec["industry"]
        row.stored_filename = saved.get("stored_filename") or ""
        row.sha256 = saved.get("sha256") or ""
        row.is_public = True
        row.compliance_status = "approved"
        row.material_category = "ai_employee"
        row.license_scope = "personal"
        row.security_level = "personal"
        row.origin_type = "original"
        row.ip_risk_level = "low"
        row.rank_score = 100.0
        row.delist_reason = ""
        db.commit()
        from modstore_server.market_catalog_api import _invalidate_market_catalog_caches

        _invalidate_market_catalog_caches()
        print(
            json.dumps(
                {
                    "ok": True,
                    "pkg_id": PKG_ID,
                    "catalog_item_id": row.id,
                    "stored_filename": saved.get("stored_filename"),
                    "sha256": saved.get("sha256"),
                    "version": saved.get("version"),
                },
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
