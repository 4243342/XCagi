"""SQLite state store, account scoping, and followup tracking helpers for Douyin reception."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from app.application.agent_runtime.chat import xiaox_admin
from app.application.agent_task_context import authorized_personal_memory_id
from app.application.computer_use import ComputerUseService
from app.domain.shared_services import kellai_binding_store as wallet

# 抖音私信自动接待等待小X原任务回复的最长时间；覆盖模型网关首跳 90 秒超时 + 回退回复时间。
WATCH_TIMEOUT_SECONDS = 180.0
# 已先回复确认的私信任务，后台完成后再把结果发回原会话的最长等待时间。
FOLLOWUP_TIMEOUT_SECONDS = 1800.0


def watch_expired(stamp):
    try:
        waited = (datetime.now(UTC) - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return False
    return waited >= WATCH_TIMEOUT_SECONDS


def followup_expired(stamp):
    try:
        waited = (datetime.now(UTC) - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return False
    return waited >= FOLLOWUP_TIMEOUT_SECONDS


def account(context):
    actor = context.get("_actor_authorization") or {}
    market = actor.get("market_authorization") or {}
    if (
        not xiaox_admin(context)
        or context.get("mod_id")
        or context.get("active_mod_id")
        or market.get("account_owner_id") not in (None, market.get("session_owner_id"))
        or not market.get("session_owner_id")
        or not authorized_personal_memory_id(context)
    ):
        raise PermissionError("请用本机管理员身份登录")
    scope = tuple(map(str, (actor["tenant_id"], actor["user_id"], market["session_owner_id"])))
    return scope, wallet.browser_reception_scope(scope)


def connect():
    root = ComputerUseService().root
    root.mkdir(exist_ok=True, mode=0o700, parents=True)
    db = sqlite3.connect(root / "reception.sqlite3")
    db.execute("""CREATE TABLE IF NOT EXISTS replies (
        scope TEXT, channel TEXT, event TEXT, state TEXT, message TEXT, reply TEXT, stamp TEXT,
        PRIMARY KEY(scope, channel, event))""")
    db.execute("""CREATE TABLE IF NOT EXISTS followups (
        scope TEXT, event TEXT, run_id TEXT, message TEXT, reply TEXT, state TEXT, stamp TEXT,
        PRIMARY KEY(scope, event))""")
    db.execute("""CREATE TABLE IF NOT EXISTS reply_full (
        scope TEXT, channel TEXT, event TEXT, reply TEXT, stamp TEXT,
        PRIMARY KEY(scope, channel, event))""")
    return db


class ExistingReply(ValueError):
    pass


def followup_create(binding, event, run_id, message):
    with closing(connect()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO followups VALUES (?,?,?,?,'','waiting',?)",
            (binding, event, run_id, message, datetime.now(UTC).isoformat()),
        )
        return (
            db.execute(
                "SELECT 1 FROM followups WHERE scope=? AND event=? AND state IN ('waiting','ready')",
                (binding, event),
            ).fetchone()
            is not None
        )


def pending_followups(binding):
    cutoff = (datetime.now(UTC) - timedelta(seconds=FOLLOWUP_TIMEOUT_SECONDS)).isoformat()
    with closing(connect()) as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT event FROM followups WHERE scope=? AND state IN ('waiting','ready') "
                "AND stamp >= ? ORDER BY stamp",
                (binding, cutoff),
            )
        ]


def release_stale_drafts(binding, seconds=120):
    cutoff = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    followup_cutoff = (
        datetime.now(UTC) - timedelta(seconds=FOLLOWUP_TIMEOUT_SECONDS)
    ).isoformat()
    with closing(connect()) as db, db:
        db.execute(
            "UPDATE replies SET state='review', reply='草稿尚未确认发送，请在本机小X核对原会话' "
            "WHERE scope=? AND channel='dm' AND state='draft' AND stamp < ?",
            (binding, cutoff),
        )
        db.execute(
            "UPDATE followups SET state='expired', reply='任务已超时，请在本机小X查看进度' "
            "WHERE scope=? AND state IN ('waiting','ready') AND stamp < ?",
            (binding, followup_cutoff),
        )


def exchange(key, action, message="", reply=""):
    with closing(connect()) as db, db:
        if action in ("claim", "reclaim"):
            if action == "reclaim" and key[1] != "comment":
                return 0
            return db.execute(
                """UPDATE replies SET state='reserved' WHERE scope=? AND channel=? AND event=?
                          AND reply=? AND state=?""",
                (*key, reply, "unconfirmed" if action == "reclaim" else "draft"),
            ).rowcount
        if action == "receipt":
            db.execute(
                """UPDATE replies SET state='visible' WHERE scope=? AND channel=? AND event=?
                          AND reply=? AND state='reserved'""",
                (*key, reply),
            )
            return db.execute(
                "SELECT 1 FROM replies WHERE scope=? AND channel=? AND event=? AND reply=? AND state='visible'",
                (*key, reply),
            ).fetchone()
        if action == "admit":
            return db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?,'processing',?,'',?)",
                (*key, message, datetime.now(UTC).isoformat()),
            ).rowcount
        if action == "watch":
            return db.execute(
                "UPDATE replies SET state='watching',reply=? WHERE scope=? AND channel=? AND event=? AND state='processing'",
                (reply, *key),
            ).rowcount
        if action == "finish":
            return db.execute(
                "UPDATE replies SET state='draft',reply=? WHERE scope=? AND channel=? AND event=? AND state='watching' AND reply=?",
                (reply, *key, message),
            ).rowcount
        if action == "expire":
            return db.execute(
                "UPDATE replies SET state='review',reply=? WHERE scope=? AND channel=? AND event=? AND state='watching' AND reply=?",
                (message, *key, reply),
            ).rowcount
        if action in ("review", "complete"):
            return db.execute(
                "UPDATE replies SET state=?,reply=? WHERE scope=? AND channel=? AND event=? AND state='processing'",
                ("draft" if action == "complete" else action, reply, *key),
            ).rowcount
        if action == "draft":
            return db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?,'draft',?,?,?)",
                (*key, message, reply, datetime.now(UTC).isoformat()),
            ).rowcount
        if db.execute(
            "SELECT 1 FROM replies WHERE scope=? AND channel=? AND event=?", key
        ).fetchone():
            raise ExistingReply("这条来信已有发送记录，未重复提交，请核对原会话")
        return db.execute(
            """SELECT message, reply FROM replies WHERE scope=? AND channel=? AND state='visible'
                             ORDER BY stamp DESC LIMIT 8""",
            key[:2],
        ).fetchall()[::-1]


def recalled_totals(context):
    """Local verified counters only. Never project private messages into another chat."""
    if not (ComputerUseService().root / "reception.sqlite3").is_file():
        return ""
    identity, scope = account(context)
    with closing(connect()) as db:
        counts = dict(
            db.execute(
                """SELECT channel,count(*) FROM replies WHERE scope=? AND state='visible'
                                     GROUP BY channel""",
                (scope,),
            )
        )
        review = db.execute(
            "SELECT count(*) FROM replies WHERE scope=? AND channel='dm' AND state='review'",
            (scope,),
        ).fetchone()[0]
    guests = wallet.chat_contacts(identity, scope)
    return (
        f"抖音本人接待，本机自动回复记录共私信 {counts.get('dm', 0)} 条，评论 {counts.get('comment', 0)} 条。"
        f"当前仅聊天好友 {len(guests)} 位。另有{review}条私信的任务未回传，需查看原任务。历史消息只代表当时，不包含手动接待。"
    )
