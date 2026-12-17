"""Resolve a single Douyin follow target with current-turn authority for writes."""

import re

NAME = "douyin_follow"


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


def explicit_command(message):
    """Only an entire single-target command skips the semantic router."""
    fan = re.fullmatch(r"查粉丝(?:昵称)?[：: ]*([^\s/\\?#]{1,48})", message.strip())
    if fan:
        return {"action": NAME, "kind": "fan", "target": fan[1], "check": True}
    name = re.fullmatch(r"查关注昵称[：: ]+([^\s/\\?#]{1,48})", message.strip())
    if name:
        return {"action": NAME, "kind": "name", "target": name[1], "check": True}
    match = re.fullmatch(
        r"(关注|查关注)\s*(?:抖音号\s*[：:]?\s*([a-zA-Z0-9_.-]{3,64})|"
        r"(https://www[.]douyin[.]com/user/[a-zA-Z0-9_-]{16,128}/?))", message.strip()
    )
    if match:
        verb, number, profile = match.groups()
        return {"action": NAME, "kind": "number" if number else "profile",
                "target": number or profile, "check": verb == "查关注"}
    return None


def quoted_target_query(message, previous, history=None):
    """The owner must repeat the name from a follow request or a single quoted choice."""
    name = message.strip()
    if not previous or not re.fullmatch(r"[\w.-]{2,48}", name):
        return None
    choices = re.findall(r'[“「"‘]([^”」"’\n]+)[”」"’]', previous)
    mentioned = isinstance(history, list) and any(
        isinstance(item, dict) and item.get("role") == "user"
        and name in str(item.get("content") or "") and "关注" in str(item.get("content") or "")
        for item in history[-20:-1]
    )
    if choices == [name] or (not choices and mentioned and "昵称" in previous):
        return {"action": NAME, "kind": "name", "target": name, "check": True}
    return None


def fan_continuation(message, context):
    """A reference to followers can only locate a name the owner already supplied."""
    if not re.fullmatch(r"(?:[他她它]?(?:就)?在)?你?的?粉丝(?:列表|里[面]?|中)(?:有|找|看看|找找|找一下)?[。！!？?]?", message.strip()):
        return None
    history = context.get("_chat_history_messages") or context.get("recent_messages")
    if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
        return None
    last = history[-1]
    text = str(last.get("content") or "")
    if last.get("role") != "assistant" or "关注" not in text:
        return None
    for item in reversed(history[-16:-1]):
        if isinstance(item, dict) and item.get("role") == "user":
            query = quoted_target_query(str(item.get("content") or ""), text)
            if query:
                return dict(query, kind="fan")
    return None


def target_from_message(command, message):
    kind, target = command.get("kind"), command.get("target")
    if (set(command) != {"action", "kind", "target", "check"} or command["action"] != NAME
            or type(command["check"]) is not bool or not isinstance(target, str)
            or not target or target != target.strip() or target not in message or "\n" in message):
        return None
    if kind == "fan" and command["check"] and command == explicit_command(message):
        return kind, target
    if kind == "profile":
        links = re.findall(r"https://www[.]douyin[.]com/user/([a-zA-Z0-9_-]{16,128})(?=[/?#\s，。！]|$)", message)
        if len(links) == 1 and target.startswith("https://www.douyin.com/user/" + links[0]):
            return kind, links[0]
    if kind == "number" and re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", target):
        numbers = re.findall(r"抖音号\s*[：:]?\s*([a-zA-Z0-9_.-]{3,64})", message)
        if numbers == [target]:
            return kind, target
    if kind == "name" and re.fullmatch(r"[^\x00-\x1f/\\?#]{1,48}", target) and target not in (".", ".."):
        return kind, target
    return None
