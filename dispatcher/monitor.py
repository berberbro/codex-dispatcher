"""Optional, local-only monitoring snapshot. Never a task input."""
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import time

from . import protocol as p
from .worker import git

MAX_FEED = 1024 * 1024
TAIL = 64 * 1024
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def open_dir(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("monitor path must be absolute")
    fd = os.open("/", DIR)
    try:
        for part in path.parts[1:]:
            nxt = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def monitor_directory(path):
    fd = open_dir(path)
    s = os.fstat(fd)
    if s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700:
        os.close(fd)
        raise ValueError("monitor directory must be owned by dispatcher with mode 0700")
    return fd


def clipped(value, limit=500):
    if not isinstance(value, str):
        return ""
    return "".join(c if c.isprintable() or c in "\n\t" else " " for c in value[:limit])


def activity(folder, turn, details):
    if not turn:
        return []
    try:
        d = open_dir(folder)
        try:
            fd = os.open(f"turn-{turn}.jsonl", FILE, dir_fd=d)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    return []
                offset = max(0, st.st_size - TAIL)
                os.lseek(fd, offset, os.SEEK_SET)
                raw = os.read(fd, TAIL)
            finally:
                os.close(fd)
        finally:
            os.close(d)
    except (OSError, ValueError):
        return []
    lines = raw.splitlines()
    if offset:
        lines = lines[1:]
    rows = []
    for line in lines:
        try:
            e = json.loads(line)
            kind = e.get("type")
            if kind in ("thread.started", "turn.started", "turn.completed", "turn.failed", "error"):
                rows.append({"event": kind})
            elif kind in ("item.started", "item.completed", "item.updated"):
                item = e.get("item", {})
                item_kind = item.get("type")
                if item_kind not in ("agent_message", "command_execution", "file_change", "mcp_tool_call", "web_search", "todo_list"):
                    continue
                row = {"event": kind, "kind": item_kind}
                if item.get("status") in ("in_progress", "completed", "failed", "declined"):
                    row["status"] = item["status"]
                if type(item.get("exit_code")) is int:
                    row["exit_code"] = item["exit_code"]
                if details and item_kind in ("agent_message", "command_execution"):
                    row["text"] = clipped(item.get("text" if item_kind == "agent_message" else "command"))
                rows.append(row)
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue
    return rows[-12:]


def output_files(folder, cap):
    try:
        d = open_dir(folder/"repo"/".dispatcher-outputs")
        try:
            result = []
            for name in sorted(os.listdir(d))[:100]:
                if not p.match(p.NAME, name):
                    continue
                try:
                    s = os.stat(name, dir_fd=d, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_size <= cap:
                    result.append({"name":name, "bytes":s.st_size})
            return result
        finally:
            os.close(d)
    except (OSError, ValueError):
        return []


def checkout_summary(cfg, folder, base):
    # Only after verified worker cleanup; use the same restricted git helper.
    try:
        place = folder/"repo"
        fd = open_dir(place)
        os.close(fd)
        files = git(cfg, place, "status", "--porcelain", "--untracked-files=normal", timeout=10)
        stat_text = git(cfg, place, "diff", "--no-ext-diff", "--no-textconv", "--stat",
                        base, "--", timeout=10) if p.match(r"[a-f0-9]{40}", base) else ""
        return {"files":clipped(files, 4000), "stat":clipped(stat_text, 4000)}
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return {}


def snapshot(cfg, broker, online=True):
    jobs=[]
    ordered=sorted(broker.jobs.values(), key=lambda j:(j["number"] not in (broker.active,), -j["number"]))
    for j in ordered[:12]:
        number=j["number"]
        folder=broker.folder(j)
        ops=[]
        for op in list(j.get("exports", {}).values())[-20:]:
            if op.get("kind") not in ("artifact-info", "export") or op.get("root") != "output":
                continue
            entry={k:op.get(k) for k in ("name","kind","phase")}
            if op.get("info"):
                entry["info"]={k:op["info"].get(k) for k in ("sha256","bytes")}
            if op.get("reference"):
                entry["reference"]={k:op["reference"].get(k) for k in ("run","artifact","sha256")}
            ops.append(entry)
        jobs.append({
            "number":number,"repo":j["task"]["repo"],"ticket":j["task"]["ticket"],
            "branch":j["branch"],"phase":j["phase"],"turn":j["turn"],
            "commit":j.get("commit"),"base":j.get("base"),"dirty":j.get("dirty"),
            "session_available":bool(j.get("session")),"cleanup_unverified":bool(j.get("cleanup_unverified")),
            "started_at":j.get("monitor_started_at"),"finished_at":j.get("monitor_finished_at"),
            "tests":{k:v for k,v in j.get("tests",{}).items()
                     if k in cfg["targets"][j["task"]["repo"]]["tests"] and v in ("passed","failed","not_run")},
            "activity":activity(folder,j["turn"],cfg.get("monitor_details",False)),
            "changes":j.get("monitor_changes",{}),
            "artifacts":output_files(folder,cfg["artifact_max_bytes"]) if cfg.get("enable_exports") else [],
            "transfers":ops,
        })
    return {"version":1,"queue":cfg["queue_repo"],"queue_id":cfg["queue_repo_id"],
            "updated_at":time.time(),"online":online,"active":broker.active,
            "exports_enabled":cfg.get("enable_exports",False),"details":cfg.get("monitor_details",False),
            "jobs":jobs}


def publish(cfg, broker, online=True):
    if not cfg.get("monitor_dir"):
        return
    data=json.dumps(snapshot(cfg,broker,online),ensure_ascii=False).encode("utf-8",errors="replace")
    if len(data)>MAX_FEED:
        raise ValueError("monitor snapshot exceeds size cap")
    d=monitor_directory(Path(cfg["monitor_dir"]))
    name=".feed-"+secrets.token_hex(12)
    try:
        fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=d)
        with os.fdopen(fd,"wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name,"dashboard.json",src_dir_fd=d,dst_dir_fd=d)
    finally:
        try:
            os.unlink(name,dir_fd=d)
        except FileNotFoundError:
            pass
        os.close(d)


def read_feed(path, queue, queue_id):
    d=open_dir(path)
    try:
        if stat.S_IMODE(os.fstat(d).st_mode)!=0o700:
            raise ValueError("monitor directory mode mismatch")
        fd=os.open("dashboard.json",FILE,dir_fd=d)
        with os.fdopen(fd,"rb") as f:
            s=os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.fstat(d).st_uid or stat.S_IMODE(s.st_mode)!=0o600 or s.st_size>MAX_FEED:
                raise ValueError("invalid monitor file")
            raw=f.read(MAX_FEED+1)
    finally:
        os.close(d)
    if len(raw)>MAX_FEED:
        raise ValueError("monitor file too large")
    v=json.loads(raw)
    if v.get("version")!=1 or v.get("queue")!=queue or v.get("queue_id")!=queue_id:
        raise ValueError("monitor feed identity mismatch")
    if not isinstance(v.get("jobs"),list) or len(v["jobs"])>30:
        raise ValueError("invalid monitor jobs")
    return v
