"""Read the configured JSONL audit source without presenting gaps as empty history."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import stat
import struct
import tempfile
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from app.utils.excel.excel_utils import neutralize_spreadsheet_formula
from app.utils.logging.audit_events import audit_log_path

_INDEX_RECORD = struct.Struct("=QQ32s")
_INDEX_RECORD_SIZE = _INDEX_RECORD.size
# Limit retained raw data to 100 KiB for JSON pages, 1000 KiB for a full CSV.
_INLINE_LINE_BYTES = 512


class AuditSourceUnavailable(RuntimeError):
    """The selected audit source cannot provide a complete export."""


class _AuditSourceChanged(OSError):
    """The open source no longer contains the bytes validated by the scan."""


def _same_file(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _file_version(info: os.stat_result) -> tuple[int, int, int]:
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify_path_identity(target: Path, fh: BinaryIO) -> None:
    opened_info = os.fstat(fh.fileno())
    try:
        path_info = target.stat()
    except FileNotFoundError:
        raise _AuditSourceChanged("audit source path disappeared during readback")
    if not stat.S_ISREG(path_info.st_mode) or not _same_file(path_info, opened_info):
        raise _AuditSourceChanged("audit source path changed during readback")


def _verify_readback_snapshot(
    target: Path, fh: BinaryIO, expected_version: tuple[int, int, int]
) -> None:
    _verify_path_identity(target, fh)
    if _file_version(os.fstat(fh.fileno())) != expected_version:
        raise _AuditSourceChanged("audit source changed during readback")


def _read_indexed_page(
    fh: BinaryIO,
    index: BinaryIO,
    target: Path,
    *,
    total: int,
    offset: int,
    limit: int,
    source_version: tuple[int, int, int],
) -> list[dict[str, Any]]:
    page_end = min(offset + limit, total)
    if offset >= total or page_end <= offset:
        _verify_readback_snapshot(target, fh, source_version)
        return []

    first_record = total - page_end
    page_count = page_end - offset
    index.flush()
    index.seek(first_record * _INDEX_RECORD_SIZE)
    packed = index.read(page_count * _INDEX_RECORD_SIZE)
    if len(packed) != page_count * _INDEX_RECORD_SIZE:
        raise _AuditSourceChanged("audit offset index is incomplete")

    _verify_readback_snapshot(target, fh, source_version)

    records = []
    for start, length, digest in _INDEX_RECORD.iter_unpack(packed):
        fh.seek(start)
        line = fh.read(length)
        if len(line) != length or hashlib.sha256(line).digest() != digest:
            raise _AuditSourceChanged("audit source changed during readback")
        try:
            obj = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            raise _AuditSourceChanged("audit source changed during readback")
        if not isinstance(obj, dict):
            raise _AuditSourceChanged("audit source changed during readback")
        records.append(obj)
    records.reverse()
    _verify_readback_snapshot(target, fh, source_version)
    return records


def _unique_audit_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate member in audit receipt source")
        result[key] = value
    return result


def _reject_audit_constant(_value: str) -> Any:
    raise ValueError("non-JSON constant in audit receipt source")


def _finite_audit_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("audit number exceeds finite float range")
    return parsed


def _validate_audit_unicode(value: Any) -> None:
    """Reject strings the authoritative UTF-8 audit sink could not emit."""
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_audit_unicode(key)
            _validate_audit_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _validate_audit_unicode(item)


def _scan_source(
    visit: Callable[[dict[str, Any]], None] | None = None,
    *,
    index: BinaryIO | None = None,
    offset: int = 0,
    limit: int | None = None,
    reject_duplicate_keys: bool = False,
) -> tuple[str, list[dict[str, Any]], int]:
    path = audit_log_path()
    if not path:
        return "not_configured", [], 0
    incomplete = False
    try:
        target = Path(path)
        path_info = target.stat()
        if not stat.S_ISREG(path_info.st_mode):
            return "unavailable", [], 0
        # The path can change after stat; do not block on a substituted FIFO.
        with open(
            target,
            "rb",
            opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NONBLOCK", 0)),
        ) as fh:
            opened_info = os.fstat(fh.fileno())
            if not stat.S_ISREG(opened_info.st_mode) or not _same_file(path_info, opened_info):
                return "unavailable", [], 0
            scan_version = _file_version(opened_info)

            # For the latest page only, earlier rows cannot re-enter the result.
            # Keep large lines as fixed-size digests, never as unbounded raw bytes.
            latest: deque[tuple[int, bytes] | bytes] | None = (
                deque(maxlen=limit)
                if index is not None and limit is not None and offset == 0
                else None
            )
            total = 0
            scanned_size = 0
            for line in fh:
                start = scanned_size
                scanned_size += len(line)
                if not line.endswith(b"\n"):
                    incomplete = True
                    continue
                if not line.strip():
                    continue
                try:
                    # The sink emits UTF-8 JSON objects. Keep the standard byte
                    # decoder for BOMs, alternate encodings and non-object lines.
                    obj = json.loads(
                        line.decode("utf-8", "surrogatepass") if line[:2] == b'{"' else line,
                        object_pairs_hook=_unique_audit_object if reject_duplicate_keys else None,
                        parse_constant=_reject_audit_constant if reject_duplicate_keys else None,
                        parse_float=_finite_audit_float if reject_duplicate_keys else None,
                    )
                    if not isinstance(obj, dict):
                        incomplete = True
                        continue
                    if reject_duplicate_keys:
                        _validate_audit_unicode(obj)
                    if latest is not None and len(line) <= _INLINE_LINE_BYTES:
                        latest.append((start, line))
                    elif index is not None:
                        digest = hashlib.sha256(line).digest()
                        packed = _INDEX_RECORD.pack(start, len(line), digest)
                        if latest is None:
                            index.write(packed)
                        else:
                            latest.append(packed)
                    if visit is not None:
                        visit(obj)
                    total += 1
                except (ValueError, UnicodeError, RecursionError):
                    incomplete = True

            if _file_version(os.fstat(fh.fileno())) != scan_version:
                raise _AuditSourceChanged("audit source changed during full scan")
            status = "partial" if incomplete else "ready"
            if limit is None:
                _verify_readback_snapshot(target, fh, scan_version)
                return status, [], total
            if index is None:
                raise RuntimeError("paginated audit reads require an offset index")
            if latest is not None:
                for entry in latest:
                    if isinstance(entry, bytes):
                        index.write(entry)
                    else:
                        start, raw = entry
                        index.write(
                            _INDEX_RECORD.pack(start, len(raw), hashlib.sha256(raw).digest())
                        )
            records = _read_indexed_page(
                fh,
                index,
                target,
                total=len(latest) if latest is not None else total,
                offset=offset,
                limit=limit,
                source_version=scan_version,
            )
            return status, records, total
    except FileNotFoundError:
        return "not_found", [], 0
    except OSError:
        return "unavailable", [], 0


def _scan_records(visit: Callable[[dict[str, Any]], None]) -> str:
    source_status, _, _ = _scan_source(visit, reject_duplicate_keys=True)
    return source_status


def _load_indexed_records(*, limit: int, offset: int) -> tuple[list[dict[str, Any]], int, str]:
    if not audit_log_path():
        return [], 0, "not_configured"
    try:
        with tempfile.TemporaryFile(mode="w+b") as index:
            source_status, records, total = _scan_source(index=index, offset=offset, limit=limit)
    except OSError:
        return [], 0, "unavailable"
    if source_status not in {"ready", "partial"}:
        return [], 0, source_status
    return records, total, source_status


def list_audit_log_entries(*, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    records, total, source_status = _load_indexed_records(limit=limit, offset=offset)
    return {
        "items": records,
        "total": total,
        "path_configured": source_status != "not_configured",
        "source_status": source_status,
    }


def read_audit_receipt(audit_id: int) -> dict[str, Any] | None:
    """Resolve a receipt only if the complete source identifies exactly one row."""
    found = None
    ambiguous = False

    def match(row: dict[str, Any]) -> None:
        nonlocal found, ambiguous
        stored_id = row.get("audit_id")
        if type(stored_id) is int and stored_id == audit_id:
            if found is not None:
                ambiguous = True
            found = row

    status = _scan_records(match)
    if status != "ready":
        raise AuditSourceUnavailable(status)
    if ambiguous:
        raise AuditSourceUnavailable("ambiguous_receipt")
    return found


def export_audit_log_csv(*, limit: int = 500) -> str:
    """Export only from a readable, complete source."""
    export_limit = max(1, min(int(limit), 2000))
    records, _, source_status = _load_indexed_records(offset=0, limit=export_limit)
    if source_status != "ready":
        raise AuditSourceUnavailable(source_status)
    if not records:
        return "action,timestamp,success,user_id,ip\n"

    fieldnames = list(dict.fromkeys(key for row in records for key in row))
    reserved = set(fieldnames)
    headers = []
    for key in fieldnames:
        header = neutralize_spreadsheet_formula(key)
        if header != key:
            # Keep original literal column names distinct after escaping.
            while header in reserved:
                header = "'" + header
            reserved.add(header)
        headers.append(header)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in records:
        writer.writerow(neutralize_spreadsheet_formula(row.get(key, "")) for key in fieldnames)
    return buf.getvalue()
