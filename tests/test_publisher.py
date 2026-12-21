import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from dispatcher import candidate, publish as m, protocol
from dispatcher.github import HubError

TARGET="example-owner/engine"
QUEUE="example-owner/private-queue"
BASE="a"*40
HEAD="b"*40
URL="https://github.com/example-owner/engine/pull/5"
T=dict(id=30,base="main",guard_ruleset_id=44,required_check="Regression tests")
C=dict(queue_repo=QUEUE,queue_repo_id=10,queue_branch="main",requester_ids=[11],
       reviewer_ids=[12],task_author_ids=[11,12],environment_id=13,targets={TARGET:T})
Q=dict(issue=9,target=TARGET,branch="dispatch/9-c001",base=BASE,head=HEAD,
       transfer=dict(run=2,artifact="dispatch-"+"c"*32,sha256="d"*64))
E={"GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_RUN_ATTEMPT":"1","GITHUB_REPOSITORY":QUEUE,
   "GITHUB_REF":"refs/heads/main","GITHUB_RUN_ID":"16","GITHUB_SHA":"e"*40,"GITHUB_ACTOR_ID":"11"}
EVENT={"sender":{"id":11},"repository":{"id":10}}


class Queue:
    def __init__(self):
        self.comment="publish "+m.approval_digest(Q)
        self.user=12
        self.branch="main"
        self.ticket="C001"
        self.state="approved"
        self.replies=[]
    def private(self,repo,id):
        return dict(default_branch="main")
    def api(self,endpoint):
        if endpoint.endswith("/approvals"):
            return [dict(state=self.state,comment=self.comment,user=dict(type="User",id=self.user),
                         environments=[dict(id=13,name=m.ENVIRONMENT)])]
        if "/issues/" in endpoint:
            return dict(number=9,state="open",user=dict(type="User",id=11),labels=[{"name":protocol.LABEL}],
                        body=protocol.PREFIX+json.dumps(dict(repo=TARGET,ticket=self.ticket,prompt="Run tests")))
        return dict(head_sha=E["GITHUB_SHA"],event="workflow_dispatch",head_branch=self.branch,
                    run_attempt=1,actor={"id":11},triggering_actor={"id":11},head_repository={"id":10},
                    path=".github/workflows/dispatcher-publish.yml")
    def comments(self,n):
        return self.replies
    def post(self,n,body):
        self.replies.append(dict(user={"login":"github-actions[bot]"},body=body))


class Auth(unittest.TestCase):
    def test_exact_approval_and_drift(self):
        hub=Queue()
        self.assertEqual(m.context(hub,C,Q,E,EVENT,approved=True),T)
        for patch_q in ({"head":"f"*40},{"base":"2"*40},{"transfer":dict(Q["transfer"],sha256="f"*64)},
                        {"branch":"dispatch/9-c002"},{"target":"example-owner/other"}):
            with self.subTest(patch_q=patch_q), self.assertRaises(ValueError):
                m.context(hub,C,dict(Q,**patch_q),E,EVENT,approved=True)
        hub.user=11
        with self.assertRaises(ValueError):
            m.context(hub,C,Q,E,EVENT,approved=True)
        hub.user=12
        hub.state="rejected"
        with self.assertRaises(ValueError):
            m.context(hub,C,Q,E,EVENT,approved=True)
        for event_env in (dict(E,GITHUB_RUN_ATTEMPT="2"),dict(E,GITHUB_REF="refs/heads/other"),
                          dict(E,GITHUB_EVENT_NAME="pull_request"),dict(E,GITHUB_ACTOR_ID="25")):
            with self.assertRaises(ValueError):
                m.context(hub,C,Q,event_env,EVENT,approved=False)
        hub.ticket="C003"
        with self.assertRaises(ValueError):
            m.context(hub,C,Q,E,EVENT,approved=False)

    def test_request_and_policy_never_allow_protected_ref_or_shared_actor(self):
        self.assertEqual(m.request(json.dumps(Q)),Q)
        for branch in ("main","dispatch/91-c001","dispatch/9-c001/another","refs/heads/main"):
            with self.assertRaises(ValueError):
                m.request(json.dumps(dict(Q,branch=branch)))
        with self.assertRaises(ValueError):
            m.policy(json.dumps(dict(C,requester_ids=[12])))
        self.assertEqual(protocol.command(dict(id=1,user={"type":"User","id":11},
            body=f"/candidate {HEAD}"),[11]),("candidate",HEAD))
        self.assertIsNone(protocol.command(dict(id=1,user={"type":"User","id":99},
            body=f"/candidate {HEAD}"),[11]))


class GitRemote:
    def __init__(self):
        self.head=None
        self.pushes=0
    def remote_head(self,q):
        return self.head
    def push(self,q,old):
        self.pushes+=1
        self.head=q["head"]


