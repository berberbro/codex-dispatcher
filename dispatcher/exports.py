"""Explicit opaque-file exports from fixed per-task roots, never arbitrary paths."""
import hashlib
import os
from pathlib import Path
import stat
import tempfile

from . import protocol as p
from .artifacts import send
from .github import GitHub, HubError


DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def source_root(cfg, folder, kind, number):
    if kind == "output":
        return folder / "repo" / ".dispatcher-outputs"
    if kind == "legacy" and cfg.get("legacy_export_root"):
        return Path(cfg["legacy_export_root"]) / f"task-{number}"
    raise ValueError("export root not enabled")


def snapshot(root, name, limit, dest=None):
    """Walk the fixed root with openat, without following any symlink."""
    if not root.is_absolute() or ".." in root.parts or not p.match(p.NAME, name):
        raise ValueError("invalid export source")
    d = os.open("/", DIR)
    try:
        for part in root.parts[1:]:
            n = os.open(part, DIR, dir_fd=d)
            os.close(d)
            d = n
        fd = os.open(name, FILE, dir_fd=d)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
                raise ValueError("export must be one regular, unlinked file within size cap")
            h, size = hashlib.sha256(), 0
            while data := os.read(fd, 1024*1024):
                size += len(data)
                if size > limit:
                    raise ValueError("export exceeds size cap")
                h.update(data)
                if dest:
                    dest.write(data)
            after = os.fstat(fd)
            if (size != before.st_size or after.st_size != size
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ctime_ns != after.st_ctime_ns or after.st_nlink != 1):
                raise ValueError("export source changed during read")
            return {"sha256": h.hexdigest(), "bytes": size}
        finally:
            os.close(fd)
    finally:
        os.close(d)


def relay_client(cfg):
    # The optional write credential is scoped to the separate private queue;
    # the target checkout/reporter client never uses it.
    token = os.environ.get("DISPATCHER_RELAY_TOKEN")
    if not token:
        raise HubError("optional queue-only relay credential unavailable")
    client = GitHub(cfg["gh_bin"], cfg["queue_repo"])
    client.env["GH_TOKEN"] = token
    return client


def transfer_id(repo_id, issue, comment):
    return hashlib.sha256(f"export-v1:{repo_id}:{issue}:{comment}".encode()).hexdigest()[:32]


def perform(cfg, folder, number, op, staging, cancel):
    try:
        if cancel.is_set():
            return {"phase":"cancelled"}
        if op["kind"] == "candidate":
            from .candidate import candidate
            return candidate(cfg,folder,number,op,staging,cancel)
        root = source_root(cfg, folder, op["root"], number)
        cap = cfg["artifact_max_bytes"]
        if op["kind"] == "artifact-info":
            return {"phase": "completed", "info": snapshot(root, op["name"], cap)}
        key = transfer_id(cfg["queue_repo_id"],number,op["id"])
        path = staging / f"{key}.bin"
        # Re-open staging with the same no-follow/one-link checks on retry.
        try:
            info = snapshot(staging, path.name, cap)
        except FileNotFoundError:
            with tempfile.NamedTemporaryFile(dir=staging, delete=False) as tmp:
                temp = Path(tmp.name)
                try:
                    info = snapshot(root, op["name"], cap, tmp)
                    if info["sha256"] != op["sha256"]:
                        return {"phase":"rejected"}
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
        if info["sha256"] != op["sha256"]:
            return {"phase":"rejected"}
        ref = send(relay_client(cfg), cfg, path, stable=key, expected_sha=op["sha256"], cancel=cancel)
        return {"phase":"completed","reference":ref}
    except HubError:
        return {"phase":"interrupted" if cancel.is_set() else "failed"}
    except (OSError, ValueError):
        return {"phase":"rejected"}
