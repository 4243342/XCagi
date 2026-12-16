"""Local market-token cache with an explicit SQL session repository."""

from collections.abc import Callable, MutableMapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from logging import Logger
from typing import TYPE_CHECKING, Literal, Protocol

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.db.models.user import Session as UserSession

TokenKind = Literal["access", "refresh"]


class SessionTokenRepository(Protocol):
    def save(self, sid: str, access: str, refresh: str) -> None: ...
    def clear(self, sid: str) -> None: ...
    def save_if_matches(
        self, sid: str, access: str, refresh: str, owner: int | None,
        new_access: str, new_refresh: str,
    ) -> bool: ...
    def clear_if_matches(
        self, sid: str, access: str, refresh: str, owner: int | None
    ) -> bool: ...
    def read(self, sid: str, kind: TokenKind) -> str: ...
    def latest(self, kind: TokenKind, user_id: int | None = None) -> str: ...
    def owner(self, sid: str) -> int | None: ...


@dataclass
class SQLSessionTokens:
    database: Callable[[], AbstractContextManager[Session]]
    session_model: Callable[[], type["UserSession"]]

    def save(self, sid: str, access: str, refresh: str) -> None:
        model = self.session_model()
        with self.database() as db:
            row = db.query(model).filter(model.session_id == sid).first()
            if row is not None:
                row.market_access_token = access
                if refresh:
                    row.market_refresh_token = refresh
                db.commit()

    def clear(self, sid: str) -> None:
        model = self.session_model()
        with self.database() as db:
            row = db.query(model).filter(model.session_id == sid).first()
            if row is not None:
                if getattr(row, "market_access_token", None):
                    row.market_access_token = None
                if getattr(row, "market_refresh_token", None):
                    row.market_refresh_token = None
                db.commit()

    @staticmethod
    def _matches_token(column, expected: str):
        normalized = func.trim(func.coalesce(column, ""))
        return normalized == expected if expected else or_(column.is_(None), normalized == "")

    def _update_if_matches(
        self, sid: str, access: str, refresh: str, owner: int | None,
        values: dict[str, str | None],
    ) -> bool:
        model = self.session_model()
        owner_match = model.user_id.is_(None) if owner is None else model.user_id == owner
        conditions = [
            model.session_id == sid,
            owner_match,
            self._matches_token(model.market_access_token, access),
            self._matches_token(model.market_refresh_token, refresh),
        ]
        with self.database() as db:
            changed = db.query(model).filter(*conditions).update(
                values, synchronize_session=False
            )
            db.commit()
        return changed == 1

    def clear_if_matches(self, sid: str, access: str, refresh: str, owner: int | None) -> bool:
        return self._update_if_matches(
            sid, access, refresh, owner,
            {"market_access_token": None, "market_refresh_token": None},
        )

    def save_if_matches(
        self, sid: str, access: str, refresh: str, owner: int | None,
        new_access: str, new_refresh: str,
    ) -> bool:
        return self._update_if_matches(
            sid, access, refresh, owner,
            {"market_access_token": new_access, "market_refresh_token": new_refresh},
        )

    def read(self, sid: str, kind: TokenKind) -> str:
        model = self.session_model()
        with self.database() as db:
            row = db.query(model).filter(model.session_id == sid).first()
            raw = getattr(row, f"market_{kind}_token", None) if row is not None else None
            return (raw or "").strip() if raw is not None else ""

    def latest(self, kind: TokenKind, user_id: int | None = None) -> str:
        model = self.session_model()
        with self.database() as db:
            column = model.market_access_token if kind == "access" else model.market_refresh_token
            query = db.query(model).filter(column.isnot(None))
            if user_id is not None:
                query = query.filter(model.user_id == user_id)
            for row in query.order_by(model.created_at.desc()).limit(10).all():
                token = str(getattr(row, f"market_{kind}_token", "") or "").strip()
                if token:
                    return token
        return ""

    def owner(self, sid: str) -> int | None:
        model = self.session_model()
        with self.database() as db:
            row = db.query(model).filter(model.session_id == sid).first()
            return getattr(row, "user_id", None) if row is not None else None


@dataclass
class SessionTokens:
    access_tokens: MutableMapping[str, str]
    refresh_tokens: MutableMapping[str, str]
    repository: SessionTokenRepository
    logger: Logger

    def save(self, session_id: str, token: str, refresh_token: str | None = None) -> None:
        sid, access = (session_id or "").strip(), (token or "").strip()
        if not sid or not access:
            return
        self.access_tokens[sid] = access
        refresh = (refresh_token or "").strip()
        if refresh:
            self.refresh_tokens[sid] = refresh
        try:
            self.repository.save(sid, access, refresh)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("Could not persist market token: %s", type(exc).__name__)

    def clear(self, session_id: str) -> None:
        sid = (session_id or "").strip()
        if sid:
            self.access_tokens.pop(sid, None)
            self.refresh_tokens.pop(sid, None)
        try:
            self.repository.clear(sid)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("Could not clear market token: %s", type(exc).__name__)

    def clear_if_matches(
        self, session_id: str, access: str, refresh: str, owner: int | None
    ) -> bool:
        sid = (session_id or "").strip()
        if not sid:
            return False
        try:
            changed = self.repository.clear_if_matches(sid, access, refresh, owner)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("Could not conditionally clear market token: %s", type(exc).__name__)
            return False
        if changed:
            for tokens, expected in (
                (self.access_tokens, access),
                (self.refresh_tokens, refresh),
            ):
                if tokens.get(sid) == expected:
                    tokens.pop(sid, None)
        return changed

    def save_if_matches(
        self, session_id: str, token: str, refresh_token: str,
        expected: tuple[str, str, int | None],
    ) -> bool:
        sid, access = (session_id or "").strip(), (token or "").strip()
        refresh = (refresh_token or "").strip()
        if not sid or not access or not refresh:
            return False
        try:
            return self.repository.save_if_matches(sid, *expected, access, refresh)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("Could not conditionally save market token: %s", type(exc).__name__)
            return False

    def read_confirmed(self, session_id: str, kind: TokenKind) -> str:
        """Read authoritative state or raise when revocation cannot be confirmed."""
        sid = (session_id or "").strip()
        if not sid:
            return ""
        token = self.repository.read(sid, kind)
        cache = self.access_tokens if kind == "access" else self.refresh_tokens
        if token:
            cache[sid] = token
        else:
            cache.pop(sid, None)
        return token

    def read(self, session_id: str, kind: TokenKind) -> str:
        operation = "session_market_token" if kind == "access" else "session_market_refresh_token"
        try:
            return self.read_confirmed(session_id, kind)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("%s: DB read failed: %s", operation, type(exc).__name__)
        return ""

    def latest(self, kind: TokenKind, user_id: int | None = None) -> str:
        operation = (
            "latest_session_market_token"
            if kind == "access"
            else "latest_session_market_refresh_token"
        )
        try:
            return self.repository.latest(kind, user_id)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("%s: DB read failed: %s", operation, type(exc).__name__)
            return ""

    def owner(self, session_id: str) -> int | None:
        sid = (session_id or "").strip()
        if not sid:
            return None
        try:
            return self.repository.owner(sid)
        except RECOVERABLE_ERRORS as exc:
            self.logger.warning("Could not resolve market session owner: %s", type(exc).__name__)
            return None
