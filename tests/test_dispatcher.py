import hashlib
import json
import os
from pathlib import Path
import stat
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from dispatcher import artifacts as a, protocol as p, worker as w
from dispatcher.github import GitHub, HubError
from dispatcher.service import Broker, State, start

TARGET = "example-owner/engine"
UUID = "8ccb5c34-94b2-4b32-b6af-abf5a6da05c2"
CFG = {"authorized_user_ids":[7], "queue_repo":"example-owner/private-queue",
       "queue_repo_id":91, "queue_branch":"main","reporter_user_id":8,
       "targets":{TARGET:{"id":92,"tests":{"unit":"python -m unittest"}, "base":"main"}},
       "artifact_max_bytes":4096, "task_timeout_seconds":30, "git_bin":"/usr/bin/git",
       "worker_path":"/usr/bin:/bin","codex_home":"/tmp/fake-codex"}


def issue(n=1, uid=7, **other):
    initial = dict(number=n, state="open", labels=[{"name":p.LABEL}],
                   user={"id":uid,"type":"User"},
                   body=p.PREFIX+json.dumps(dict(repo=TARGET,ticket="C001",prompt="Do task.")))
    return dict(initial, **other)


def comment(i, b, uid=7):
    return dict(id=i, body=b, user={"id":uid,"type":"User"},
                created_at="2026-01-01T00:00:00Z",updated_at="2026-01-01T00:00:00Z")


class FakeGH:
    queue = CFG["queue_repo"]
    def __init__(self):
        self.feed = [issue()]
        self.notes = {1:[]}
        self.posts = []
        self.deny = False
    def private(self, *args):
        if self.deny:
            raise HubError("public")
        return {"default_branch":"main"}
    def issues(self):
        return iter(self.feed)
    def comments(self, n):
        return iter(self.notes.setdefault(n, [])[:])
    def post(self, n, b):
        self.posts.append(b)
        self.notes.setdefault(n, []).append(comment(1000+len(self.posts),b,8))
    def pr(self, *args):
        return None


class Protocol(unittest.TestCase):
    def test_issue_gate(self):
        self.assertIsNotNone(p.task(issue(), CFG))
        for x in (issue(uid=8), issue(pull_request={}), issue(state="closed"),
                  issue(labels=[]), issue(user={"type":"Bot", "id":7}),
                  issue(body=p.PREFIX+'{"repo":"other/repo","ticket":"C1","prompt":"abc"}'),
                  issue(body=p.PREFIX+'{"repo":"'+TARGET+'","ticket":"C1","prompt":"a","prompt":"b"}'),
                  issue(body=p.PREFIX+'{"repo":"'+TARGET+'","ticket":"C1","prompt":"a","args":[]}')):
            self.assertIsNone(p.task(x, CFG))

    def test_comment_gate(self):
        self.assertEqual(p.command(comment(1,"/followup\ncheck tests"),[7]),("followup","check tests"))
        self.assertIsNone(p.command(comment(1,"/cancel",uid=99),[7]))
        self.assertIsNone(p.command(dict(comment(1,"/cancel"),updated_at="changed"),[7]))
        self.assertIsNone(p.command(comment(1,"quote: /cancel"),[7]))
        self.assertIsNone(p.command(comment(1,"/publish"),[7]))


