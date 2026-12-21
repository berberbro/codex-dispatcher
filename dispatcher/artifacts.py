"""Opaque payloads via private Actions artifacts; never expand the payload itself."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile

from .github import HubError
from .protocol import match, ref

WORKFLOW = "dispatcher-artifact.yml"
TAG = "dispatcher-transport"
HARD_CAP = 1024**3


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def unpack(archive, dest, expected, cap):
    try:
        with zipfile.ZipFile(archive) as z:
            entries = z.infolist()
            if len(entries) != 1:
                raise ValueError("expected exactly one payload")
            entry = entries[0]
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (entry.filename != "payload.bin" or entry.is_dir()
                    or mode not in (0, stat.S_IFREG) or entry.file_size > cap):
                raise ValueError("invalid artifact member")
            hasher, total = hashlib.sha256(), 0
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
                staged = Path(tmp.name)
                try:
                    with z.open(entry) as source:
                        while chunk := source.read(1024*1024):
                            total += len(chunk)
                            if total > cap:
                                raise ValueError("artifact exceeds byte cap")
                            hasher.update(chunk)
                            tmp.write(chunk)
                    if total != entry.file_size or hasher.hexdigest() != expected:
                        raise ValueError("payload digest mismatch")
                    tmp.flush()
                    # Atomically publish without overwriting a local file.
                    os.link(staged, dest)
                finally:
                    staged.unlink(missing_ok=True)
    except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError):
        raise ValueError("invalid or unwritable artifact archive") from None


def trusted_run(run, branch, repo_id):
    return (run.get("event") == "workflow_dispatch" and run.get("head_branch") == branch
            and run.get("path") in (f".github/workflows/{WORKFLOW}",
                                    f".github/workflows/{WORKFLOW}@refs/heads/{branch}")
            and (run.get("head_repository") or {}).get("id") == repo_id
            and run.get("status") == "completed" and run.get("conclusion") == "success")


def _download(hub, artifact_id, archive, limit):
    cmd = [hub.exe, "api", "--hostname", "github.com",
           f"repos/{hub.queue}/actions/artifacts/{artifact_id}/zip"]
    with archive.open("wb") as out, subprocess.Popen(
            cmd, env=hub.env, stdout=out, stderr=subprocess.DEVNULL) as p:
        end = time.monotonic() + 600
        try:
            while p.poll() is None:
                if archive.stat().st_size > limit or time.monotonic() > end:
                    raise HubError("artifact download exceeded size or time limit")
                time.sleep(.1)
            if p.returncode or archive.stat().st_size > limit:
                raise HubError("artifact download failed")
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()


def receive(hub, cfg, reference, dest):
    r = ref(reference)
    cap = cfg["artifact_max_bytes"]
    hub.private(hub.queue, cfg["queue_repo_id"])
    run = hub.api(f"repos/{hub.queue}/actions/runs/{r['run']}")
    if not trusted_run(run, cfg["queue_branch"], cfg["queue_repo_id"]):
        raise HubError("artifact run did not pass the private relay checks")
    found = hub.api(f"repos/{hub.queue}/actions/runs/{r['run']}/artifacts?per_page=100")
    arts = [a for a in found.get("artifacts", []) if a.get("name") == r["artifact"]]
    if (len(arts) != 1 or arts[0].get("expired") is not False
            or type(arts[0].get("id")) is not int or arts[0]["id"] <= 0
            or type(arts[0].get("size_in_bytes")) is not int
            or not 0 < arts[0]["size_in_bytes"] <= cap + 10*1024**2):
        raise HubError("artifact missing, expired, ambiguous, or too large")
    with tempfile.TemporaryDirectory(dir=dest.parent) as d:
        archive = Path(d) / "archive.zip"
        _download(hub, arts[0]["id"], archive, cap + 10*1024**2)
        if arts[0].get("digest") and "sha256:" + digest(archive) != arts[0]["digest"]:
            raise HubError("GitHub archive digest mismatch")
        unpack(archive, dest, r["sha256"], cap)
    return dest


def send(hub, cfg, path, resume=None):
    """Explicit operator action; upload staging asset, relay, verify, and clean up."""
    hub.private(hub.queue, cfg["queue_repo_id"])
    release = hub.api(f"repos/{hub.queue}/releases/tags/{TAG}")
    if release.get("prerelease") is not True or release.get("draft") is not False:
        raise HubError("create the private prerelease staging slot first")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > cfg["artifact_max_bytes"]:
        raise ValueError("choose one regular file within the configured byte cap")
    transfer = resume or uuid.uuid4().hex
    if not match(r"[a-f0-9]{32}", transfer):
        raise ValueError("invalid transfer id")
    filename = transfer + ".bin"
    artifact = "dispatch-" + transfer
    with tempfile.TemporaryDirectory() as d:
        staged = Path(d) / filename
        # Snapshot the bytes before hashing/uploading; the original can change later.
        with path.open("rb") as src, staged.open("wb") as dst:
            total = 0
            while chunk := src.read(1024*1024):
                total += len(chunk)
                if total > cfg["artifact_max_bytes"]:
                    raise ValueError("file exceeds byte cap")
                dst.write(chunk)
        sha = digest(staged)
        print(json.dumps({"transfer": transfer, "sha256": sha}), file=sys.stderr, flush=True)
        if resume:
            assets = [a for a in release.get("assets", []) if a.get("name") == filename]
            if len(assets) != 1 or assets[0].get("digest") != "sha256:" + sha:
                raise HubError("staged asset does not match; use a fresh transfer or inspect staging")
        else:
            hub.gh("release", "upload", TAG, str(staged), "-R", hub.queue, timeout=600)
    # No issue text, filenames or shell interpolation are sent to the relay.
    query = f"repos/{hub.queue}/actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch={cfg['queue_branch']}&per_page=100"
    def runs():
        return [r for r in hub.api(query).get("workflow_runs", [])
                if r.get("display_title") == artifact]
    existing = runs()
    hub.private(hub.queue, cfg["queue_repo_id"])
    if not existing or all(r.get("status") == "completed" and r.get("conclusion") != "success" for r in existing):
        hub.gh("workflow", "run", WORKFLOW, "-R", hub.queue, "--ref", cfg["queue_branch"],
               "-f", f"transfer={transfer}", "-f", f"sha256={sha}")
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        candidates = sorted(runs(), key=lambda r: r["id"], reverse=True)
        for r in candidates:
            if trusted_run(r, cfg["queue_branch"], cfg["queue_repo_id"]):
                reference = {"run": r["id"], "artifact": artifact, "sha256": sha}
                with tempfile.TemporaryDirectory() as d:
                    receive(hub, cfg, reference, Path(d)/"verified.bin")
                # Return reference even if cleanup needs manual attention.
                try:
                    hub.private(hub.queue, cfg["queue_repo_id"])
                    hub.gh("release", "delete-asset", TAG, filename, "-R", hub.queue, "--yes")
                except HubError:
                    print("Verified; manually delete the named staging asset.", file=sys.stderr)
                return reference
        if candidates and candidates[0].get("status") == "completed":
            raise HubError("relay failed; inspect Actions and retry with the saved transfer id")
        time.sleep(5)
    raise HubError("relay timed out; retry with the saved transfer id instead of reuploading")
