"""Personal conversation display preferences in the existing host database."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from app.db.models import UserPreference
from app.db.session import get_host_db
from app.domain.conversation.builtin_sessions import BUILTIN_SESSION_IDS
from app.domain.shared_services.user_preference_service import (
    CONVERSATION_DISPLAY_OWNER_PREFIX,
    _lock_preference_write,
)

# These entries start pinned in the mobile conversation list.
_DEFAULT_PINNED = frozenset(BUILTIN_SESSION_IDS)
State = dict[str, Any]


def _key(conversation_id: str) -> str:
    # Bound the host table's indexed key even for long or Unicode public IDs.
    return hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()


def _defaults(user_id: int, conversation_id: str) -> State:
    return {
        "user_id": user_id,
        "conversation_id": conversation_id,
        "is_pinned": conversation_id in _DEFAULT_PINNED,
        "is_hidden": False,
        "is_followed": True,
        "unread_count": 0,
    }


def _decode(row: UserPreference, user_id: int) -> State:
    value = json.loads(row.preference_value or "")
    if not isinstance(value, dict):
        raise ValueError("Invalid stored conversation display state")
    conversation_id = value.get("conversation_id")
    if (
        not isinstance(conversation_id, str)
        or _key(conversation_id) != row.preference_key
        or type(value.get("user_id")) is not int
        or value["user_id"] != user_id
        or any(
            type(value.get(flag)) is not bool for flag in ("is_pinned", "is_hidden", "is_followed")
        )
        or type(value.get("unread_count")) is not int
        or value["unread_count"] < 0
    ):
        raise ValueError("Invalid stored conversation display state")
    return value


class ConversationStateService:
    """All display operations use the scoped preference row, separate from the transcript."""

    def __init__(self, *, tenant_id: str, mod_id: str) -> None:
        self.tenant_id = tenant_id
        self.mod_id = mod_id

    def _owner(self, user_id: int) -> str:
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("An authenticated conversation owner is required")
        scope = json.dumps([user_id, self.tenant_id, self.mod_id], separators=(",", ":"))
        return CONVERSATION_DISPLAY_OWNER_PREFIX + scope

    def get_state(self, *, user_id: int, conversation_id: str) -> State:
        owner = self._owner(user_id)
        with get_host_db() as db:
            row = db.scalar(
                select(UserPreference).filter_by(
                    user_id=owner, preference_key=_key(conversation_id)
                )
            )
            if row is None or row.preference_value is None:
                return _defaults(user_id, conversation_id)
            return _decode(row, user_id)

    def get_all_states(self, *, user_id: int) -> list[State]:
        owner = self._owner(user_id)
        with get_host_db() as db:
            rows = db.scalars(
                select(UserPreference)
                .filter_by(user_id=owner)
                .where(UserPreference.preference_value.is_not(None))
                .order_by(UserPreference.id)
            )
            return [_decode(row, user_id) for row in rows]

    def _mutate(
        self, user_id: int, conversation_id: str, update: Callable[[State], State]
    ) -> State:
        owner = self._owner(user_id)
        key = _key(conversation_id)
        with get_host_db() as db:
            _lock_preference_write(db, owner, key)
            row = db.scalar(select(UserPreference).filter_by(user_id=owner, preference_key=key))
            if row is None:
                state = _defaults(user_id, conversation_id)
                row = UserPreference(user_id=owner, preference_key=key)
                db.add(row)
            elif row.preference_value is None:
                state = _defaults(user_id, conversation_id)
            else:
                state = _decode(row, user_id)
            updated = update(state)
            row.preference_value = json.dumps(updated, ensure_ascii=False, separators=(",", ":"))
        return updated

    def toggle_pinned(self, *, user_id: int, conversation_id: str) -> State:
        return self._mutate(
            user_id, conversation_id, lambda r: dict(r, is_pinned=not r["is_pinned"])
        )

    def toggle_hidden(self, *, user_id: int, conversation_id: str) -> State:
        return self._mutate(
            user_id, conversation_id, lambda r: dict(r, is_hidden=not r["is_hidden"])
        )

    def toggle_followed(self, *, user_id: int, conversation_id: str) -> State:
        return self._mutate(
            user_id, conversation_id, lambda r: dict(r, is_followed=not r["is_followed"])
        )

    def mark_read(self, *, user_id: int, conversation_id: str) -> State:
        return self._mutate(user_id, conversation_id, lambda r: dict(r, unread_count=0))

    def mark_unread(self, *, user_id: int, conversation_id: str) -> State:
        return self._mutate(
            user_id, conversation_id, lambda r: dict(r, unread_count=r["unread_count"] + 1)
        )

    def delete(self, *, user_id: int, conversation_id: str) -> State:
        owner = self._owner(user_id)
        key = _key(conversation_id)
        with get_host_db() as db:
            _lock_preference_write(db, owner, key)
            row = db.scalar(select(UserPreference).filter_by(user_id=owner, preference_key=key))
            existed = row is not None and row.preference_value is not None
            if existed:
                _decode(row, user_id)
            if row is None:
                row = UserPreference(user_id=owner, preference_key=key)
                db.add(row)
            # A reviewed legacy import must also respect deletes that preceded it.
            row.preference_value = None
        return {"deleted": existed, "conversation_id": conversation_id}

    def import_reviewed_state(
        self,
        state: State,
        *,
        source_file_sha256: str,
        source_line_number: int,
        source_line_sha256: str,
        evidence: str,
        apply: bool,
    ) -> str:
        """One legacy owner/conversation can enter exactly one verified destination."""
        owner = self._owner(state["user_id"])
        key = _key(state["conversation_id"])
        receipt_owner = CONVERSATION_DISPLAY_OWNER_PREFIX + "reviewed-import"
        # Legacy JSONL has one namespace per user and public conversation, even
        # across reordered, appended, reformatted, or independently copied files.
        source_key = _key(
            json.dumps([state["user_id"], state["conversation_id"]], separators=(",", ":"))
        )
        with get_host_db() as db:
            if apply:
                _lock_preference_write(db, owner, key)
                if db.get_bind().dialect.name == "postgresql":
                    # SQLite already holds its writer reservation. PostgreSQL
                    # also serializes destinations that claim the same legacy row.
                    _lock_preference_write(db, receipt_owner, source_key)
            prior = db.scalar(
                select(UserPreference).filter_by(user_id=receipt_owner, preference_key=source_key)
            )
            if prior is not None:
                stored = json.loads(prior.preference_value or "")
                if stored["owner"] != owner or stored["key"] != key:
                    raise ValueError(
                        "Legacy conversation already reviewed with a different mapping"
                    )
                return "already_reviewed"
            existing = db.scalar(
                select(UserPreference).filter_by(user_id=owner, preference_key=key)
            )
            if apply:
                receipt = {
                    "owner": owner,
                    "key": key,
                    "user_id": state["user_id"],
                    "conversation_id": state["conversation_id"],
                    "source_file_sha256": source_file_sha256,
                    "source_line": source_line_number,
                    "source_line_sha256": source_line_sha256,
                    "evidence": evidence,
                }
                db.add(
                    UserPreference(
                        user_id=receipt_owner,
                        preference_key=source_key,
                        preference_value=json.dumps(
                            receipt, ensure_ascii=False, separators=(",", ":")
                        ),
                    )
                )
                if existing is None:
                    db.add(
                        UserPreference(
                            user_id=owner,
                            preference_key=key,
                            preference_value=json.dumps(
                                state, ensure_ascii=False, separators=(",", ":")
                            ),
                        )
                    )
            return (
                "preserved_current"
                if existing is not None
                else ("imported" if apply else "eligible")
            )
