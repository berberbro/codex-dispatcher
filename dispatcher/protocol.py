"""Strict parsing of the small issue protocol; no issue text becomes an argv."""
import json
import re

REPO = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
SHA = r"[a-f0-9]{64}"
TICKET = r"[A-Z][A-Z0-9-]{0,31}"
PREFIX = "dispatch-v1\n"
LABEL = "codex-dispatch"
MAX_BODY = 16_384


def positive(value):
    return type(value) is int and value > 0


def match(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def authorized(user, ids):
    return (isinstance(user, dict) and user.get("type") == "User"
            and positive(user.get("id")) and user["id"] in ids)


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return dict(pairs)


def ref(value):
    if not isinstance(value, dict) or set(value) != {"run", "artifact", "sha256"}:
        raise ValueError("artifact reference fields")
    if not positive(value["run"]) or not match(NAME, value["artifact"]) or not match(SHA, value["sha256"]):
        raise ValueError("artifact reference values")
    return value


def task(issue, cfg):
    if (not isinstance(issue, dict) or "pull_request" in issue
            or issue.get("state") != "open" or not positive(issue.get("number"))
            or not authorized(issue.get("user"), cfg["authorized_user_ids"])
            or LABEL not in [label.get("name") for label in issue.get("labels", [])]):
        return None
    body = issue.get("body")
    if not isinstance(body, str) or not body.startswith(PREFIX) or len(body) > MAX_BODY:
        return None
    try:
        v = json.loads(body[len(PREFIX):], object_pairs_hook=unique)
        if not isinstance(v, dict) or set(v) - {"repo", "ticket", "prompt", "artifacts"}:
            return None
        if v["repo"] not in cfg["targets"] or not match(TICKET, v["ticket"]):
            return None
        if not isinstance(v["prompt"], str) or not v["prompt"].strip() or chr(0) in v["prompt"]:
            return None
        arts = v.get("artifacts", [])
        if not isinstance(arts, list) or len(arts) > 8:
            return None
        v["artifacts"] = [ref(x) for x in arts]
        return v
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def command(comment, ids):
    if (not authorized(comment.get("user"), ids) or not positive(comment.get("id"))
            or comment.get("updated_at") != comment.get("created_at")):
        return None
    b = comment.get("body")
    if not isinstance(b, str) or len(b) > MAX_BODY or chr(0) in b:
        return None
    if b in ("/cancel", "/resume", "/retry", "/status"):
        return b[1:], ""
    m = re.fullmatch(r"/artifact-info (output|legacy) ("+NAME+r")", b)
    if m:
        return "artifact-info", m.groups()
    m = re.fullmatch(r"/export (output|legacy) ("+NAME+r") ("+SHA+r")", b)
    if m:
        return "export", m.groups()
    m = re.fullmatch(r"/candidate ([a-f0-9]{40})", b)
    if m:
        return "candidate", m[1]
    m = re.fullmatch(r"/retry-export ([1-9][0-9]{0,18})", b)
    if m:
        return "retry-export", int(m[1])
    if b.startswith("/followup\n") and b[10:].strip():
        return "followup", b[10:]
    return None
