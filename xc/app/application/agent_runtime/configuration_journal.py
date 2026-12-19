"""Qualification error type and reconciled attempt journal persistence helpers."""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.application.agent_runtime.runtime_error_surface import _RECEIPT_PROBLEMS
from app.infrastructure.xiaox.policy import RuntimePolicyError
from app.infrastructure.xiaox.transport import _write_private


class RuntimeSetupError(RuntimePolicyError):
    def __init__(
        self, code: str, message: str, *, checks: dict | None = None, receipt_problem: str = ""
    ):
        self.code = code
        self.checks = checks or {}
        self.receipt_problem = receipt_problem if receipt_problem in _RECEIPT_PROBLEMS else ""
        self.public_message = message
        super().__init__(message)


def _persist_reconciled_attempt(attempt: Path, previous: dict, current: dict) -> None:
    """Keep the verified original request journal before advancing its active pointer."""
    key = previous.get("pending_request_id")
    if key and current.get("pending_request_id") is None:
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
            raise OSError("Invalid original qualification request identity")
        if current.get("reconciled_request_id") != key:
            raise OSError("Original qualification receipt has not been verified")
        archive = attempt.with_name(f"attempt-reconciled-{key}.json")
        if archive.is_symlink():
            raise OSError("Invalid qualification archive")
        if archive.exists():
            # Do not overwrite the original reconciliation record after a crash.
            try:
                saved = json.loads(archive.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise OSError("Invalid existing qualification archive") from exc
            if (
                not isinstance(saved, dict)
                or saved.get("reconciled_request_id") != key
                or saved.get("route_identity") != previous.get("route_identity")
                or saved.get("host_identity") != previous.get("host_identity")
            ):
                raise OSError("Qualification archive identity mismatch")
        else:
            _write_private(archive, json.dumps(current))
    _write_private(attempt, json.dumps(current))
