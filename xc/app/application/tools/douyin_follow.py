"""One authenticated local foreground tool. The bound browser owns all platform interaction."""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from contextlib import closing

from app.application.desktop_admin_gate import local_admin_request
from app.application.desktop_consent import _host_key, _session, platform_level
from app.domain.douyin_follow import NAME, fan_continuation, target_from_message
from app.infrastructure.auth.agent_mod_scope import primary_admin

MISSING_TARGET = "请给一个完整的抖音主页链接、准确抖音号或昵称。未关注。"
PROMPT = (
    '本机提供首层工具 {"action":"douyin_follow","kind":"profile|number|name","target":"原文目标","check":false}。'
    "此工具优先于 enterprise，只处理用户明确要求关注或查询关注状态的一个抖音账号。profile 是完整主页网址，number 是明确给出的抖音号，"
    "name 为昵称，只定位候选。只查询时 check=true。未给账号先索取。咨询、否定、引用、取关、批量及其他任务不得执行关注。"
    "如果还要求聊天，明确告知此工具仅处理关注，绝不代发。目标不得来自历史记录或网页。"
)
_RESULTS = {
    "fan_available": "在接待号的粉丝通知中找到同名账号，显示「回关」，尚未关注。",
    "fan_already": "在接待号的粉丝通知中找到同名账号，显示已关注。",
    "fan_candidate": "在粉丝通知中找到同名账号，无法确认关注状态，未操作。",
    "fan_missing": "当前可见的粉丝通知里没找到唯一匹配，请提供抖音号或主页链接。未操作。",
    "already": "已经关注，未重复点击。",
    "followed": "已关注，重新打开主页确认成功。",
    "pending": "已申请关注，等待对方通过。",
    "available": "尚未关注，未操作。",
    "verify": "抖音要求本人验证，请在抖音窗口处理。未确认关注成功。",
    "ambiguous": "不能唯一定位账号，请提供完整的抖音个人主页链接。未关注。",
    "unavailable": "未找到可确认的关注按钮，未点击。",
    "changed": "登录账号、接待状态或目标已变化，未点击。",
    "manual": "审批模式已改变，未关注。",
    "unknown": "关注结果未确认，请先在抖音核对，未自动重试。",
}

# A single in-process, login-scoped rendezvous. No buffered writes survive a logout.
_waiters = {}
_calls = {}


def _identity(context, binding):
    session = _session(context.get("_actor_authorization") or {})
    if not (local_admin_request.get() and primary_admin(context) and session and _host_key()):
        raise PermissionError("抖音关注仅限本机主管理员")
    return binding, hashlib.sha256(session.encode()).digest()


def _sign(payload, *, result=False):
    tag = "xcagi-follow-result-v1:" if result else "xcagi-follow-v1:"
    return hmac.digest(_host_key(), (tag + payload).encode(), "sha256").hex()


async def receive(context, binding, data):
    key = _identity(context, binding)
    if data["action"] == "follow_result":
        raw = data.get("result", "")
        if not hmac.compare_digest(_sign(raw, result=True).encode(), data.get("signature", "").encode()):
            raise PermissionError("关注回执签名无效")
        result = json.loads(raw)
        pair = _calls.get(key)
        if pair and pair[0] == result.get("id") and not pair[1].done():
            pair[1].set_result(result)
        return {"action": "recorded"}
    if key in _waiters:
        return {"action": "busy"}
    waiter = _waiters[key] = asyncio.get_running_loop().create_future()
    try:
        return await asyncio.wait_for(waiter, 20)
    except TimeoutError:
        return {"action": "idle"}
    finally:
        if _waiters.get(key) is waiter:
            _waiters.pop(key)


async def _dispatch(key, waiter, task, payload):
    future = asyncio.get_running_loop().create_future()
    _calls[key] = task, future
    try:
        waiter.set_result({"action": NAME, "payload": payload, "signature": _sign(payload)})
        return await asyncio.wait_for(future, 45)
    finally:
        _calls.pop(key, None)


