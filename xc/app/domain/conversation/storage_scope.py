"""Map a public conversation to a single durable session, never to a legacy row."""

from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import String, and_, cast, func, select

from app.db.models.ai import AIConversationSession
from app.db.models.user import User
from app.domain.conversation.builtin_sessions import BUILTIN_SESSION_IDS
from app.http.request_context import get_current_http_request
from app.request_active_mod_ctx import get_request_active_mod_id

# Only set after an authorized worker binding has been checked against the host session.
worker_mod: ContextVar[tuple[str, str, str] | None] = ContextVar(
    "conversation_worker_mod", default=None
)


def storage_tenant(owner: int, tenant: str) -> str:
    # Platform accounts have no enterprise. This private storage key must never
    # become an execution tenant or allow business operations.
    return tenant or f"account:{owner}"


@dataclass(frozen=True)
class ConversationStorageScope:
    owner: int
    tenant: str
    mod: str

    def matches(self):
        return and_(
            AIConversationSession.user_id == self.owner,
            AIConversationSession.scope_tenant_id == self.tenant,
            AIConversationSession.scope_mod_id == self.mod,
            AIConversationSession.public_session_id.is_not(None),
        )

    def key(self, public_id: str):
        if public_id in BUILTIN_SESSION_IDS:
            return self.session(public_id)
        # The original owner is immutable within this tenant and Mod.
        return and_(
            AIConversationSession.scope_tenant_id == self.tenant,
            AIConversationSession.scope_mod_id == self.mod,
            AIConversationSession.public_session_id == public_id,
        )

    def session(self, public_id: str):
        return and_(self.matches(), AIConversationSession.public_session_id == public_id)

    def new_session(self, public_id: str) -> dict:
        return {
            "session_id": "conversation:" + uuid4().hex,
            "public_session_id": public_id,
            "scope_tenant_id": self.tenant,
            "scope_mod_id": self.mod,
        }


def _verified_scope(owner: int | None) -> ConversationStorageScope | None:
    if type(owner) is not int or owner <= 0:
        raise PermissionError("A durable conversation owner is required")
    mod = get_request_active_mod_id()
    request = get_current_http_request()
    verified = getattr(request.state, "verified_conversation_scope", None) if request else None
    if mod and worker_mod.get() is not None:
        verified = worker_mod.get()
    if verified is not None:
        actor, tenant, selected = verified
        if actor != str(owner) or selected != mod or (mod and not tenant):
            raise PermissionError("Conversation owner or scope changed")
        if tenant:
            return ConversationStorageScope(owner, tenant, mod)
    if mod:
        raise PermissionError("An authorized conversation Mod is required")
    return None


def _account_tenant(owner: int):
    # COALESCE inside SELECT distinguishes an existing tenantless account
    # from a missing user, for which the scalar subquery still returns NULL.
    return select(func.coalesce(cast(User.tenant_id, String), storage_tenant(owner, ""))).where(
        User.id == owner
    )


def session_page_scope(owner: int):
    # Keep paging to one query even when no request context is present.
    scope = _verified_scope(owner)
    if scope:
        return scope.matches()
    tenant = _account_tenant(owner).scalar_subquery()
    return and_(
        AIConversationSession.user_id == owner,
        AIConversationSession.scope_tenant_id == tenant,
        AIConversationSession.scope_mod_id == "",
        AIConversationSession.public_session_id.is_not(None),
    )


def storage_scope(db, owner: int | None) -> ConversationStorageScope:
    scope = _verified_scope(owner)
    if scope:
        return scope
    tenant = db.scalar(_account_tenant(owner))
    if tenant is None:
        raise PermissionError("A durable conversation tenant is required")
    return ConversationStorageScope(owner, str(tenant), "")
