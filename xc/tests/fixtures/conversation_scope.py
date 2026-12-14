"""Resolve exactly one host conversation before inspecting or changing its storage rows."""

from app.db.models import AIConversationSession


def host_session(db, actor, public_id):
    return (
        db.query(AIConversationSession)
        .filter_by(
            user_id=actor.user_id,
            scope_tenant_id=str(actor.tenant_id),
            scope_mod_id="",
            public_session_id=public_id,
        )
        .one()
    )