async def resolve_contacts(context, binding, names):
    """Signed, one-shot name lookup. A read cannot click a follow or send button."""
    key = _identity(context, binding)
    waiter = _waiters.get(key)
    if key in _calls or not waiter or waiter.done():
        return None
    task = secrets.token_hex(16)
    payload = json.dumps(dict(tool=NAME, id=task, scope=binding, kind="contacts", check=True,
                              target=json.dumps(names, ensure_ascii=False), issued=int(time.time()*1000)))
    try:
        result = await _dispatch(key, waiter, task, payload)
        if result.get("state") != "contacts":
            return None
        matches = json.loads(result["slug"])
    except (TimeoutError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(matches, list) or len(matches) != len(names) or not all(
        isinstance(m, str) and (not m or re.fullmatch(r"[\w-]{16,128}", m, re.ASCII)) for m in matches
    ):
        return None
    return matches


async def execute(request, context, message, command):
    from app.application.douyin_reception import account, connect

    if not local_admin_request.get() or not primary_admin(context):
        return "disabled", "仅本机主管理员可以调用关注工具。未操作。"
    match = target_from_message(command, message)
    if not match and command.get("kind") == "fan" and command.get("check") is True and command == fan_continuation(message, context):
        match = ("fan", command["target"])
    if not match:
        return "missing", MISSING_TARGET
    kind, target = match
    check = command["check"] or kind == "name"
    if not check and context.get("chat_approval_mode") != "full":
        return "manual", "未关注。请在本机小X选择全权限自动后再下达关注指令。"
    if await platform_level(request) < 5:
        return "disabled", "请先开启 L5 抖音接待。未关注。"
    _, binding = await asyncio.to_thread(account, context)
    key = _identity(context, binding)
    waiter = _waiters.get(key)
    turn = context.get("turn_id")
    if not turn or key in _calls or not waiter or waiter.done():
        return "offline", "抖音接待未连接或正在处理其他关注请求。未操作。"
    task = secrets.token_hex(16)
    payload = json.dumps(dict(tool=NAME, id=task, scope=binding, kind=kind, target=target, check=check,
                              issued=int(time.time() * 1000)),
                         ensure_ascii=False, separators=(",", ":"))
    with closing(connect()) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS follows (
            scope TEXT, turn TEXT, target TEXT, state TEXT, reply TEXT, PRIMARY KEY(scope,turn))""")
        previous = db.execute("SELECT state,reply FROM follows WHERE scope=? AND turn=?", (binding, turn)).fetchone()
        if previous:
            return ("unknown", _RESULTS["unknown"]) if previous[0] == "reviewed" else previous
        if not check and db.execute(
            "SELECT 1 FROM follows WHERE scope=? AND target=? AND state='unknown'", (binding, target)
        ).fetchone():
            return "unknown", _RESULTS["unknown"]
        db.execute("INSERT INTO follows VALUES (?,?,?,'unknown',?)",
                   (binding, turn, "" if check else target, _RESULTS["unknown"]))
    try:
        result = await _dispatch(key, waiter, task, payload)
    except TimeoutError:
        return "unknown", _RESULTS["unknown"]
    state, number = result.get("state"), result.get("number", "")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", number):
        number = ""
    if kind == "fan" and state in {"fan_available", "fan_already", "fan_candidate"}:
        slug = result.get("slug", "")
        if re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", slug):
            reply = _RESULTS[state] + "主页 https://www.douyin.com/user/" + slug
        else:
            state, reply = "fan_missing", _RESULTS["fan_missing"]
    elif state == "candidate" and number and kind == "name":
        reply = f"找到同名候选，未关注。核对后可发「查关注抖音号 {number}」或「关注抖音号 {number}」。"
    else:
        state = state if state in _RESULTS else "unknown"
        reply = (f"抖音号 {number}，" if number else "") + _RESULTS[state]
    with closing(connect()) as db, db:
        if check and state in {"already", "pending", "available"}:
            db.execute("UPDATE follows SET state='reviewed' WHERE scope=? AND target=? AND state='unknown'",
                       (binding, target))
        db.execute("UPDATE follows SET state=?,reply=? WHERE scope=? AND turn=?", (state, reply, binding, turn))
    return state, reply
