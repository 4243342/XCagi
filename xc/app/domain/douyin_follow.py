"""Resolve a single Douyin follow target from the AI decision for the current turn."""

import re

NAME = "douyin_follow"
_PROFILE = re.compile(r"https?://www\.douyin\.com/user/([a-zA-Z0-9_-]{16,128})")
_SLUG = re.compile(r"[a-zA-Z0-9_-]{16,128}")
_NUMBER = re.compile(r"[a-zA-Z0-9_.-]{3,64}")


def chat_contacts_command(message):
    """Parse an owner settings request. Only a self-contained imperative can change the list."""
    text = message.strip().rstrip("。！!")
    if re.fullmatch(r"(?:查|查看|查询|列出|看看)(?:一下)?(?:我的)?(?:仅)?(?:聊天)?好友(?:列表|名单)?", text):
        return "list", []
    match = re.fullmatch(
        r"(?:请|帮我|请帮我|麻烦你)?\s*(?:"
        r"(?:添加|加入|加|授权)(?:为|到)?(?:仅)?(?:聊天)?好友[：: ]*(.+)|"
        r"(?:把|将)(.+?)(?:添加|加入|加)(?:为|到|进)(?:仅)?(?:聊天(?:好友|名单|列表|里面)|好友)|"
        r"添加(.+?)为(?:仅)?(?:聊天)?好友|"
        r"授权给(?:他|她)?(.+?)(?:回消息|回复私信|自动回复)(?:啊|吧)?)", text
    )
    if match:
        raw = next(g for g in match.groups() if g).strip()
        if re.search(r"(?:不要|取消|别把|不想|不能|可以|能否|我的意思|除了|怎么|为什么|回复他|回复她)", raw):
            return "hint", []
        raw = re.sub(r"\s+(?:和|跟|以及|还有)\s+", "、", raw)
        targets = list(dict.fromkeys(re.split(r"[\s、,，]+", raw)))
        if all(re.fullmatch(r"[\w.-]{1,48}|https://www\.douyin\.com/user/[\w-]{16,128}/?", s)
               and s not in ("他", "她", "对方", "全部", "所有人") for s in targets):
            return "add", targets
        return "hint", []
    if re.fullmatch(r"(?:看一下|看看)?(?:能不能|可以)?加(?:一个|个)?关注(?:列表|里面|里)的.+", text):
        return "hint", []
    if re.search(r"(?:添加到聊天里面|加到聊天好友|添加(?:聊天)?好友|添加到聊天列表|加入聊天名单)", text):
        return "hint", []
    return None


def target_from_message(command, message):
    """AI decides kind and target; the local guard only checks the target is in this turn's message."""
    if not isinstance(command, dict) or command.get("action") != NAME or not isinstance(message, str):
        return None
    kind, target = command.get("kind"), command.get("target")
    if not isinstance(target, str):
        return None
    target = target.strip()
    if not target or target not in message:
        return None
    if kind == "number":
        if _NUMBER.fullmatch(target) and re.search(
            rf"(?<![a-zA-Z0-9_.-]){re.escape(target)}(?![a-zA-Z0-9_.-])", message
        ):
            return kind, target
    elif kind == "profile":
        found = _PROFILE.search(target)
        slug = found[1] if found else (target if _SLUG.fullmatch(target) else "")
        if slug and slug in message:
            return kind, slug
    elif kind in ("name", "fan") and len(target) <= 48:
        return kind, target
    return None
