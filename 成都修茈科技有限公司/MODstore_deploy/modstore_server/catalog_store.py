"""公网 Catalog 本地 JSON 存储（首期无数据库）。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Tuple

from modstore_server.catalog_archive_integrity import archive_path as _archive_path
from modstore_server.catalog_archive_integrity import sha256_file
from modstore_server.catalog_publication_policy import stable_version
from modstore_server.duty_roster import is_retired_duty_employee_id
from modstore_server.host_foundation_pack import HOST_FOUNDATION_EMPLOYEE_PACK_ID
from modstore_server.operational_errors import RECOVERABLE_ERRORS

_lock = threading.Lock()


class PackageConflictError(ValueError):
    """A published version cannot be replaced or moved backwards."""


@contextmanager
def catalog_write_lock(directory: Path | None = None):
    """Serialize catalog mutations across workers, not only one Python process."""
    import fcntl

    with _lock:
        root = default_catalog_dir() if directory is None else directory
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".catalog-write.lock").open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def norm_pkg_id(v: Any) -> str:
    """与列表/登记接口对齐的包 id 规范化（去空白、int/float 与字符串统一）。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v).strip()
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        try:
            if v.is_integer():
                return str(int(v))
        except (ValueError, OverflowError):
            pass
        return str(v).strip()
    return str(v).strip()