class Queue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.state = State(self.folder,91)
        self.hub = FakeGH()
        self.broker = Broker(CFG,self.hub,self.state,1)

    def wait(self):
        self.broker.thread.join(3)
        self.assertFalse(self.broker.thread.is_alive())
        self.broker.finish()

    def test_serial_and_resume(self):
        self.hub.feed += [issue(2)]
        calls = []
        def fake(cfg, hub, j, folder, cancelled, fd):
            calls.append((j["number"],j.get("session"),j.get("feedback")))
            return dict(phase="completed",session=UUID)
        with patch("dispatcher.service.run", fake):
            self.broker.tick()
            self.assertEqual(self.broker.active,1)
            self.broker.launch()
            self.wait()
            self.hub.notes[1] += [comment(3,"/followup\nRecheck"), comment(4,"/retry",88)]
            self.broker.tick()
            self.wait()
            self.broker.tick()
            self.wait()
        self.assertEqual(calls,[(1,None,None),(1,UUID,"Recheck"),(2,None,None)])
        self.broker.commands()
        self.assertEqual(self.broker.jobs["1"]["pending"],[])

    def test_cancel_before_start_and_public_denial(self):
        self.hub.notes[1].append(comment(5,"/cancel"))
        with patch("dispatcher.service.run") as model:
            self.broker.tick()
            self.assertIsNone(self.broker.active)
            self.assertEqual(self.broker.jobs["1"]["phase"],"cancelled")
            self.hub.deny = True
            with self.assertRaises(HubError):
                self.broker.tick()
            model.assert_not_called()

    def test_crash_recovers_session_without_automatic_execution(self):
        self.broker.discover()
        j = self.broker.jobs["1"]
        j.update(phase="running",turn=1)
        self.state.save()
        folder = self.broker.folder(j)
        folder.mkdir()
        (folder/"turn-1.jsonl").write_text(json.dumps({"type":"thread.started","thread_id":UUID}))
        reopened = State(self.folder,91)
        b = Broker(CFG,self.hub,reopened,1)
        b.recover()
        with patch("dispatcher.service.run") as model:
            b.tick()
            model.assert_not_called()
        self.assertEqual(b.jobs["1"]["phase"],"interrupted")
        self.assertEqual(b.jobs["1"]["session"],UUID)

    def test_unverified_cleanup_blocks_work_across_restart(self):
        self.hub.feed += [issue(2)]
        with patch("dispatcher.service.run",return_value=dict(phase="interrupted",cleanup_unverified=12345)):
            self.broker.tick()
            self.wait()
        self.assertEqual(self.broker.jobs["1"]["cleanup_unverified"],12345)
        reopened=State(self.folder,91)
        b=Broker(CFG,self.hub,reopened,1)
        b.recover()
        self.hub.notes[1].append(comment(7,"/retry"))
        with patch("dispatcher.service.run") as run, patch("dispatcher.service.perform") as export:
            b.tick()
            b.jobs["2"]["exports"]={"99":dict(phase="queued")}
            b.launch_export()
            run.assert_not_called()
            export.assert_not_called()
        self.assertIsNone(b.active)
        self.assertIsNone(b.export_active)

    def test_outbox_handles_lost_ack(self):
        self.broker.discover()
        with patch.object(self.hub,"post",side_effect=lambda n,b: (
                         self.hub.notes[n].append(comment(1100,b,8)), (_ for _ in ()).throw(HubError()))):
            with self.assertRaises(HubError):
                self.state.flush(self.hub,8)
        State(self.folder,91).flush(self.hub,8)
        self.assertEqual(len(self.hub.notes[1]),1)


class Startup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script = self.root/"codex"
        self.cfg = dict(CFG,codex_bin=str(self.script),gh_bin=sys.executable,
                        poll_seconds=5)
        self.hub = FakeGH()
        self.hub.feed = []
        self.hub.env = {"GH_TOKEN": "synthetic-test-token"}
        self.hub.api = lambda path: {"id": CFG["reporter_user_id"]}
        for sig in (signal.SIGINT,signal.SIGTERM):
            self.addCleanup(signal.signal,sig,signal.getsignal(sig))

    def login_script(self, status):
        self.script.write_text(f"#!{sys.executable}\nimport os, sys\n"
                               "assert sys.argv[1:] == ['login', 'status']\n"
                               "assert 'GH_TOKEN' not in os.environ\n"
                               f"print({status!r})\n")
        self.script.chmod(0o700)

    def test_start_idle_poll_and_clean_stop(self):
        self.login_script("Logged in using ChatGPT")
        polls = []
        def issues():
            polls.append(True)
            (self.root/"stop").touch()
            return iter([])
        self.hub.issues = issues
        with patch.dict(os.environ,{"GH_TOKEN":"synthetic-test-token"}), patch(
                "dispatcher.service.run") as turn:
            start(self.cfg,self.hub,self.root)
            turn.assert_not_called()
        self.assertEqual(polls,[True])
        self.assertFalse((self.root/"stop").exists())
        self.assertEqual(State(self.root,91).data["jobs"],{})

    def test_start_rejects_non_chatgpt_login(self):
        self.login_script("Logged in using API key")
        with patch("dispatcher.service.Broker") as broker:
            with self.assertRaisesRegex(RuntimeError,"sign into Codex with ChatGPT"):
                start(self.cfg,self.hub,self.root)
            broker.assert_not_called()


