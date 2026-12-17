"""Resolve a single Douyin follow target from this turn only."""

import re

NAME = "douyin_follow"


def explicit_command(message):
    """Only an entire single-target command skips the semantic router."""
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


def target_from_message(command, message):
    kind, target = command.get("kind"), command.get("target")
    if (set(command) != {"action", "kind", "target", "check"} or command["action"] != NAME
            or type(command["check"]) is not bool or not isinstance(target, str)
            or not target or target != target.strip() or target not in message or "\n" in message):
        return None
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
