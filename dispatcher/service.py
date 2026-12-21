import copy
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import queue
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import protocol as p
from .artifacts import HARD_CAP
from .github import GitHub, HubError
from .exports import perform
from . import monitor
from .worker import codex_env, inspect_checkout, parse_events, run


def config(path):
    cfg = json.loads(path.read_text(), object_pairs_hook=p.unique)
    for k in ("queue_repo",):
        if not p.match(p.REPO, cfg.get(k)):
            raise ValueError(f"invalid {k}")
    if not p.positive(cfg["queue_repo_id"]):
        raise ValueError("invalid queue_repo_id")
    if not p.match(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", cfg["queue_branch"]):
        raise ValueError("invalid queue_branch")
    ids = cfg["authorized_user_ids"]
    if not isinstance(ids, list) or not ids or not all(p.positive(i) for i in ids):
        raise ValueError("at least one numeric authorized user id is required")
    if not p.positive(cfg["reporter_user_id"]):
        raise ValueError("invalid reporter_user_id")
    for k, upper, lower in [("poll_seconds", 300, 5), ("artifact_max_bytes", HARD_CAP, 1),
                            ("task_timeout_seconds", 21600, 30)]:
        if type(cfg[k]) is not int or not lower <= cfg[k] <= upper:
            raise ValueError(f"invalid {k}")
    for k in ("state_dir", "codex_home", "codex_bin", "gh_bin", "git_bin"):
        candidate = Path(cfg[k]).expanduser()
        if not candidate.is_absolute():
            raise ValueError(f"{k} must be an absolute path")
        cfg[k] = str(candidate.resolve())
    if not cfg["worker_path"] or not all(
            Path(x).is_absolute() for x in cfg["worker_path"].split(os.pathsep)):
        raise ValueError("worker_path requires absolute PATH entries")
    targets = cfg["targets"]
    if not isinstance(targets, dict) or not targets:
        raise ValueError("no targets configured")
    for repo, v in targets.items():
        if (not p.match(p.REPO, repo) or repo.casefold() == cfg["queue_repo"].casefold()
                or not p.positive(v["id"])
                or not p.match(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", v["base"])
                or not isinstance(v["tests"], dict)
                or not all(p.match(p.NAME, k) and isinstance(x, str) and 0 < len(x) < 1000
                           for k, x in v["tests"].items())):
            raise ValueError("invalid target configuration")
    for k in ("git_author_name", "git_author_email"):
        v = cfg[k]
        if not isinstance(v, str) or not 1 <= len(v) <= 160 or any(ord(c)<32 for c in v):
            raise ValueError(f"invalid {k}")
    root, home = Path(cfg["state_dir"]), Path(cfg["codex_home"])
    if root == home or root in home.parents or home in root.parents:
        raise ValueError("Codex home and dispatcher state must be separate")
    if cfg.get("monitor_dir"):
        directory = Path(cfg["monitor_dir"]).expanduser()
        if not directory.is_absolute() or any(
                directory == x or directory in x.parents or x in directory.parents for x in (root,home)):
            raise ValueError("monitor directory must be separate from private state and Codex home")
        cfg["monitor_dir"] = str(directory)
        fd = monitor.monitor_directory(directory)
        os.close(fd)
    cfg.setdefault("monitor_details", False)
    if type(cfg["monitor_details"]) is not bool:
        raise ValueError("monitor_details must be boolean")
    cfg.setdefault("enable_exports", False)
    if type(cfg["enable_exports"]) is not bool:
        raise ValueError("enable_exports must be boolean")
    if cfg.get("legacy_export_root"):
        legacy = Path(cfg["legacy_export_root"]).expanduser().resolve()
        if legacy == Path.home() or legacy in Path.home().parents or legacy == root or root in legacy.parents:
            raise ValueError("legacy root must be a dedicated staging folder")
        cfg["legacy_export_root"] = str(legacy)
    return cfg


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700:
        raise ValueError("state directory must be owned by this user with mode 0700")


class State:
    def __init__(self, root, identity):
        self.root, self.path = root, root / "state.json"
        self.data = (json.loads(self.path.read_text()) if self.path.exists()
                     else {"identity":identity,"jobs":{},"outbox":[]})
        if self.data["identity"] != identity:
            raise ValueError("state belongs to a different private queue")

    def save(self):
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
            name = tmp.name
            try:
                tmp.write(json.dumps(self.data, separators=(",", ":")).encode())
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(name, self.path)
                fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                Path(name).unlink(missing_ok=True)

    def emit(self, job, event, message):
        n = job["number"]
        marker = f"<!-- dispatcher:{n}:{event} -->"
        self.data["outbox"].append([n, marker, f"{marker}\n{message}"])

    def flush(self, hub, reporter_id):
        for n, marker, body in self.data["outbox"][:]:
            found = any(c.get("user", {}).get("id") == reporter_id
                        and (c.get("body") or "").splitlines()[:1] == [marker]
                        for c in hub.comments(n))
            if not found:
                hub.post(n, body)
            self.data["outbox"].pop(0)
            self.save()


class Broker:
    def __init__(self, cfg, hub, state, lock_fd):
        self.cfg, self.hub, self.state, self.fd = cfg, hub, state, lock_fd
        self.jobs = state.data["jobs"]
        self.active = None
        self.result = queue.Queue()
        self.cancel = threading.Event()
        self.thread = None
        self.open = set()
        self.export_active = None
        self.export_thread = None
        self.export_result = queue.Queue()
        self.export_cancel = threading.Event()

    def folder(self, j):
        return self.state.root / f"task-{j['number']}"

    @staticmethod
    def pause(j, restart=False):
        j["pending"].clear()
        j["requires_resume"] = True
        if restart:
            j["commands_after"] = datetime.now(timezone.utc).isoformat()

    @staticmethod
    def fresh(j, c):
        if "commands_after" not in j:
            return True
        try:
            seen_at = datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))
            return seen_at > datetime.fromisoformat(j["commands_after"])
        except (ValueError, KeyError, TypeError):
            return False

    def recover(self):
        for j in self.jobs.values():
            if j["phase"] in ("running", "interrupted", "cancelled", "failed") or j["pending"]:
                self.pause(j, restart=True)
            for op in j.get("exports",{}).values():
                if op["phase"] == "running":
                    op["phase"] = "interrupted"
                    self.state.emit(j, f"export-interrupted-{op['id']}",
                                    f"Transfer interrupted; use `/retry-export {op['id']}` to check the same transfer.")
            if j["phase"] == "running":
                log = self.folder(j) / f"turn-{j['turn']}.jsonl"
                session, _, _ = parse_events(log, [])
                if not j.get("session"):
                    j["session"] = session
                j["phase"] = "interrupted"
                self.state.emit(j, f"interrupted-{j['turn']}",
                                "Interrupted. The checkout is retained. Use `/resume` to continue the session or `/retry` for a new session.")
        self.state.save()

    def discover(self):
        open_issues = set()
        for issue in self.hub.issues():
            task = p.task(issue, self.cfg)
            if not task:
                continue
            n = issue["number"]
            open_issues.add(n)
            if str(n) not in self.jobs:
                branch = f"dispatch/{n}-{task['ticket'].lower()}"
                j = dict(number=n, task=task, branch=branch, phase="queued", turn=0,
                         session=None, seen=[], pending=[])
                self.jobs[str(n)] = j
                self.state.emit(j, "queued", f"Queued `{task['ticket']}` on `{branch}`.")
                self.state.save()
        self.open = open_issues

    def report(self, j, event):
        lines = [f"State: **{j['phase']}**. Branch: `{j['branch']}`."]
        if j.get("cleanup_unverified"):
            lines.append("Local process cleanup could not be verified. All new work is blocked until local operator recovery.")
        if j.get("base"):
            lines.append(f"Checkout base: `{j['base']}`.")
        if j.get("commit"):
            lines.append(f"Local HEAD: `{j['commit']}`" +
                         (" (checkout also has uncommitted changes)." if j.get("dirty") else "."))
        tests = j.get("tests", {})
        labels = self.cfg["targets"][j["task"]["repo"]]["tests"]
        if labels:
            values = ", ".join(f"`{k}`: {tests.get(k, 'not reported')}" for k in labels)
            lines.append("Codex-reported local tests (not CI): " + values + ".")
        if j.get("session"):
            lines.append("Session retained on this Mac. Use `/followup` or `/resume`.")
        if j.get("pr"):
            lines.append(f"Published PR at the reported HEAD: {j['pr']}")
        else:
            lines.append("No verified PR at this HEAD. Publication requires local operator review.")
        self.state.emit(j, event, "\n\n".join(lines))

    def commands(self):
        for j in self.jobs.values():
            if j["number"] not in self.open and self.active != j["number"]:
                continue
            for c in sorted(self.hub.comments(j["number"]), key=lambda c: c.get("id", 0)):
                event = p.command(c, self.cfg["authorized_user_ids"])
                if not event or c["id"] in j["seen"]:
                    continue
                cmd, feedback = event
                if cmd == "cancel":
                    self.pause(j)
                    for op in j.get("exports",{}).values():
                        if op["phase"] == "queued":
                            op["phase"] = "cancelled"
                    if self.export_active and self.export_active[0] == j["number"]:
                        self.export_cancel.set()
                    if self.active == j["number"]:
                        self.cancel.set()
                    elif j["phase"] not in ("cancelled", "completed", "failed", "interrupted"):
                        j["phase"] = "cancelled"
                    self.state.emit(j, f"cancel-{c['id']}", "Cancellation recorded; queued follow-ups cleared.")
                elif cmd == "status":
                    if self.active != j["number"] and (self.folder(j) / "repo").is_dir():
                        try:
                            j.update(inspect_checkout(self.cfg, self.folder(j)/"repo", j["branch"]))
                        except (RuntimeError, OSError):
                            j["commit"] = None
                    j["pr"] = (self.hub.pr(j["task"]["repo"], j["branch"], j["commit"],
                                               self.cfg["targets"][j["task"]["repo"]]["id"])
                               if j.get("commit") else None)
                    self.report(j, f"status-{c['id']}")
                elif cmd in ("export", "artifact-info", "retry-export", "candidate"):
                    self.accept_export(j,c,cmd,feedback)
                elif cmd in ("retry", "followup", "resume") and self.fresh(j,c):
                    in_flight = self.active == j["number"]
                    paused = j.get("requires_resume", False)
                    if cmd == "retry":
                        if not in_flight and not j["pending"] and (paused or j["phase"] in ("failed","interrupted","cancelled")):
                            j["pending"].append([cmd, ""])
                            j["requires_resume"] = False
                    elif cmd == "resume" and paused and not in_flight and j.get("session"):
                        j["pending"].append([cmd, feedback])
                        j["requires_resume"] = False
                    elif not paused and (j.get("session") or in_flight):
                        if cmd != "resume" or not any(x[0] in ("resume","retry") for x in j["pending"]):
                            j["pending"].append([cmd, feedback])
                    else:
                        self.state.emit(j, f"paused-{c['id']}",
                                        "No turn queued. When stopped, use a new `/resume` for a saved session or `/retry` for a fresh one.")
                j["seen"].append(c["id"])
                self.state.save()

    def accept_export(self, j, comment, cmd, data):
        cid = comment["id"]
        if not self.cfg.get("enable_exports") or j["number"] not in self.open:
            self.state.emit(j, f"export-disabled-{cid}", "Task export is not enabled.")
            return
        ops = j.setdefault("exports", {})
        if cmd == "retry-export":
            op = ops.get(str(data))
            if op and op["phase"] in ("failed","interrupted"):
                op["phase"] = "queued"
                op["reviewer"] = comment["user"]["id"]
            return
        if cmd == "candidate":
            if j["phase"] != "completed" or j.get("commit") != data or j.get("dirty") is not False:
                self.state.emit(j,f"candidate-refused-{cid}","Candidate must be the completed task's exact clean reported HEAD.")
                return
            ops[str(cid)]=dict(id=cid,kind=cmd,phase="queued",attempt=0,reviewer=comment["user"]["id"],
                              head=data,base=j.get("base"),branch=j["branch"],target=j["task"]["repo"])
            return
        root, name = data[:2]
        if root == "legacy" and not self.cfg.get("legacy_export_root"):
            self.state.emit(j, f"export-disabled-{cid}", "Legacy staging is not enabled.")
            return
        ops[str(cid)] = dict(id=cid,kind=cmd,root=root,name=name,phase="queued",attempt=0,
                            reviewer=comment["user"]["id"],sha256=data[2] if len(data)==3 else None)

    def launch_export(self):
        if (self.active is not None or self.export_active is not None
                or any(j.get("cleanup_unverified") for j in self.jobs.values())):
            return
        for j in self.jobs.values():
            if j["number"] not in self.open:
                continue
            for op in j.get("exports",{}).values():
                if op["phase"] != "queued":
                    continue
                if (not self.cfg.get("enable_exports") or op["reviewer"] not in self.cfg["authorized_user_ids"]):
                    op["phase"]="cancelled"
                    self.state.save()
                    continue
                staging = self.state.root/"exports"
                private_dir(staging)
                op["phase"] = "running"
                op["attempt"] += 1
                self.state.save()
                self.export_active = (j["number"],str(op["id"]))
                self.export_cancel.clear()
                args=(self.cfg,self.folder(j),j["number"],copy.deepcopy(op),staging,self.export_cancel)
                self.export_thread = threading.Thread(target=lambda: self.export_result.put(perform(*args)))
                self.export_thread.start()
                return

    def finish_export(self):
        if self.export_active is None:
            return
        try:
            result = self.export_result.get_nowait()
        except queue.Empty:
            return
        self.export_thread.join()
        n, cid = self.export_active
        j = self.jobs[str(n)]
        op = j["exports"][cid]
        op.update(result)
        if "publication_request" in result:
            message = ("Candidate prepared (no target write). Publisher workflow request: `"+
                       json.dumps(result["publication_request"],sort_keys=True)+"`.")
        elif "reference" in result:
            message = "Verified private Actions artifact: `"+json.dumps(result["reference"],sort_keys=True)+"`."
        elif "info" in result:
            i = result["info"]
            message = f"File digest: `{i['sha256']}` ({i['bytes']} bytes). No upload."
        else:
            message = f"Artifact request {cid}: {op['phase']}. Inspect staging/Actions before retrying."
        self.state.emit(j,f"export-{cid}-{op['attempt']}",message)
        self.state.save()
        self.export_active = self.export_thread = None

    def launch(self):
        if (self.active is not None or self.export_active is not None
                or any(j.get("cleanup_unverified") for j in self.jobs.values())):
            return
        for j in self.jobs.values():
            if (j["number"] in self.open and not j.get("requires_resume")
                    and (j["phase"] == "queued" or j["pending"])):
                if j["pending"]:
                    cmd, feedback = j["pending"].pop(0)
                    if cmd == "retry":
                        j["session"] = None
                    elif not j.get("session"):
                        self.state.emit(j, f"no-session-after-{j['turn']}-{len(j['pending'])}",
                                        "Follow-up not started: no Codex session was recorded. Use `/retry`.")
                        self.state.save()
                        continue
                    j["feedback"] = feedback or "Continue the authorized task and recheck acceptance."
                j["phase"] = "running"
                j["monitor_started_at"] = time.time()
                j.pop("monitor_finished_at", None)
                j.pop("monitor_changes", None)
                j["turn"] += 1
                j["tests"] = {}
                j["pr"] = None
                self.state.emit(j, f"running-{j['turn']}", f"Turn {j['turn']} started on the Mac.")
                self.state.save()  # Persist before starting any model work.
                self.cancel.clear()
                self.active = j["number"]
                args = (self.cfg, self.hub, copy.deepcopy(j), self.folder(j), self.cancel, self.fd)
                self.thread = threading.Thread(target=lambda: self.result.put(run(*args)), daemon=False)
                self.thread.start()
                break

    def finish(self):
        if self.active is None:
            return
        try:
            result = self.result.get_nowait()
        except queue.Empty:
            return
        self.thread.join()
        j = self.jobs[str(self.active)]
        j.update(result)
        j["monitor_finished_at"] = time.time()
        if self.cfg.get("monitor_dir") and not j.get("cleanup_unverified"):
            j["monitor_changes"] = monitor.checkout_summary(self.cfg,self.folder(j),j.get("base"))
        if result["phase"] != "completed":
            self.pause(j)
        self.report(j, f"result-{j['turn']}")
        self.state.save()
        self.active = self.thread = None

    def tick(self, allow_launch=True):
        meta = self.hub.private(self.cfg["queue_repo"], self.cfg["queue_repo_id"])
        if meta.get("default_branch") != self.cfg["queue_branch"]:
            raise HubError("queue default branch no longer matches its pin")
        self.state.flush(self.hub, self.cfg["reporter_user_id"])
        self.discover()
        self.commands()
        self.finish()
        self.finish_export()
        if allow_launch:
            self.launch_export()
            self.launch()
        self.state.flush(self.hub, self.cfg["reporter_user_id"])


