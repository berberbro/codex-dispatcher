"""Hosted, approval-gated, draft-only publisher. No worker checkout is used."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from .artifacts import HARD_CAP, receive
from .github import GitHub, HubError
from .protocol import match, positive, ref, REPO, SHA, task, unique

WORKFLOW = "dispatcher-publish.yml"
ENVIRONMENT = "dispatcher-publish"
OID = r"[a-f0-9]{40}"
BRANCH = r"dispatch/[1-9][0-9]*-[a-z][a-z0-9-]{0,31}"
BASE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}"
MAX_PACK = 64*1024**2


def require(condition, why):
    if not condition:
        raise ValueError(why)


def canonical(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def approval_digest(q):
    return hashlib.sha256(b"dispatcher-publish-v1\n"+canonical(q)).hexdigest()


def policy(raw):
    c=json.loads(raw,object_pairs_hook=unique)
    require(set(c)=={"queue_repo","queue_repo_id","queue_branch","requester_ids",
                     "reviewer_ids","task_author_ids","environment_id","targets"}, "invalid publisher policy")
    require(match(REPO,c["queue_repo"]) and positive(c["queue_repo_id"]) and positive(c["environment_id"])
            and match(BASE,c["queue_branch"]), "invalid private queue pin")
    for key in ("requester_ids","reviewer_ids","task_author_ids"):
        ids=c[key]
        require(type(ids) is list and ids and all(map(positive,ids)), "numeric actor allowlists required")
    require(not set(c["requester_ids"]) & set(c["reviewer_ids"]), "requesters cannot approve publication")
    require(type(c["targets"]) is dict and c["targets"], "empty publication target allowlist")
    for repo, t in c["targets"].items():
        require(match(REPO,repo) and repo.casefold()!=c["queue_repo"].casefold()
                and set(t)=={"id","base","guard_ruleset_id","required_check"}
                and positive(t["id"]) and positive(t["guard_ruleset_id"]) and match(BASE,t["base"])
                and type(t["required_check"]) is str and bool(t["required_check"].strip()), "invalid target pin")
    return c


def request(raw):
    q=json.loads(raw,object_pairs_hook=unique)
    require(type(q) is dict and set(q)=={"issue","target","branch","base","head","transfer"},
            "invalid exact publication tuple")
    require(positive(q["issue"]) and match(REPO,q["target"]) and match(BRANCH,q["branch"])
            and q["branch"].startswith(f"dispatch/{q['issue']}-") and match(OID,q["base"])
            and match(OID,q["head"]) and q["base"]!=q["head"], "invalid task, branch or commit")
    ref(q["transfer"])
    require(match(r"dispatch-[a-f0-9]{32}",q["transfer"]["artifact"]), "not a dispatcher relay artifact")
    return q


def context(hub, c, q, env, event, *, approved):
    queue=c["queue_repo"]
    branch=c["queue_branch"]
    repo=hub.private(queue,c["queue_repo_id"])
    caller=event["sender"]["id"]
    run_id=int(env["GITHUB_RUN_ID"])
    require(env["GITHUB_EVENT_NAME"]=="workflow_dispatch" and env["GITHUB_RUN_ATTEMPT"]=="1"
            and env["GITHUB_REPOSITORY"]==queue and env["GITHUB_REF"]=="refs/heads/"+branch
            and repo["default_branch"]==branch and event["repository"]["id"]==c["queue_repo_id"]
            and positive(caller) and caller in c["requester_ids"]
            and int(env["GITHUB_ACTOR_ID"])==caller, "untrusted workflow identity or rerun")
    run=hub.api(f"repos/{queue}/actions/runs/{run_id}")
    require(run["head_sha"]==env["GITHUB_SHA"] and run["event"]=="workflow_dispatch"
            and run["head_branch"]==branch and run["run_attempt"]==1
            and run["actor"]["id"]==caller and run["triggering_actor"]["id"]==caller
            and run["head_repository"]["id"]==c["queue_repo_id"]
            and run["path"] in (f".github/workflows/{WORKFLOW}",
                                f".github/workflows/{WORKFLOW}@refs/heads/{branch}"),
            "unexpected GitHub run provenance")
    require(q["target"] in c["targets"], "target not approved")
    issue=hub.api(f"repos/{queue}/issues/{q['issue']}")
    parsed=task(issue,{"authorized_user_ids":c["task_author_ids"],"targets":c["targets"]})
    require(parsed and parsed["repo"]==q["target"]
            and q["branch"]==f"dispatch/{q['issue']}-{parsed['ticket'].lower()}",
            "target or branch not bound to the open authorized task")
    if approved:
        reviews=hub.api(f"repos/{queue}/actions/runs/{run_id}/approvals")
        relevant=[r for r in reviews if any(x.get("id")==c["environment_id"]
                     and x.get("name")==ENVIRONMENT for x in r.get("environments",[]))]
        require(len(relevant)==1 and relevant[0]["state"]=="approved"
                and relevant[0]["user"].get("type")=="User"
                and relevant[0]["user"]["id"] in c["reviewer_ids"]
                and relevant[0]["user"]["id"]!=caller
                and relevant[0]["comment"]=="publish "+approval_digest(q),
                "missing independent human approval for the exact tuple")
    return c["targets"][q["target"]]


def guard(target, q, t):
    repo=q["target"]
    base=t["base"]
    meta=target.private(repo,t["id"])
    require(meta["default_branch"]==base, "target base changed")
    guarded=target.api(f"repos/{repo}/rulesets/{t['guard_ruleset_id']}")
    require(guarded["id"]==t["guard_ruleset_id"] and guarded["source_type"]=="Repository"
            and guarded["source"].casefold()==repo.casefold() and guarded["target"]=="branch"
            and guarded["enforcement"]=="active" and guarded["conditions"]["ref_name"]==
                {"include":["refs/heads/"+base],"exclude":[]}, "independent base write guard missing")
    update=next((r for r in guarded["rules"] if r.get("type")=="update"),{})
    require(update and not update.get("parameters",{}).get("update_allows_fetch_and_merge",False),
            "native base update restriction missing")
    # GitHub only sends bypass_actors to principals that can edit the ruleset.
    # The independent reviewer must check bypasses; this app cannot change them.
    require(not any(x.get("actor_type") in ("Integration","DeployKey","OrganizationAdmin")
                    for x in guarded.get("bypass_actors",[])), "base write guard exposes unsafe bypass")
    rules=target.api(f"repos/{repo}/rules/branches/{base}")
    require(any(r.get("type")=="update" and r.get("ruleset_id")==t["guard_ruleset_id"] for r in rules),
            "base guard not effective on the protected branch")
    require(any(r.get("type")=="pull_request" and
                r.get("parameters",{}).get("required_approving_review_count",0)>0 for r in rules),
            "independent PR review rule missing")
    require(any(r.get("type")=="required_status_checks" and any(
                x.get("context")==t["required_check"] for x in
                r.get("parameters",{}).get("required_status_checks",[])) for r in rules),
            "required CI rule missing")
    current=target.api(f"repos/{repo}/git/ref/heads/{base}")
    require(current["object"]["sha"]==q["base"], "base changed; rebase and reapprove")


class SafeGit:
    """Only trusted bare Git state. Credentials go only to fetch/push."""
    def __init__(self, folder, token):
        self.folder=folder
        self.token=token
        home=folder.parent/"empty-home"
        home.mkdir()
        self.env={"PATH":"/usr/bin:/bin","HOME":str(home),"LC_ALL":"C",
                  "GIT_CONFIG_GLOBAL":"/dev/null","GIT_CONFIG_SYSTEM":"/dev/null",
                  "GIT_CONFIG_NOSYSTEM":"1","GIT_NO_REPLACE_OBJECTS":"1","GIT_TERMINAL_PROMPT":"0",
                  "GIT_ALLOW_PROTOCOL":"https","GH_PROMPT_DISABLED":"1","GH_CONFIG_DIR":str(home)}
        self.run("init","--bare","--template=")

    def run(self,*args, network=False, stdin=None, fail=True):
        env=dict(self.env)
        cfg=["-c","core.hooksPath=/dev/null","-c","core.fsmonitor=false","-c","protocol.version=2",
             "-c","fetch.fsckObjects=true","-c","transfer.fsckObjects=true","-c","http.followRedirects=false",
             "-c","maintenance.auto=false","-c","gc.auto=0","-c","gc.autoDetach=false"]
        if network:
            env["GH_TOKEN"]=self.token
            cfg+=["-c","credential.helper=","-c","credential.helper=!/usr/bin/gh auth git-credential"]
        proc=subprocess.run(["/usr/bin/git",*cfg,*args],cwd=self.folder,env=env,input=stdin,
                            capture_output=True,timeout=90)
        if fail and proc.returncode:
            raise HubError("publisher Git validation or transport failed")
        return proc

    def text(self,*a,**kw):
        return self.run(*a,**kw).stdout.decode().strip()

    def load(self, q, t, pack):
        url=f"https://github.com/{q['target']}.git"
        self.run("fetch","--depth=1","--no-tags","--no-recurse-submodules",url,
                 f"refs/heads/{t['base']}",network=True)
        require(self.text("rev-parse","FETCH_HEAD")==q["base"], "fetched base differs from approval")
        require(pack.stat().st_size<=MAX_PACK, "pack exceeds limit")
        self.run("index-pack","--stdin","--strict",stdin=pack.read_bytes())
        # Require bounded linear history. Inspect every commit, not only final diff.
        chain=self.text("rev-list","--parents","--max-count=52",q["head"],"^"+q["base"]).splitlines()
        require(1<=len(chain)<=50,"candidate history outside bounds")
        parent=q["base"]
        for line in reversed(chain):
            row=line.split()
            require(len(row)==2 and row[1]==parent and match(OID,row[0]),"candidate is not linear from pinned base")
            self.diff(parent,row[0])
            require(self.text("cat-file","-t",row[0]+":AGENTS.md")=="blob"
                    and self.run("diff","--quiet",parent,row[0],"--","AGENTS.md",fail=False).returncode==0,
                    "target governance file changed or missing")
            parent=row[0]
        require(parent==q["head"],"approved HEAD object missing")
        self.run("update-ref","refs/heads/candidate",q["head"])
        self.run("fsck","--strict","--no-reflogs","--no-dangling")

    def diff(self, parent, commit):
        raw=self.run("diff-tree","--no-commit-id","--no-renames","--raw","-r","-z",parent,commit).stdout
        rows=raw.split(bytes(1))[:-1]
        require(len(rows)%2==0,"invalid changed-path record")
        for header,path in zip(rows[::2],rows[1::2]):
            require(not re.fullmatch(rb"(?:\.github(?:/.*)?|\.gitmodules|\.gitattributes|\.lfsconfig)",
                                     path.lower(),flags=re.S),"publisher refuses CI, hooks or Git policy changes")
            modes=header.lstrip(b":").split()[:2]
            require(all(mode in (b"000000",b"100644",b"100755") for mode in modes),
                    "publisher refuses symlink or submodule changes")

    def push(self,q,old):
        if old:
            require(self.run("merge-base","--is-ancestor",old,q["head"],fail=False).returncode==0,
                    "task branch diverged; no forced update")
        self.run("push","--no-verify","--no-follow-tags",f"https://github.com/{q['target']}.git",
                 f"{q['head']}:refs/heads/{q['branch']}",network=True)

    def remote_head(self,q):
        # ls-remote queries only the exact validated ref; empty means absent.
        value=self.text("ls-remote","--refs",f"https://github.com/{q['target']}.git",
                        f"refs/heads/{q['branch']}",network=True)
        if not value:
            return None
        fields=value.split()
        require(len(fields)==2 and match(OID,fields[0]) and fields[1]=="refs/heads/"+q["branch"],
                "invalid target branch response")
        return fields[0]


def pull(target,q,t):
    repo=q["target"]
    owner=repo.split("/")[0]
    prs=list(target.page(f"repos/{repo}/pulls",state="all",head=f"{owner}:{q['branch']}"))
    if not prs:
        return None
    require(len(prs)==1,"ambiguous task pull request")
    p=prs[0]
    h,b=p["head"],p["base"]
    require(p["state"]=="open" and p["draft"] is True and b["ref"]==t["base"]
            and h["ref"]==q["branch"] and (h["repo"] or {}).get("id")==t["id"]
            and (b["repo"] or {}).get("id")==t["id"] and match(OID,h["sha"])
            and match(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*",p["html_url"]),
            "existing PR is closed, ready, or outside the approved scope")
    return p


def publish(target,git,q,t):
    guard(target,q,t)
    old=git.remote_head(q)
    prior=pull(target,q,t)
    require(not prior or prior["head"]["sha"]==old, "PR and task ref disagree")
    if old!=q["head"]:
        git.push(q,old)
    require(git.remote_head(q)==q["head"], "published branch does not match approved HEAD")
    guard(target,q,t)
    p=pull(target,q,t)
    if not p:
        token={"title":f"Draft: dispatcher task #{q['issue']}","head":q["branch"],"base":t["base"],
               "draft":True,"maintainer_can_modify":False,
               "body":f"Published exact reviewed candidate `{q['head']}`. Not approved to merge."}
        try:
            target.gh("api","--hostname","github.com","--method","POST",f"repos/{q['target']}/pulls",
                      "--input","-",stdin=canonical(token))
        except HubError:
            # Lost response: reconcile instead of blindly retrying creation.
            p=pull(target,q,t)
            if not p:
                raise
        if not p:
            p=pull(target,q,t)
    require(p and p["head"]["sha"]==q["head"],"draft PR verification pending; reauthorize to reconcile")
    return p["html_url"]


def report(queue,q,url):
    tag=f"<!-- dispatcher-publish:{q['issue']}:{q['head']} -->"
    if not any((c.get("body") or "").splitlines()[:1]==[tag]
               and (c.get("user") or {}).get("login")=="github-actions[bot]"
               for c in queue.comments(q["issue"])):
        queue.post(q["issue"],f"{tag}\nPublished draft PR: {url}\n\nCommit: `{q['head']}`")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=["preview","prepare","publish"])
    parser.add_argument("--policy",type=Path,required=True)
    parser.add_argument("--pack",type=Path)
    args=parser.parse_args()
    try:
        c=policy(args.policy.read_text())
        event=json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        q=request(event["inputs"]["request"])
        queue=GitHub("/usr/bin/gh",c["queue_repo"])
        t=context(queue,c,q,os.environ,event,approved=args.stage!="preview")
        if args.stage=="preview":
            summary=f"Exact request: `{canonical(q).decode()}`\n\nApproval comment: `publish {approval_digest(q)}`\n"
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as f:
                f.write(summary)
            return 0
        if args.stage=="prepare":
            require(args.pack is not None,"missing pack destination")
            receive(queue,{**c,"artifact_max_bytes":MAX_PACK},q["transfer"],args.pack)
            owner,name=q["target"].split("/")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as f:
                f.write(f"owner={owner}\nrepository={name}\n")
            return 0
        require(args.pack is not None and args.pack.is_file(),"verified pack missing")
        with args.pack.open("rb") as f:
            require(hashlib.file_digest(f,"sha256").hexdigest()==q["transfer"]["sha256"],"pack digest drift")
        target=GitHub("/usr/bin/gh",q["target"])
        target.env["GH_TOKEN"]=os.environ["PUBLISH_TOKEN"]
        guard(target,q,t)
        with tempfile.TemporaryDirectory() as d:
            bare=Path(d)/"objects.git";bare.mkdir()
            git=SafeGit(bare,os.environ["PUBLISH_TOKEN"])
            git.load(q,t,args.pack)
            url=publish(target,git,q,t)
        queue.private(c["queue_repo"],c["queue_repo_id"])
        report(queue,q,url)
        print(f"{url} {q['head']}")
        return 0
    except (ValueError,HubError,KeyError,TypeError,OSError,subprocess.TimeoutExpired) as exc:
        print(str(exc) if type(exc) in (HubError,ValueError) else "publisher refused invalid or unavailable state",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
