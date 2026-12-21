"""Regression checks for independent engineering review; no live writes/models."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from dispatcher import artifacts as a, exports as e, protocol as p
from dispatcher.github import GitHub, HubError
from dispatcher.service import State, Broker, private_dir
from test_dispatcher import CFG, FakeGH, TARGET, UUID, comment

DATA = b"synthetic\x00opaque ZIP or checkpoint bytes"
SHA = hashlib.sha256(DATA).hexdigest()
STABLE = "a"*32


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = dict(CFG,enable_exports=True)
        self.hub = FakeGH()
        self.state = State(self.root,91)
        self.b = Broker(self.cfg,self.hub,self.state,1)
        self.b.discover()

    def test_crash_discards_pending_on_running_or_completed_turn(self):
        for phase in ("running","completed"):
            with self.subTest(phase=phase):
                j=self.b.jobs["1"]
                j.update(phase=phase,turn=1,session=UUID,requires_resume=False,
                         pending=[["followup","already queued"]],seen=[])
                self.state.save()
                self.hub.notes[1]=[comment(21,"/resume")]
                self.b=Broker(self.cfg,self.hub,self.state,1)
                self.b.recover()
                with patch("dispatcher.service.run") as run:
                    self.b.tick()
                    run.assert_not_called()
                self.assertTrue(j["requires_resume"])
                self.assertEqual(j["pending"],[])
        now=(datetime.now(timezone.utc)+timedelta(seconds=5)).isoformat()
        self.hub.notes[1].append(dict(comment(22,"/resume"),created_at=now,updated_at=now))
        with patch("dispatcher.service.run",return_value={"phase":"completed","session":UUID}) as run:
            self.b.tick()
            self.b.thread.join()
            self.b.finish()
            self.b.tick()
            run.assert_called_once()

    def test_ordering_cancel_and_duplicate_retry(self):
        j=self.b.jobs["1"]
        j.update(phase="completed",session=UUID,pending=[["followup","old"]])
        self.hub.notes[1]=[comment(54,"/followup\nnot after cancel"),comment(53,"/cancel"),
                           comment(52,"/followup\nbefore cancellation"),
                           comment(55,"/retry"),comment(56,"/retry"),comment(55,"/retry")]
        with patch("dispatcher.service.run",return_value={"phase":"completed","session":UUID}) as run:
            self.b.tick()
            self.b.thread.join()
            self.b.finish()
            self.b.tick()
            run.assert_called_once()
            self.assertIsNone(run.call_args.args[2]["session"])
            self.assertFalse(j["pending"])

    def test_restart_export_retry_keeps_original_id_and_hash(self):
        j=self.b.jobs["1"]
        j["phase"]="completed"
        self.hub.notes[1]=[
            comment(25,f"/export output result.zip {SHA}",uid=99),
            comment(26,f"/export output ../secret {SHA}"),
            comment(27,f"/export output result.zip {SHA}"),
        ]
        self.b.commands()
        op=j["exports"]["27"]
        self.assertEqual(list(j["exports"]),["27"])
        op["phase"]="running"
        self.b.recover()
        with patch("dispatcher.service.perform") as perform:
            self.b.tick()
            perform.assert_not_called()
        self.hub.notes[1].append(comment(28,"/retry-export 27"))
        ref=dict(run=17,artifact="dispatch-"+STABLE,sha256=SHA)
        with patch("dispatcher.service.perform",return_value={"phase":"completed","reference":ref}) as perform:
            self.b.tick()
            self.b.export_thread.join()
            self.b.finish_export()
            self.b.tick()
            perform.assert_called_once()
            self.assertEqual(perform.call_args.args[3]["id"],27)
            self.assertEqual(perform.call_args.args[3]["sha256"],SHA)
        self.assertEqual(sum("Verified private Actions artifact:" in body for body in self.hub.posts),1)


class ExportPaths(unittest.TestCase):
    def test_no_escape_links_fifo_or_over_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            task=root/"task";task.mkdir()
            output=task/"out";output.mkdir()
            real=output/"real.bin";real.write_bytes(DATA)
            self.assertEqual(e.snapshot(output,"real.bin",len(DATA)),dict(sha256=SHA,bytes=len(DATA)))
            os.link(real,output/"hard.bin")
            (output/"sym.bin").symlink_to(real)
            (task/"symlink").symlink_to(output,target_is_directory=True)
            os.mkfifo(output/"pipe")
            for path,name,limit in [(output,"hard.bin",1024),(output,"real.bin",1024),
                (output,"sym.bin",1024),(task/"symlink","real.bin",1024),
                (output,"../real.bin",1024),(output,"pipe",1024)]:
                with self.subTest(name=name),self.assertRaises((OSError,ValueError)):
                    e.snapshot(path,name,limit)
            (output/"hard.bin").unlink()
            with self.assertRaises(ValueError):
                e.snapshot(output,"real.bin",len(DATA)-1)

    def test_task_scope_and_expected_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            folder=root/"task-2"
            src=folder/"repo"/".dispatcher-outputs"
            src.mkdir(parents=True)
            (src/"result.zip").write_bytes(DATA)
            staging=root/"exports";private_dir(staging)
            from threading import Event
            with patch("dispatcher.exports.send") as send:
                op=dict(id=42,kind="export",root="output",name="result.zip",sha256="0"*64)
                self.assertEqual(e.perform(CFG,folder,2,op,staging,Event())["phase"],"rejected")
                self.assertFalse(list(staging.iterdir()))
                op["sha256"]=SHA;op["root"]="legacy"
                self.assertEqual(e.perform(CFG,folder,2,op,staging,Event())["phase"],"rejected")
                send.assert_not_called()
            legacy=root/"approved"; (legacy/"task-2").mkdir(parents=True)
            (legacy/"task-2"/"result.zip").write_bytes(DATA)
            with patch("dispatcher.exports.send",return_value={"run":17}) as send, patch(
                    "dispatcher.exports.relay_client",return_value=object()):
                result=e.perform(dict(CFG,legacy_export_root=str(legacy)),folder,2,op,staging,Event())
                self.assertEqual(result["phase"],"completed")
                self.assertEqual(send.call_args.kwargs["expected_sha"],SHA)
                self.assertEqual(send.call_args.args[2].read_bytes(),DATA)


class Relay:
    queue=CFG["queue_repo"]
    def __init__(self):
        self.staged=None
        self.run=None
        self.uncertain=True
        self.sends=0
        self.dispatches=0
    def private(self,*args):
        return {"private":True}
    def api(self,path):
        if "releases/tags/" in path:
            assets = [dict(name=STABLE+".bin",digest="sha256:"+SHA)] if self.staged else []
            return dict(prerelease=True,draft=False,assets=assets)
        if "/workflows/" in path:
            return dict(workflow_runs=[self.run] if self.run else [])
        if "/artifacts?" in path:
            return dict(artifacts=[dict(id=31,name="dispatch-"+STABLE,expired=False,size_in_bytes=200)])
        return self.run
    def gh(self,*args,**kwargs):
        if args[0:2]==("release","upload"):
            self.sends+=1
            self.staged=Path(args[3]).read_bytes()
        elif args[0:2]==("workflow","run"):
            self.dispatches+=1
            self.run=dict(id=17,event="workflow_dispatch",head_branch="main",
                path=".github/workflows/dispatcher-artifact.yml", head_repository={"id":91},
                display_title="dispatch-"+STABLE,status="completed",conclusion="success")
            if self.uncertain:
                raise HubError("response lost after successful dispatch")
        elif args[0:2]==("release","delete-asset"):
            self.staged=None


class Transfer(unittest.TestCase):
    def test_two_directions_lost_reply_and_receipt_are_idempotent(self):
        hub=Relay()
        with tempfile.TemporaryDirectory() as d:
            root=Path(d).resolve()
            path=root/(STABLE+".bin");path.write_bytes(DATA)
            def download(h, i, target, cap):
                self.assertEqual(i,31)
                with zipfile.ZipFile(target,"w") as z:
                    z.writestr("payload.bin",DATA)
            with patch("dispatcher.artifacts._download",side_effect=download):
                with self.assertRaises(HubError):
                    a.send(hub,CFG,path,stable=STABLE,expected_sha=SHA)
                self.assertTrue(path.with_suffix(".dispatch").is_file())
                reference=a.send(hub,CFG,path,stable=STABLE,expected_sha=SHA)
                self.assertEqual(reference,dict(run=17,artifact="dispatch-"+STABLE,sha256=SHA))
                self.assertEqual(reference,a.send(hub,CFG,path,stable=STABLE,expected_sha=SHA))
                self.assertEqual((hub.sends,hub.dispatches),(1,1))
                self.assertIsNone(hub.staged)
                self.assertEqual(a.receive(hub,CFG,reference,root/"received.zip").read_bytes(),DATA)
                with self.assertRaises(ValueError):
                    a.receive(hub,CFG,dict(reference,sha256="b"*64),root/"bad.zip")
                self.assertFalse((root/"bad.zip").exists())

    def test_pr_report_scopes_exact_branch_repo_and_sha(self):
        hub=GitHub("/usr/bin/gh",CFG["queue_repo"])
        branch,sha="dispatch/1-c001","c"*40
        good={"html_url":f"https://github.com/{TARGET}/pull/7",
              "head":{"ref":branch,"sha":sha,"repo":{"full_name":TARGET}}}
        with patch.object(hub,"private") as verify,patch.object(hub,"page") as page:
            wrong_sha=dict(good,head=dict(good["head"],sha="d"*40))
            wrong_branch=dict(good,head=dict(good["head"],ref="main"))
            wrong_repo=dict(good,head=dict(good["head"],repo={"full_name":"example-owner/fork"}))
            page.return_value=[wrong_sha,wrong_branch,wrong_repo]
            self.assertIsNone(hub.pr(TARGET,branch,sha,92))
            page.return_value=[wrong_sha,good]
            self.assertEqual(hub.pr(TARGET,branch,sha,92),good["html_url"])
            verify.assert_called_with(TARGET,92)