class Artifact(unittest.TestCase):
    def test_members_digest_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            z, target = root/"x.zip", root/"item"
            good = hashlib.sha256(b"ZIP or model payload").hexdigest()
            for name, data, expected, mode in [
                ("../payload.bin", b"ZIP or model payload",good,0),
                ("payload.bin",b"bad",good,0),
                ("payload.bin",b"ZIP or model payload",good,stat.S_IFLNK),
                ("payload.bin",b"a"*42,good,0),
            ]:
                with zipfile.ZipFile(z,"w") as f:
                    item=zipfile.ZipInfo(name); item.external_attr=mode << 16
                    f.writestr(item,data)
                with self.assertRaises(ValueError):
                    a.unpack(z,target,expected,32)
                self.assertFalse(target.exists())
            with zipfile.ZipFile(z,"w") as f:
                f.writestr("payload.bin",b"ZIP or model payload")
            a.unpack(z,target,good,32)
            self.assertEqual(a.digest(target),good)
            with self.assertRaises(ValueError):
                a.unpack(z,target,good,32)

    def test_only_successful_pinned_workflow(self):
        info = dict(event="workflow_dispatch",head_branch="main",path=".github/workflows/dispatcher-artifact.yml",
                    head_repository={"id":91},status="completed",conclusion="success")
        self.assertTrue(a.trusted_run(info,"main",91))
        for x in (dict(event="pull_request"),dict(conclusion="failure"),
                  dict(head_repository={"id":92}),dict(path=".github/workflows/other.yml")):
            self.assertFalse(a.trusted_run(dict(info,**x),"main",91))

    def test_public_or_renamed_queue_refused(self):
        gh = GitHub("/usr/bin/gh",CFG["queue_repo"])
        with patch.object(gh,"api",return_value={"private":False,"id":91,"visibility":"public"}):
            with self.assertRaises(HubError):
                gh.private(gh.queue,91)