def start(cfg, hub, root):
    stop = threading.Event()
    marker = root/"stop"
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (root/"lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("dispatcher or an interrupted worker already holds the lock") from None
        if not hub.env.get("GH_TOKEN"):
            raise HubError("supply a dedicated scoped GH_TOKEN for the broker")
        hub.private(cfg["queue_repo"], cfg["queue_repo_id"])
        if hub.api("user").get("id") != cfg["reporter_user_id"]:
            raise HubError("GitHub authentication does not match the configured reporter")
        if not all(os.access(cfg[key], os.X_OK) for key in ("codex_bin", "gh_bin", "git_bin")):
            raise ValueError("configured executable missing")
        status = subprocess.run([cfg["codex_bin"], "login", "status"], env=codex_env(cfg), capture_output=True, timeout=30)
        if status.returncode or b"using chatgpt" not in (status.stdout+status.stderr).lower():
            raise RuntimeError("sign into Codex with ChatGPT in the configured Codex home")
        marker.unlink(missing_ok=True)
        state = State(root, cfg["queue_repo_id"])
        broker = Broker(cfg, hub, state, lock.fileno())
        broker.recover()
        last_monitor = 0
        def update_monitor(online=True):
            nonlocal last_monitor
            if not cfg.get("monitor_dir"):
                return
            now = time.monotonic()
            if online and now-last_monitor < 2:
                return
            last_monitor = now
            try:
                monitor.publish(cfg,broker,online)
            except (OSError, ValueError, RuntimeError):
                print("Local monitoring snapshot unavailable.", file=sys.stderr)
        update_monitor()
        try:
            while not stop.is_set() and not marker.exists():
                try:
                    broker.tick(allow_launch=not stop.is_set() and not marker.exists())
                except HubError:
                    print("GitHub unavailable or private queue check failed; no new turn started.", file=sys.stderr)
                    broker.finish()
                    broker.finish_export()
                update_monitor()
                # Wake promptly after a terminal result or a local stop request.
                deadline = time.monotonic() + cfg["poll_seconds"]
                while time.monotonic() < deadline and not marker.exists() and not stop.wait(.25):
                    broker.finish()
                    broker.finish_export()
                    update_monitor()
        finally:
            broker.cancel.set()
            broker.export_cancel.set()
            for j in broker.jobs.values():
                if j["pending"] or j["phase"] == "running":
                    broker.pause(j, restart=True)
            broker.state.save()
            if broker.thread:
                broker.thread.join()
                broker.finish()
            if broker.export_thread:
                broker.export_thread.join()
                broker.finish_export()
            marker.unlink(missing_ok=True)
            update_monitor(online=False)