def norm_version(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def default_catalog_dir() -> Path:
    raw = (os.environ.get("MODSTORE_CATALOG_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parent / "catalog_data"


def packages_path() -> Path:
    d = default_catalog_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / "packages.json"


def files_dir() -> Path:
    d = default_catalog_dir() / "files"
    d.mkdir(parents=True, exist_ok=True)
    return d


def employee_pack_records_from_store() -> Dict[str, Dict[str, Any]]:
    """``pkg_id ->`` package dict：供编制内员工加载，**不经过 AI 市场上架**。

    包含：
    - ``artifact == employee_pack`` 的登记行；或
    - ``pkg_id`` 在 ``duty_roster.all_planned_employee_ids`` 内，且 ``stored_filename`` 指向
      ``.xcemp`` / ``.zip`` / ``.xcmod``（内部登记有时未写 artifact）。

    数据来自 ``MODSTORE_CATALOG_DIR``（或默认 ``modstore_server/catalog_data``）下的
    ``packages.json`` + ``files/``。
    """
    from modstore_server.duty_roster import all_planned_employee_ids

    roster = all_planned_employee_ids()
    out: Dict[str, Dict[str, Any]] = {}
    for r in load_store().get("packages") or []:
        if not isinstance(r, dict):
            continue
        pid = norm_pkg_id(r.get("id"))
        if not pid or is_retired_duty_employee_id(pid):
            continue
        art = str(r.get("artifact") or "").strip().lower()
        fn = str(r.get("stored_filename") or "").strip()
        fn_low = fn.lower()
        ziptail = fn_low.endswith((".xcemp", ".zip", ".xcmod"))
        if art == "employee_pack":
            out[pid] = r
            continue
        if pid in roster and ziptail:
            out[pid] = r
    return out


def load_store(*, strict: bool = False) -> Dict[str, Any]:
    """Quote callers need to distinguish an unreadable index from an empty market."""
    p = packages_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("packages"), list):
            return data
        if strict:
            raise ValueError("Invalid market package index")
    except (json.JSONDecodeError, OSError):
        if strict:
            raise
    return {"packages": []}


def save_store(data: Dict[str, Any], *, path: Path | None = None) -> None:
    p = packages_path() if path is None else path
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
            tmp.replace(p)
        finally:
            tmp.unlink(missing_ok=True)


def catalog_archive_available(filename: Any, expected_sha256: Any) -> bool:
    return _archive_path(filename, expected_sha256, (files_dir(),)) is not None


def require_registered_archive(row: Dict[str, Any]) -> None:
    filename = row.get("stored_filename")
    if filename and not catalog_archive_available(filename, row.get("sha256")):
        raise PackageConflictError("原登记制品缺失或摘要不一致，请核对原版本")


def public_package_available(row: Dict[str, Any]) -> bool:
    if str(row.get("download_url") or "").strip():
        return True
    stored = str(row.get("stored_filename") or "").strip()
    return bool(stored) and catalog_archive_available(stored, row.get("sha256"))


def market_archive_path(
    filename: Any, expected_sha256: Any, *, reuse_browse_digest: bool = False
) -> Path | None:
    return _archive_path(
        filename,
        expected_sha256,
        (
            files_dir(),
            default_catalog_dir() / "market_files",
            Path(__file__).resolve().parent / "market_files",
        ),
        reuse_browse_digest=reuse_browse_digest,
    )


def market_item_available(item: Any, *, reuse_browse_digest: bool = False) -> bool:
    if str(item.artifact or "").lower() == "workflow_template" and not item.stored_filename:
        try:
            graph = json.loads(item.graph_snapshot or "{}")
            return (
                isinstance(graph, dict)
                and isinstance(graph.get("nodes"), list)
                and bool(graph["nodes"])
            )
        except (TypeError, ValueError):
            return False
    return (
        market_archive_path(
            item.stored_filename, item.sha256, reuse_browse_digest=reuse_browse_digest
        )
        is not None
    )


def read_package_manifest_from_zip(path: Path | bytes) -> Dict[str, Any] | None:
    """Return root ``manifest.json`` or the first top-level child manifest.

    ``.xcemp`` / ``.xcmod`` packages are zip files.  The catalog row metadata is
    only safe if it matches the manifest embedded in the archive; otherwise the
    UI may show one employee while the downloaded package runs another one.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(path) if isinstance(path, bytes) else path) as zf:
            manifest_names = (["manifest.json"] if "manifest.json" in zf.namelist() else []) + [
                n for n in zf.namelist() if n.count("/") == 1 and n.endswith("/manifest.json")
            ]
            if not manifest_names:
                return None
            data = json.loads(zf.read(manifest_names[0]).decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError):
        return None


def package_manifest_alignment_errors(
    record: Dict[str, Any], archive_path: Path | bytes
) -> List[str]:
    """Validate employee archive metadata without changing published bytes.

    A manifest mismatch is a rejected candidate, not an opportunity to rewrite
    a reviewed or signed artifact. The pack must be rebuilt and re-reviewed
    before its SHA256 can represent the exact code and employee identities.
    """
    if isinstance(archive_path, Path) and not archive_path.is_file():
        return ["包文件不存在，无法校验 manifest 对齐"]
    inner = read_package_manifest_from_zip(archive_path)
    if inner is None:
        return ["包内未找到顶层 manifest.json 或 manifest 无法解析"]

    errors: List[str] = []
    expected_id = norm_pkg_id(record.get("id"))
    inner_id = norm_pkg_id(inner.get("id"))
    if expected_id and inner_id and expected_id != inner_id:
        errors.append(f"metadata.id={expected_id} 与包内 manifest.id={inner_id} 不一致")

    expected_ver = norm_version(record.get("version"))
    inner_ver = norm_version(inner.get("version"))
    if expected_ver and inner_ver and expected_ver != inner_ver:
        errors.append(f"metadata.version={expected_ver} 与包内 manifest.version={inner_ver} 不一致")

    if str(record.get("artifact") or "").strip().lower() == "employee_pack":
        employee = inner.get("employee")
        if isinstance(employee, dict):
            employee_id = norm_pkg_id(employee.get("id"))
            foundation_alias = (
                expected_id == inner_id == HOST_FOUNDATION_EMPLOYEE_PACK_ID
                and employee_id == "host_foundation"
                and inner.get("artifact") == "employee_pack"
                and isinstance(inner.get("config"), dict)
                and inner["config"].get("host_foundation_pack") is True
            )
            if expected_id and employee_id and employee_id != expected_id and not foundation_alias:
                errors.append(f"metadata.id={expected_id} 与包内 employee.id={employee_id} 不一致")
        workflow_employees = inner.get("workflow_employees")
        if isinstance(workflow_employees, list):
            for index, row in enumerate(workflow_employees):
                if not isinstance(row, dict):
                    continue
                workflow_id = norm_pkg_id(row.get("id"))
                if expected_id and workflow_id and workflow_id != expected_id:
                    errors.append(
                        "metadata.id="
                        f"{expected_id} 与包内 workflow_employees[{index}].id={workflow_id} 不一致"
                    )

    return errors


def list_packages(
    *,
    artifact: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    with _lock:
        rows = list(load_store().get("packages") or [])
    total = len(rows)
    if artifact:
        rows = [r for r in rows if str(r.get("artifact") or "mod") == artifact]
    if q:
        ql = q.lower()
        rows = [
            r
            for r in rows
            if ql in str(r.get("name", "")).lower()
            or ql in str(r.get("id", "")).lower()
            or ql in str(r.get("description", "")).lower()
        ]
    rows = rows[offset : offset + max(1, min(limit, 500))]
    return rows, total


def get_package(id_: str, version: str) -> Dict[str, Any] | None:
    id_ = (id_ or "").strip()
    version = (version or "").strip()
    with _lock:
        for r in load_store().get("packages") or []:
            if str(r.get("id")) == id_ and str(r.get("version")) == version:
                return dict(r)
    return None


def list_versions(id_: str) -> List[Dict[str, Any]]:
    """返回某个包 id 下的全部版本（按 created_at / version 倒序，缺失字段时按列表顺序）。"""
    pid = (id_ or "").strip()
    if not pid:
        return []
    with _lock:
        rows = [dict(r) for r in load_store().get("packages") or [] if str(r.get("id")) == pid]
    rows.sort(
        key=lambda r: (str(r.get("created_at") or ""), str(r.get("version") or "")),
        reverse=True,
    )
    return rows


def promote_draft_to_stable(id_: str, from_version: str) -> Dict[str, Any]:
    """把 draft-* 草稿晋升为正式版本：以 from_version 为模板，生成新的稳定版记录。

    规则：
    - from_version 必须以 ``draft-`` 开头且在该 id 下存在；
    - 新版本号 = from_version 去掉 ``draft-`` 前缀后保留剩余段，若已存在则追加 ``+N``；
    - 写入新记录后保留旧 draft，便于回滚。
    """
    pid = (id_ or "").strip()
    src_ver = (from_version or "").strip()
    if not pid or not src_ver:
        raise ValueError("id 与 from_version 必填")
    if is_retired_duty_employee_id(pid):
        raise ValueError("员工岗位已退役")
    if not src_ver.startswith("draft-"):
        raise ValueError("from_version 必须以 draft- 开头")
    with catalog_write_lock():
        data = load_store()
        pkgs = list(data.get("packages") or [])
        src = next(
            (
                r
                for r in pkgs
                if norm_pkg_id(r.get("id")) == pid and norm_version(r.get("version")) == src_ver
            ),
            None,
        )
        if not src:
            raise ValueError("源版本不存在")
        base_target = src_ver[len("draft-") :].strip() or "1.0.0"
        target = base_target
        bump = 1
        existing_versions = {
            norm_version(r.get("version")) for r in pkgs if norm_pkg_id(r.get("id")) == pid
        }
        while target in existing_versions:
            bump += 1
            target = f"{base_target}+{bump}"
        rec = dict(src)
        rec["version"] = target
        rec["release_channel"] = "stable"
        rec.pop("created_at", None)
        pkgs.append(rec)
        data["packages"] = pkgs
        save_store(data)
    return rec


def append_package(record: Dict[str, Any], src_file: Path | bytes | None) -> Dict[str, Any]:
    """Commit immutable package bytes before atomically exposing their catalog row."""
    pid = norm_pkg_id(record.get("id"))
    ver = norm_version(record.get("version"))
    if not pid or not ver:
        raise ValueError("id 与 version 必填")
    if is_retired_duty_employee_id(pid):
        raise ValueError("员工岗位已退役")
    rec = dict(record, id=pid, version=ver)
    rec.setdefault("artifact", "mod")
    rec.setdefault("commerce", {"mode": "free", "product_id": None, "sku": None})
    rec.setdefault("license", {"type": "none", "verify_url": None})
    staged: Path | None = None
    dest: Path | None = None
    created = False
    try:
        if src_file is not None:
            # An isolated copy makes the digest stable even if the caller later
            # edits its upload file. No live published path is ever overwritten.
            with tempfile.NamedTemporaryFile(dir=files_dir(), delete=False) as f:
                staged = Path(f.name)
                if isinstance(src_file, bytes):
                    f.write(src_file)
                else:
                    with src_file.open("rb") as source:
                        shutil.copyfileobj(source, f)
                f.flush()
                os.fsync(f.fileno())
            rec["sha256"] = sha256_file(staged)
            rec["file_size"] = staged.stat().st_size
            ext = ".xcemp" if isinstance(src_file, bytes) else src_file.suffix.lower()
            if ext not in {".xcemp", ".xcmod", ".zip"}:
                ext = ".xcmod"
            storage_id = hashlib.sha256(f"{pid}\0{ver}\0{rec['sha256']}".encode()).hexdigest()
            dest = files_dir() / f"package_{storage_id}{ext}"
            rec["stored_filename"] = dest.name
        with catalog_write_lock():
            path = packages_path()
            data = (
                json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"packages": []}
            )
            if not isinstance(data, dict) or not isinstance(data.get("packages"), list):
                raise ValueError("Catalog 格式损坏，拒绝覆盖已有发布记录")
            packages = list(data["packages"])
            same_id = [r for r in packages if norm_pkg_id(r.get("id")) == pid]
            existing = next((r for r in same_id if norm_version(r.get("version")) == ver), None)
            if existing is not None:
                if not rec.get("sha256") or existing.get("sha256") != rec["sha256"]:
                    raise PackageConflictError(
                        "已发布 version 不可覆盖；源码变更须提升 manifest.version"
                    )
                require_registered_archive(existing)
                return dict(existing)  # Preserve the original source attestation.
            if rec.get("automation_provenance"):
                candidate = stable_version(ver)
                for row in same_id:
                    if str(row.get("version") or "").startswith("draft-"):
                        continue
                    if stable_version(row.get("version")) >= candidate:
                        raise PackageConflictError("自动发布 version 必须严格高于已有版本")
            if staged is not None and dest is not None:
                if dest.exists():
                    if sha256_file(dest) != rec["sha256"]:
                        raise PackageConflictError("制品摘要路径冲突，拒绝覆盖")
                else:
                    staged.replace(dest)
                    created = True
            packages.append(rec)
            data["packages"] = packages
            try:
                save_store(data)
            except (OSError, TypeError, ValueError):
                if created and dest is not None:
                    dest.unlink(missing_ok=True)
                raise
        return rec
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _removal_index() -> dict:
    path = packages_path()
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"packages": []}
    if not isinstance(data, dict) or not isinstance(data.get("packages"), list):
        raise ValueError("Catalog 格式损坏，拒绝覆盖已有发布记录")
    return data


def _retained_market_archives(removed: list[dict], retained: list[dict]) -> set[str]:
    """A sale identifies a catalog item, not the exact version originally delivered."""
    from sqlalchemy import func, or_

    from modstore_server.models import CatalogItem, get_session_factory

    kept = {str(row.get("stored_filename") or "").strip() for row in retained}
    filenames_by_id: dict[str, set[str]] = {}
    for row in removed:
        filename = str(row.get("stored_filename") or "").strip()
        if not filename:
            continue
        filenames_by_id.setdefault(norm_pkg_id(row.get("id") or row.get("pkg_id")), set()).add(
            filename
        )
        if row.get("public_listing") is True:
            # Published links can outlive the JSON index, including while SQL is being synchronized.
            kept.add(filename)
    references = set(filenames_by_id)
    for files in filenames_by_id.values():
        references.update(files)
    keys = sorted(references)
    if not keys:
        return kept
    with get_session_factory()() as db:
        for i in range(0, len(keys), 400):
            batch = keys[i : i + 400]
            matches = db.query(CatalogItem.pkg_id, CatalogItem.stored_filename).filter(
                or_(
                    func.trim(CatalogItem.pkg_id).in_(batch),
                    func.trim(CatalogItem.stored_filename).in_(batch),
                )
            )
            for package_id, filename in matches:
                kept.add(str(filename or "").strip())
                kept.update(filenames_by_id.get(norm_pkg_id(package_id), ()))
    return kept


def _remove_index_rows(
    data: dict, matches: Callable[[dict], bool], *, remove_files: bool
) -> tuple[int, int]:
    removed: list[dict] = []
    retained: list[dict] = []
    for row in data["packages"]:
        (removed if matches(row) else retained).append(row)
    if not removed:
        return 0, 0
    data["packages"] = retained
    # Persist the listing removal first; history lookup or cleanup failures leave bytes intact.
    save_store(data)
    removed_files = 0
    if remove_files:
        try:
            keep = _retained_market_archives(removed, retained)
            root = files_dir()
        except RECOVERABLE_ERRORS:
            return len(removed), 0
        candidates = {str(row.get("stored_filename") or "").strip() for row in removed}
        for name in candidates - keep:
            if not name or Path(name).name != name or name in {".", ".."} or "\\" in name:
                continue
            path = root / name
            try:
                if not path.is_symlink() and path.is_file():
                    path.unlink()
                    removed_files += 1
            except OSError:
                pass
    return len(removed), removed_files


def remove_package(pkg_id: str, version: str | None = None, *, remove_files: bool = True) -> int:
    """Remove catalog versions, preserving SQL, published and remaining file references."""
    pid = norm_pkg_id(pkg_id)
    if not pid:
        return 0
    ver = norm_version(version) if version is not None else None

    def matches(row):
        return norm_pkg_id(row.get("id")) == pid and (
            ver is None or norm_version(row.get("version")) == ver
        )

    with catalog_write_lock():
        removed, _ = _remove_index_rows(_removal_index(), matches, remove_files=remove_files)
    return removed


def delist_employee_packages(pkg_id: str | None = None) -> dict:
    """Delist registered products without severing existing sales, grants or installation history."""
    from sqlalchemy import func

    from modstore_server.duty_roster import is_restricted_market_package
    from modstore_server.models import CatalogItem, get_session_factory

    def employee_id(row: dict) -> str:
        if row.get("artifact") != "employee_pack":
            return ""
        pid = norm_pkg_id(row.get("id") or row.get("pkg_id"))
        return pid if pkg_id is None or pid == pkg_id else ""

    with catalog_write_lock():
        data = _removal_index()
        protected = {
            pid
            for row in data["packages"]
            if (pid := employee_id(row)) and is_restricted_market_package(pid, "employee_pack")
        }
        preserved_json = sum(employee_id(row) in protected for row in data["packages"])

        def matches(row):
            pid = employee_id(row)
            return bool(pid) and pid not in protected

        preserved_db = delisted = 0
        with get_session_factory()() as db:
            query = db.query(CatalogItem).filter(CatalogItem.artifact == "employee_pack")
            if pkg_id is not None:
                query = query.filter(func.trim(CatalogItem.pkg_id) == pkg_id)
            for item in query.with_for_update():
                if is_restricted_market_package(item.pkg_id, item.artifact):
                    preserved_db += 1
                    continue
                if item.is_public or item.compliance_status != "delisted":
                    item.is_public = False
                    item.compliance_status = "delisted"
                    item.delist_reason = "管理员下架员工包"
                    item.rank_score = 0
                    delisted += 1
            db.commit()
        removed, removed_files = _remove_index_rows(data, matches, remove_files=True)
    return {
        "removed_packages_json": removed,
        "removed_db_rows": 0,
        "delisted_db_rows": delisted,
        "removed_files": removed_files,
        "preserved_duty_packages_json": preserved_json,
        "preserved_duty_db_rows": preserved_db,
    }
