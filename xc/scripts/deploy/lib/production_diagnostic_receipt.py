"""Public-safe deployment receipt; never forward raw health or log text."""

import json
import re
import sys

MAX_PAYLOAD = 256 * 1024
STATUSES = ("healthy", "degraded", "unhealthy")
PHASES = ("verified", "verify_failed", "apply_failed")


def obj(value):
    return value if isinstance(value, dict) else {}


def sha(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None


def status(value):
    return value if value in STATUSES else "unknown"


def component_status(components, name):
    ok = obj(components.get(name)).get("ok")
    return "ready" if ok is True else "not_ready" if ok is False else "unknown"


def failure_group(name):
    # Dynamic names include module identifiers and route paths. Never emit them.
    if name.startswith("industry_mod:") or name in {"mods_background", "deferred_mods"}:
        return "mods"
    if name.startswith(("route:", "business_route:")) or name == "deferred_routes":
        return "routes"
    if name.startswith("employee_memory."):
        return "memory"
    return {
        "ai_action_audit": "audit",
        "agent_task_dispatcher": "dispatcher",
        "employee_runtime": "employee",
        "deferred_employee": "employee",
        "employee_scheduler": "scheduler",
        "deferred_schedulers": "scheduler",
        "deferred_relay": "relay",
        "deferred_performance": "performance",
        "deferred_neuro": "neuro",
        "deferred_startup": "startup",
    }.get(name, "other")


def failure_groups(failures):
    """Preserve unknown vs observed empty. Output only bounded, fixed labels."""
    if not isinstance(failures, list):
        return None
    groups = {"required": set(), "optional": set()}
    for row in failures:
        item = obj(row)
        name = item.get("component")
        required = item.get("required")
        if not isinstance(name, str) or not name or not isinstance(required, bool):
            return None
        if item.get("ok") is not False:
            return None
        groups["required" if required else "optional"].add(failure_group(name))
    return {key: sorted(values) for key, values in groups.items()}


def unique_object(pairs):
    """Reject ambiguous input rather than trusting the last occurrence of a key."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate diagnostic key")
        result[key] = value
    return result


def reject_constant(_value):
    """Reject non-JSON constants even in fields omitted from the receipt."""
    raise ValueError("non-JSON diagnostic constant")


def checksum_match(observed, expected):
    if not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in (observed, expected)):
        return None
    return observed == expected


def receipt(raw, expected, phase, expected_artifact=None, expected_admin=None):
    payload = {}
    probe = "unavailable"
    if raw:
        probe = "invalid_payload"
        if len(raw) <= MAX_PAYLOAD:
            try:
                decoded = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
                if isinstance(decoded, dict):
                    if "build" in decoded and "git_sha" in decoded:
                        if decoded["git_sha"] != obj(decoded["build"]).get("git_sha"):
                            raise ValueError("conflicting deployment identities")
                    payload, probe = decoded, "received"
            except (ValueError, RecursionError):
                pass
    runtime = obj(payload.get("runtime"))
    components = obj(runtime.get("components"))
    build = obj(payload.get("build", payload))
    admin_sha = sha(build.get("admin_console_git_sha"))
    observed = sha(build.get("git_sha"))
    expected = sha(expected)
    blockers = runtime.get("blockers")
    return {
        "schema": "production_deploy_diagnostic_v1",
        "phase": phase if phase in PHASES else "unknown",
        "probe": probe,
        "expected_sha": expected,
        "observed_sha": observed,
        "sha_match": expected == observed if expected and observed else None,
        "admin_console_sha_match": expected == admin_sha if expected and admin_sha else None,
        "artifact_sha256_match": checksum_match(build.get("artifact_sha256"), expected_artifact),
        "admin_console_sha256_match": checksum_match(build.get("admin_console_sha256"), expected_admin),
        "health": status(payload.get("status")),
        "runtime": status(runtime.get("status")),
        "required_blockers_present": bool(blockers) if isinstance(blockers, list) else None,
        "failure_groups": failure_groups(runtime.get("failures")),
        "dispatcher": component_status(components, "agent_task_dispatcher"),
        "scheduler": component_status(components, "employee_scheduler"),
        "database": "not_observed",
        "redis": "not_observed",
        "model_settlement": "not_observed",
        "sse": "not_observed",
        "detailed_logs": "not_collected",
    }


def main():
    expected, phase, *checksums = sys.argv[1:]
    raw = sys.stdin.buffer.read(MAX_PAYLOAD + 1)
    print("[production-diagnostic] " + json.dumps(receipt(raw, expected, phase, *checksums), sort_keys=True))


if __name__ == "__main__":
    main()
