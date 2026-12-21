"""Build an opaque Git pack for approval without any target write credential."""
import os
import subprocess
import tempfile
import time

from .artifacts import digest, send
from .exports import relay_client, transfer_id
from .protocol import match
from .publish import MAX_PACK, OID, BRANCH, require
from .worker import git, codex_env, inspect_checkout


def pack_candidate(cfg, place, base, head, dest, cancel):
    env=codex_env(cfg)
    env.update(GIT_CONFIG_GLOBAL="/dev/null",GIT_CONFIG_NOSYSTEM="1",
               GIT_NO_REPLACE_OBJECTS="1",GIT_TERMINAL_PROMPT="0")
    cmd=[cfg["git_bin"],"-c","core.hooksPath=/dev/null","-c","core.fsmonitor=false",
         "-c","maintenance.auto=false","-c","gc.auto=0",
         "pack-objects","--stdout","--revs","--delta-base-offset"]
    # Use a temp stdin so writing the two exact refs cannot block the supervisor.
    with tempfile.TemporaryFile() as inp, dest.open("xb") as out:
        inp.write(f"{head}\n^{base}\n".encode())
        inp.seek(0)
        with subprocess.Popen(cmd,cwd=place,env=env,stdin=inp,stdout=out,stderr=subprocess.DEVNULL) as child:
            deadline=time.monotonic()+90
            try:
                while child.poll() is None:
                    if cancel.wait(.1) or time.monotonic()>deadline or dest.stat().st_size>MAX_PACK:
                        raise ValueError("candidate pack stopped or exceeded bounds")
                require(child.returncode==0 and 0<dest.stat().st_size<=MAX_PACK,"invalid candidate pack")
                os.fsync(out.fileno())
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()


def candidate(cfg,folder,number,op,staging,cancel):
    place=folder/"repo"
    branch,base,head=op["branch"],op["base"],op["head"]
    require(match(BRANCH,branch) and branch.startswith(f"dispatch/{number}-")
            and match(OID,base) and match(OID,head) and base!=head,
            "candidate not scoped to task and commits")
    key=transfer_id(cfg["queue_repo_id"],number,op["id"])
    path=staging/f"{key}.bin"
    # A retry of an already staged candidate uses exactly the original pack bytes.
    if not path.exists():
        status=inspect_checkout(cfg,place,branch)
        require(status["commit"]==head and not status["dirty"] and
                (folder/"base").read_text().strip()==base,"checkout no longer matches the requested candidate")
        require(git(cfg,place,"merge-base",base,head)==base,"candidate diverged from recorded base")
        with tempfile.TemporaryDirectory(dir=staging) as d:
            tmp=Path(d)/"pack"
            pack_candidate(cfg,place,base,head,tmp,cancel)
            require(inspect_checkout(cfg,place,branch)==status,"checkout changed while packaging")
            os.replace(tmp,path)
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink==1
            and path.stat().st_size<=MAX_PACK,"invalid staged candidate")
    result=send(relay_client(cfg),cfg,path,stable=key,expected_sha=digest(path),cancel=cancel)
    return {"phase":"completed","publication_request":{
        "issue":number,"target":op["target"],"branch":branch,"base":base,"head":head,"transfer":result}}
