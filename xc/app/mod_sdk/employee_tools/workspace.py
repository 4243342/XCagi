"""Project reads and target-scoped writes; each patch owns its temporary artifact."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from filelock import Timeout

from .employee_tool_ports import Payload, WorkspacePorts
from .results import _err, _ok
from .write_preview import (
    SnapshotBudgetBlocked,
    SnapshotPublicationUnknown,
    SnapshotTargetBlocked,
    prepare_snapshot,
    require_same_target,
    restore_snapshot,
    single_link_stat,
    snapshot_payload,
    snapshot_write_lock,
    write_snapshot_bytes,
)


async def tail_logs(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """读取最近 N 行日志。"""
    log_dir = ports.root / "logs"
    if not log_dir.is_dir():
        return _ok("logs 目录不存在", lines=[])
    n = int(params.get("lines", 100))
    log_file = params.get("file") or "app.log"
    target = _within(log_dir, str(log_file))
    if target is None:
        return _err("路径越界（仅限日志目录）")
    if not target.is_file():
        files = sorted(p.name for p in log_dir.glob("*.log"))
        return _ok(f"{log_file} 不存在", available_files=files)
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError as exc:
        return _err(f"读取日志失败: {exc}")
    return _ok(f"{len(lines)} 行", lines=lines)


async def list_docs(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """列出项目文档。"""
    doc_dirs = [ports.root / "docs", ports.root.parent / "docs"]
    docs: list[str] = []
    for d in doc_dirs:
        if d.is_dir():
            docs.extend(str(p.relative_to(ports.root.parent)) for p in d.rglob("*.md"))
    docs = sorted(set(docs))
    return _ok(f"{len(docs)} 个文档", docs=docs)


async def read_file(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """读取文件内容（限项目内、限 50KB）。"""
    if "_development_contract" in ctx:
        return await _development_file(ports, params, ctx, writing=False)
    rel = str(params.get("path") or "").strip()
    if not rel:
        return _err("缺少 path 参数")
    target = (ports.root / rel).resolve()
    try:
        target.relative_to(ports.root)
    except ValueError:
        return _err("路径越界（仅限项目内）")
    if not target.is_file():
        return _err(f"文件不存在: {rel}")
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return _err(f"读取失败: {exc}")
    return _ok(
        f"{len(content)} 字符", content=content[:50000], path=rel, truncated=len(content) > 50000
    )


async def list_scripts(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """列出项目脚本。"""
    scripts_dir = ports.root / "scripts"
    if not scripts_dir.is_dir():
        return _ok("scripts 目录不存在", scripts=[])
    category = str(params.get("category") or "").strip()
    search_dir = _within(scripts_dir, category)
    if search_dir is None:
        return _err("路径越界（仅限 scripts 目录）")
    if not search_dir.is_dir():
        return _err(f"目录不存在: scripts/{category}")
    pys = sorted(str(p.relative_to(ports.root.resolve())) for p in search_dir.rglob("*.py"))
    shs = sorted(str(p.relative_to(ports.root.resolve())) for p in search_dir.rglob("*.sh"))
    return _ok(f"{len(pys)} py + {len(shs)} sh", python=pys, shell=shs)


async def list_workbench_sessions(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """列出 workbench 会话。"""
    ws_root = Path(ctx.get("workspace_root") or ports.root)
    sessions_dir = ws_root / "workbench" / "sessions"
    if not sessions_dir.is_dir():
        return _ok("workbench/sessions 不存在", sessions=[])
    sessions = sorted(p.name for p in sessions_dir.iterdir() if p.is_dir())
    return _ok(f"{len(sessions)} 个会话", sessions=sessions)


async def write_file(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """写入文件内容（受 scope_globs 约束，需 confirm=True 二次确认）。

    传入 ``undo_snapshot_id`` 时撤销该次写入；否则返回 diff 与快照编号。
    """
    if "_development_contract" in ctx:
        return await _development_file(ports, params, ctx, writing=True)
    if not params.get("confirm"):
        return _err("write_file 需 params.confirm=True 二次确认")
    rel_path = str(params.get("path") or "").strip()
    content = str(params.get("content") or "")
    if not rel_path:
        return _err("缺少 params.path")
    workspace_root = str(ctx.get("workspace_root") or os.getcwd())
    root = Path(workspace_root).resolve()
    target = root / rel_path
    try:
        target.resolve().relative_to(root)
    except (OSError, RuntimeError):
        return _err(
            "文件身份无法核验", snapshot_status="blocked", snapshot_reason="unsupported_link_target"
        )
    except ValueError:
        return _err(f"路径 {rel_path} 越出 workspace_root")
    try:
        single_link_stat(target)
        with snapshot_write_lock(target, ctx):
            return _write_locked(
                rel_path, content, target, ctx, str(params.get("undo_snapshot_id") or "").strip()
            )
    except SnapshotPublicationUnknown as exc:
        return _err(str(exc), **exc.receipt)
    except (SnapshotBudgetBlocked, SnapshotTargetBlocked) as exc:
        return _err(str(exc), **exc.receipt)
    except Timeout:
        return _err(
            "文件正在写入或撤销", snapshot_status="blocked", snapshot_reason="snapshot_busy"
        )
    except OSError as exc:
        return _err(f"写入失败: {exc!r}")


def _write_locked(rel_path: str, content: str, target: Path, ctx: Payload, undo_id: str) -> Payload:
    if undo_id:
        restored = restore_snapshot(undo_id, target, context=ctx)
        if not restored.get("ok"):
            details = {
                key: restored[key]
                for key in (
                    "snapshot_id",
                    "snapshot_status",
                    "snapshot_reason",
                    "retryable",
                    "outcome_unknown",
                    "reconciliation_required",
                    "execution",
                )
                if key in restored
            }
            return _err(str(restored.get("error") or "撤销失败"), **details)
        scope = restored["restored_scope"]
        message = (
            f"已撤销 {rel_path} 的本次写入"
            if scope != "content_only"
            else f"已恢复 {rel_path} 的内容，未核验原权限"
        )
        return _ok(message, path=rel_path, undo_snapshot_id=undo_id, restored_scope=scope)
    expected = single_link_stat(target)
    before = target.read_bytes() if expected is not None else None
    prepared = prepare_snapshot(rel_path, before, target=target, context=ctx)
    target.parent.mkdir(parents=True, exist_ok=True)
    after = content.encode("utf-8")
    try:
        write_snapshot_bytes(target, after, before=before, expected=expected)
    except SnapshotTargetBlocked:
        # O_CREAT can publish an empty file before later identity checks fail.
        if expected is None:
            return _target_write_io_unknown(prepared)
        raise
    except OSError:
        return _target_write_io_unknown(prepared)
    try:
        preview = snapshot_payload(
            rel_path, before, after, target=target, context=ctx, prepared=prepared
        )
    except SnapshotPublicationUnknown:
        raise
    except OSError:
        return _target_write_io_unknown(prepared, reason="write_post_write_io_failed")
    return _ok(
        f"已写入 {rel_path}（{len(content)} 字符）",
        path=rel_path,
        bytes_written=len(content.encode()),
        **preview,
    )


def _target_write_io_unknown(
    prepared: dict | None, *, reason: str = "target_write_io_failed"
) -> Payload:
    return _err(
        "文件写入发生 I/O 异常，目标状态待核对，禁止盲目重试",
        snapshot_status="blocked",
        snapshot_reason=reason,
        retryable=False,
        outcome_unknown=True,
        reconciliation_required=True,
        execution={"outcome": "unknown", "committed": None},
        **(
            {"snapshot_id": prepared["snapshot_id"]}
            if prepared is not None
            else {"snapshot_skipped": "文件过大"}
        ),
    )


async def _development_file(
    ports: WorkspacePorts, params: Payload, ctx: Payload, *, writing: bool
) -> Payload:
    from filelock import FileLock

    from app.application.agent_orchestrator.business_write_guard import recheck_worker_claim
    from app.application.agent_orchestrator.verification_development import (
        development_observation,
        read_development_file,
        specialized_development_context,
    )
    from app.application.employee_runtime.loader import load_employee_pack_from_disk
    from app.application.employee_runtime.workspace_guard import build_employee_gate
    from app.application.shipment_excel_elt_security import _open_elt_output_under_root
    from app.application.tool_execution_deadline import check_invocation_deadline
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
    from app.utils.path_io.path_utils import get_app_data_dir

    attempted = False
    try:
        employee = str(ctx.get("employee_id") or "")
        action = "write_file" if writing else "read_file"
        payload = {"handler": "specialized", "tool": action, "params": params}
        bound = specialized_development_context(employee, payload, ctx)
        contract = bound["_development_contract"]
        root = Path(contract["workspace_root"])
        [original] = contract["files"]
        rel = original["path"]
        target = root / rel
        pack = load_employee_pack_from_disk(employee)
        manifest = pack["manifest"]
        if skill := ctx.get("_management_skill_id"):
            from app.application.employee_runtime.management_skills import load_management_skill

            manifest, _ = load_management_skill(employee, pack, skill, bound)
        gate = build_employee_gate(employee, manifest, {}, str(root))
        if gate is not None and gate(action, params).get("ok") is not True:
            raise PermissionError(
                "development path is outside the original employee workspace scope"
            )
        if not writing:
            content = read_development_file(root, rel).decode("utf-8")
            return _ok(
                f"{len(content)} 字符",
                content=content,
                path=rel,
                truncated=False,
                development_evidence=development_observation(bound),
            )
        lock_root = Path(get_app_data_dir()) / "development-file-locks"
        lock_root.mkdir(parents=True, exist_ok=True)
        with (
            FileLock(str(lock_root / (canonical_hash([str(root), rel]) + ".lock")), timeout=5),
            snapshot_write_lock(target, bound),
        ):
            bound = specialized_development_context(employee, payload, ctx)
            content = params["content"].encode()
            before = read_development_file(root, rel) if original["exists"] else None
            prepared = prepare_snapshot(rel, before, target=target, context=bound)
            recheck_worker_claim()
            check_invocation_deadline()
            attempted = True
            with _open_elt_output_under_root(target, root) as stream:
                stream.write(content)
            preview = snapshot_payload(
                rel, before, content, target=target, context=bound, prepared=prepared
            )
            return _ok(
                f"已写入 {rel}",
                path=rel,
                bytes_written=len(content),
                **preview,
                development_evidence=development_observation(bound),
            )
    except SnapshotPublicationUnknown as exc:
        return _err(str(exc), **exc.receipt)
    except (SnapshotBudgetBlocked, SnapshotTargetBlocked) as exc:
        return _err(str(exc), **exc.receipt, retryable=False, outcome_unknown=False)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return _err(
            str(exc),
            retryable=False,
            outcome_unknown=attempted,
            reconciliation_required=attempted,
            execution={
                "outcome": "unknown" if attempted else "not_executed",
                "committed": False if not attempted else None,
            },
        )


async def patch_file(ports: WorkspacePorts, params: Payload, ctx: Payload) -> Payload:
    """应用 unified diff patch 到文件（受 scope_globs 约束，需 confirm=True）。"""
    if params.get("undo_snapshot_id"):
        return await write_file(ports, params, ctx)
    if not params.get("confirm"):
        return _err("patch_file 需 params.confirm=True 二次确认")
    rel_path = str(params.get("path") or "").strip()
    patch = str(params.get("patch") or "")
    if not rel_path or not patch:
        return _err("缺少 params.path 或 params.patch")
    workspace_root = str(ctx.get("workspace_root") or os.getcwd())
    root = Path(workspace_root).resolve()
    target = root / rel_path
    try:
        target.resolve().relative_to(root)
    except (OSError, RuntimeError):
        return _err(
            "文件身份无法核验", snapshot_status="blocked", snapshot_reason="unsupported_link_target"
        )
    except ValueError:
        return _err(f"路径 {rel_path} 越出 workspace_root")
    try:
        single_link_stat(target)
        with snapshot_write_lock(target, ctx):
            return await _patch_locked(ports, ctx, root, target, rel_path, patch)
    except SnapshotPublicationUnknown as exc:
        return _err(str(exc), **exc.receipt)
    except (SnapshotBudgetBlocked, SnapshotTargetBlocked) as exc:
        return _err(str(exc), **exc.receipt)
    except Timeout:
        return _err(
            "文件正在写入或撤销", snapshot_status="blocked", snapshot_reason="snapshot_busy"
        )
    except OSError as exc:
        return _err(f"patch 快照或文件操作失败: {exc}")


async def _patch_locked(
    ports: WorkspacePorts, ctx: Payload, root: Path, target: Path, rel_path: str, patch: str
) -> Payload:
    if re.search(r"^(?:old|new) mode[ \t]+[0-7]+[ \t]*\r?$", patch, re.MULTILINE):
        return _err("可撤销补丁不支持修改文件权限")
    expected = single_link_stat(target)
    if expected is None:
        return _err(f"目标文件不存在: {rel_path}")
    try:
        before = target.read_bytes()
    except OSError as exc:
        return _err(f"读取原文件失败: {exc}")
    if target.resolve() != target:
        return _err("patch 只能修改 params.path 指定的单个文件")
    if not stat.S_ISREG(expected.st_mode) or stat.S_IMODE(expected.st_mode) > 0o777:
        return _err("patch 应用失败: 不支持此类文件或特殊权限")
    patch_tmp: Path | None = None
    after = None
    prepared = None
    published = False
    publication_error = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=".tmp-patch-",
            suffix=".diff",
            dir=root,
            delete=False,
        ) as stream:
            patch_tmp = Path(stream.name)
            stream.write(patch)
        # Preflight must see exactly the same isolated file and Git config as apply.
        with tempfile.TemporaryDirectory(prefix=".xc-patch-", dir=target.parent) as name:
            directory = Path(name)
            staged = directory / target.relative_to(root)
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(before)
            if os.name == "posix":
                staged.chmod(stat.S_IMODE(expected.st_mode))
            check = await ports.run(
                [*_patch_git_args(before), "apply", "--check", "--numstat", "-z", str(patch_tmp)],
                cwd=directory,
                timeout=15,
                env={"GIT_CEILING_DIRECTORIES": str(directory.parent)},
            )
            if not check.get("ok"):
                return _err(f"patch 校验失败: {check.get('stderr', '')[:500]}")
            if not _patch_targets_requested_file(str(check.get("stdout") or ""), root, target):
                return _err("patch 只能修改 params.path 指定的单个文件")
            require_same_target(expected, single_link_stat(target))
            prepared = prepare_snapshot(rel_path, before, target=target, context=ctx)
            apply = await _apply_private_patch(
                ports, directory, staged, target, before, patch_tmp, expected
            )
            if not apply.get("ok"):
                return _err(f"patch 应用失败: {apply.get('stderr', '')[:500]}")
            published = True
            try:
                after = target.read_bytes() if target.is_file() else None
                preview = snapshot_payload(
                    rel_path, before, after, target=target, context=ctx, prepared=prepared
                )
            except SnapshotPublicationUnknown as exc:
                publication_error = exc
                raise
            except OSError:
                return _target_write_io_unknown(prepared, reason="patch_post_write_io_failed")
    except (SnapshotPublicationUnknown, SnapshotBudgetBlocked, SnapshotTargetBlocked):
        raise
    except OSError:
        if publication_error is not None:
            raise publication_error
        if published:
            return _target_write_io_unknown(prepared, reason="patch_post_write_io_failed")
        raise
    finally:
        if patch_tmp is not None:
            try:
                patch_tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return _ok(f"已应用 patch 到 {rel_path}", path=rel_path, **preview)


def _patch_git_args(before: bytes) -> list[str]:
    # Preserve the original newline policy in both preflight and private apply.
    crlf = before.count(b"\r\n")
    only_crlf = crlf > 0 and crlf == before.count(b"\n")
    return ["git"] if only_crlf else ["git", "-c", "core.autocrlf=false"]


async def _apply_private_patch(
    ports: WorkspacePorts,
    directory: Path,
    staged: Path,
    target: Path,
    before: bytes,
    patch_file: Path,
    original: os.stat_result,
) -> Payload:
    """Apply the preflighted private copy and publish only the approved file mode."""
    require_same_target(original, single_link_stat(target))
    # A global autocrlf=true must not change an LF source into CRLF on checkout.
    git = _patch_git_args(before)
    result = await ports.run(
        [*git, "apply", str(patch_file)],
        cwd=directory,
        timeout=15,
        env={"GIT_CEILING_DIRECTORIES": str(directory.parent)},
    )
    if not result.get("ok"):
        return result
    require_same_target(original, single_link_stat(target))
    if target.read_bytes() != before:
        return {"ok": False, "stderr": "补丁准备期间原文件已更改"}
    try:
        replacement = staged.lstat()
    except FileNotFoundError:
        if os.name == "posix":
            creator = directory.stat()
            if (creator.st_uid, creator.st_gid) != (original.st_uid, original.st_gid):
                return {"ok": False, "stderr": "无法保证还原原文件的所属用户和组"}
        require_same_target(original, single_link_stat(target))
        target.unlink()
        return result
    if not stat.S_ISREG(replacement.st_mode):
        return {"ok": False, "stderr": "补丁产物必须是普通文件"}
    if os.name != "posix":
        # Keep the original Windows file and its ACL. Git only sees the private copy.
        write_snapshot_bytes(target, staged.read_bytes(), before=before, expected=original)
        return result
    if (replacement.st_uid, replacement.st_gid) != (original.st_uid, original.st_gid):
        os.chown(staged, original.st_uid, original.st_gid)
    # A directory default ACL can give a new file named entries absent from the original.
    if hasattr(os, "listxattr") and "system.posix_acl_access" in os.listxattr(staged):
        if "system.posix_acl_access" not in os.listxattr(target):
            os.removexattr(staged, "system.posix_acl_access")
    shutil.copystat(target, staged, follow_symlinks=False)
    os.utime(staged, ns=(original.st_atime_ns, replacement.st_mtime_ns))
    if stat.S_IMODE(staged.stat().st_mode) != stat.S_IMODE(original.st_mode):
        return {"ok": False, "stderr": "补丁产物权限不匹配"}
    require_same_target(original, single_link_stat(target))
    os.replace(staged, target)
    return result


def _within(root: Path, name: str) -> Path | None:
    try:
        base = root.resolve()
        target = (base / name).resolve()
        target.relative_to(base)
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def _patch_targets_requested_file(stat: str, root: Path, target: Path) -> bool:
    """Git's NUL-delimited dry-run names, including quoted/unicode paths, are authoritative."""
    records = [record for record in stat.split("\0") if record]
    if len(records) != 1:
        return False
    fields = records[0].split("\t", 2)
    if len(fields) != 3 or any(value != "-" and not value.isdigit() for value in fields[:2]):
        return False
    return _within(root, fields[2]) == target