class Worker(unittest.TestCase):
    def test_credentials_and_safe_args(self):
        with patch.dict(os.environ,{"GH_TOKEN":"SECRET","OPENAI_API_KEY":"SECRET","SSH_AUTH_SOCK":"SECRET"}):
            self.assertFalse(set(w.codex_env(CFG)) & {"GH_TOKEN","OPENAI_API_KEY","SSH_AUTH_SOCK"})
        cfg=dict(CFG,codex_bin="/opt/homebrew/bin/codex")
        self.assertIn(UUID,w.argv(cfg,UUID))
        self.assertNotIn("--last",w.argv(cfg,UUID))
        self.assertIn('approval_policy="never"',w.argv(cfg,UUID))
        self.assertIn('sandbox_mode="workspace-write"',w.argv(cfg))

    def test_subprocess_session_and_filtered_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            script=folder/"codex"
            events=[{"type":"thread.started","thread_id":UUID},
                    {"type":"item.completed","item":{"type":"agent_message",
                     "text":json.dumps({"tests":{"unit":"passed","untrusted":"secret"}})}},
                    {"type":"turn.completed"}]
            script.write_text(f'#!{sys.executable}\nimport sys\nsys.stdin.buffer.read()\n' +
                               ''.join(f'print({json.dumps(x)!r})\n' for x in events))
            script.chmod(0o700)
            task=dict(task=p.task(issue(),CFG),turn=1,branch="dispatch/1-c001")
            with patch("dispatcher.worker.prepare",return_value=folder), patch(
                    "dispatcher.worker.git",side_effect=[task["branch"],"a"*40,""]):
                with (folder/"lock").open("wb") as lock:
                    result=w.run(dict(CFG,codex_bin=str(script)),None,task,folder,
                                 threading.Event(),lock.fileno())
            self.assertEqual(result,dict(session=UUID,phase="completed",tests={"unit":"passed"},
                                         commit="a"*40,dirty=False))

    def test_real_process_cancel(self):
        for unverified in (False, True):
            with self.subTest(unverified=unverified), tempfile.TemporaryDirectory() as d:
                folder=Path(d)
                script=folder/"codex"
                script.write_text(f"#!{sys.executable}\nimport os, subprocess, sys, time\n"
                                  "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                                  "print(f'started {os.getpid()} {child.pid}',flush=True)\n"
                                  "time.sleep(60)\n")
                script.chmod(0o700)
                task=dict(task=p.task(issue(),CFG),turn=1,branch="dispatch/1-c001")
                flag=threading.Event()
                ready=threading.Event()
                log=folder/"turn-1.jsonl"
                def cancel_when_started():
                    deadline=time.monotonic()+15
                    while time.monotonic()<deadline:
                        if log.exists() and "started " in log.read_text():
                            ready.set()
                            break
                        time.sleep(.05)
                    flag.set()
                watcher=threading.Thread(target=cancel_when_started,daemon=True)
                watcher.start()
                real_killpg=os.killpg
                def darwin_killpg(pgid, sig):
                    if sig == 0:
                        raise PermissionError("Darwin signal-zero probe")
                    return real_killpg(pgid,sig)
                real_terminate=w.terminate
                def cleanup(proc):
                    real_terminate(proc)
                    if unverified:
                        raise w.CleanupUnverified("simulated uncertainty")
                try:
                    with patch("dispatcher.worker.prepare",return_value=folder), patch(
                            "dispatcher.worker.git",side_effect=[task["branch"],"a"*40,""]), patch(
                            "dispatcher.worker.os.killpg",side_effect=darwin_killpg), patch(
                            "dispatcher.worker.terminate",side_effect=cleanup):
                        with (folder/"lock").open("wb") as lock:
                            result=w.run(dict(CFG,codex_bin=str(script)),None,task,folder,
                                         flag,lock.fileno())
                finally:
                    watcher.join(16)
                self.assertTrue(ready.is_set(),"worker did not emit startup evidence")
                _, leader, child=log.read_text().split()
                self.assertFalse(w.group_has_live_members(int(leader)))
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(leader),0)
                self.assertEqual(result["phase"],"interrupted" if unverified else "cancelled")
                self.assertEqual(result.get("cleanup_unverified"),int(leader) if unverified else None)

    def test_terminate_escalates_stubborn_group(self):
        with tempfile.TemporaryDirectory() as d:
            ready=Path(d)/"ready"
            proc=subprocess.Popen([sys.executable,"-c",
                "import signal, time, pathlib, sys; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "pathlib.Path(sys.argv[1]).touch(); time.sleep(60)", str(ready)],
                start_new_session=True)
            try:
                deadline=time.monotonic()+15
                while not ready.exists() and time.monotonic()<deadline:
                    time.sleep(.05)
                self.assertTrue(ready.exists())
                w.terminate(proc)
                self.assertEqual(proc.returncode,-signal.SIGKILL)
                self.assertFalse(w.group_has_live_members(proc.pid))
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid,signal.SIGKILL)
                proc.wait(timeout=5)

    def test_live_group_permission_error_is_not_success(self):
        with tempfile.TemporaryDirectory() as d:
            proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"],
                                  start_new_session=True)
            try:
                with patch("dispatcher.worker.os.killpg",side_effect=PermissionError), patch.object(
                        proc,"wait",side_effect=subprocess.TimeoutExpired(proc.args,5)):
                    with self.assertRaises(w.CleanupUnverified):
                        w.terminate(proc)
            finally:
                os.killpg(proc.pid,signal.SIGKILL)
                proc.wait(timeout=5)



if __name__ == "__main__":
    unittest.main()