class Target:
    def __init__(self,git):
        self.git=git
        self.rule="active"
        self.base=BASE
        self.updates=True
        self.exists=False
        self.creates=0
        self.draft=True
        self.lost=False
        self.pull_rule=True
    def private(self,repo,id):
        return {"default_branch":"main"}
    def api(self,path):
        if "/rulesets/" in path:
            return dict(id=44,source_type="Repository",source=TARGET,target="branch",enforcement=self.rule,
                        conditions={"ref_name":{"include":["refs/heads/main"],"exclude":[]}},
                        rules=[{"type":"update"}] if self.updates else [])
        if "/rules/branches/" in path:
            return ([{"type":"update","ruleset_id":44},
                      {"type":"required_status_checks","parameters":{"required_status_checks":[{"context":"Regression tests"}]}}]+
                    ([{"type":"pull_request","parameters":{"required_approving_review_count":1}}] if self.pull_rule else []))
        return dict(object={"sha":self.base})
    def page(self,*args,**kwargs):
        if self.exists:
            return [dict(state="open",draft=self.draft,html_url=URL,
                         head={"sha":self.git.head,"ref":Q["branch"],"repo":{"id":30}},
                         base={"ref":"main","repo":{"id":30}})]
        return []
    def gh(self,*args,**kwargs):
        self.creates+=1
        self.exists=True
        self.payload=json.loads(kwargs["stdin"])
        if self.lost:
            raise HubError("response lost")


class Publication(unittest.TestCase):
    def test_guard_fails_before_writes(self):
        for setting,value in [("rule","disabled"),("base","f"*40),("updates",False),("pull_rule",False)]:
            git=GitRemote();t=Target(git);setattr(t,setting,value)
            with self.subTest(setting=setting),self.assertRaises(ValueError):
                m.publish(t,git,Q,T)
            self.assertEqual((git.pushes,t.creates),(0,0))

    def test_reconcile_lost_create_and_report(self):
        git=GitRemote();target=Target(git);target.lost=True
        self.assertEqual(m.publish(target,git,Q,T),URL)
        self.assertEqual(m.publish(target,git,Q,T),URL)
        self.assertEqual((git.pushes,target.creates),(1,1))
        self.assertIs(target.payload["draft"],True)
        self.assertEqual(target.payload["head"],Q["branch"])
        queue=Queue()
        m.report(queue,Q,URL);m.report(queue,Q,URL)
        self.assertEqual(len(queue.replies),1)
        self.assertIn(HEAD,queue.replies[0]["body"])

    def test_do_not_touch_ready_pr(self):
        git=GitRemote();git.head="f"*40;t=Target(git);t.exists=True;t.draft=False
        with self.assertRaises(ValueError):
            m.publish(t,git,Q,T)
        self.assertEqual((git.pushes,t.creates),(0,0))


class Pack(unittest.TestCase):
    def test_real_git_pack_bare_validation_no_hooks_or_execution(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d).resolve()
            src=root/"source";src.mkdir()
            def git(*args):
                return subprocess.check_output(["git","-c","user.name=Test","-c","user.email=test@example.invalid",
                                                *args],cwd=src,stderr=subprocess.DEVNULL).decode().strip()
            git("init","-b","main")
            (src/"AGENTS.md").write_text("No merge.\n")
            git("add",".");git("commit","-m","base")
            base=git("rev-parse","HEAD")
            (src/"runner.sh").write_text("touch PUBLISHER_MUST_NOT_EXECUTE\n")
            git("add",".");git("commit","-m","candidate")
            head=git("rev-parse","HEAD")
            base_url="file://"+str(src)
            q=dict(Q,base=base,head=head)
            pack=root/"candidate.pack"
            cfg={"git_bin":"/usr/bin/git","worker_path":"/usr/bin:/bin","codex_home":str(root/"none")}
            candidate.pack_candidate(cfg,src,base,head,pack,threading.Event())
            bare=root/"bare";bare.mkdir()
            worker=m.SafeGit(bare,"fake-write-token")
            original=worker.run
            def run(*a,**kw):
                if a[0]=="fetch":
                    self.assertTrue(kw.pop("network"))
                    return original("-c","protocol.file.allow=always","fetch","--depth=1",
                                    base_url,base)
                self.assertFalse(kw.get("network",False))
                return original(*a,**kw)
            worker.env["GIT_ALLOW_PROTOCOL"]="https:file" # Test-only local fixture fetch.
            with patch.object(worker,"run",side_effect=run):
                worker.load(q,T,pack)
            self.assertFalse((bare/"PUBLISHER_MUST_NOT_EXECUTE").exists())
            self.assertFalse((bare/"runner.sh").exists())
            self.assertNotIn("GH_TOKEN",worker.env)
            self.assertEqual(worker.text("rev-parse","refs/heads/candidate"),head)
            git("checkout","-q","--detach",base)
            folder=src/".github"/"workflows";folder.mkdir(parents=True)
            (folder/"surprise.yml").write_text("name: unapproved workflow\n")
            git("add",".");git("commit","-m","workflow")
            with self.assertRaises(ValueError):
                # Reuse verified worker to inspect a raw diff after loading the test commit.
                original("-c","protocol.file.allow=always","fetch",base_url,git("rev-parse","HEAD"))
                worker.diff(base,worker.text("rev-parse","FETCH_HEAD"))
