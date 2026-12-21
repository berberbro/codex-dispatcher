"""Read-only by default, loopback-local dashboard for the owner account."""
import argparse
from html import escape
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shutil
import time
from urllib.parse import parse_qs

from . import protocol as p
from .github import GitHub, HubError
from .monitor import read_feed


CSS = """
:root{color-scheme:dark;--bg:#15171b;--panel:#202329;--line:#393d45;--text:#e8eaf0;--dim:#a3a9b6;--accent:#91c7df;--ok:#a7d6ae;--warn:#f2c88e}
*{box-sizing:border-box} body{background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;margin:0}
main{max-width:1160px;margin:auto;padding:36px 22px 64px} header{display:flex;justify-content:space-between;align-items:flex-start;gap:24px;flex-wrap:wrap;margin-bottom:24px} h1{font-size:30px;margin:0 0 4px;letter-spacing:-.8px} h2{font-size:21px;margin:0} h3{font-size:14px;color:var(--dim);margin:18px 0 8px} p{margin:4px 0 10px} a{color:var(--accent)} code,pre{font:12px/1.6 ui-monospace,SFMono-Regular,monospace;overflow-wrap:anywhere} pre{white-space:pre-wrap;background:#17191d;padding:14px;border:1px solid var(--line);border-radius:8px;max-height:320px;overflow:auto;margin:0}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:24px}
.card,article{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:20px} article{margin-bottom:16px}
.card strong{display:block;font-size:22px;margin-top:5px}.muted{color:var(--dim)} .top{display:flex;gap:16px;justify-content:space-between;align-items:flex-start;flex-wrap:wrap}
.pill{border:1px solid var(--line);border-radius:100px;display:inline-block;padding:3px 12px;font-size:13px;color:var(--accent)} .good{color:var(--ok)} .warn{color:var(--warn)}
.grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:20px} @media(max-width:720px){.grid{grid-template-columns:1fr}}
.event{border-top:1px solid var(--line);padding:9px 0;overflow-wrap:anywhere}.event code{display:block;margin-top:4px;color:var(--dim)}
button{font:inherit;background:#2e3540;border:1px solid #4a5462;border-radius:6px;color:white;padding:7px 12px;cursor:pointer}
button.danger{color:#ffbcb4;border-color:#814a48;background:#382a2b} form{display:inline-block;margin:3px 5px 3px 0} .controls{margin:10px 0 0}.table{width:100%;border-collapse:collapse}.table td{border-bottom:1px solid var(--line);padding:8px 4px;vertical-align:top} .small{font-size:12px}
"""


def h(x):
    return escape(str(x if x is not None else ""),quote=True)


def fresh(v):
    return (v.get("online") is True and isinstance(v.get("updated_at"),(int,float))
            and 0 <= time.time()-v["updated_at"] < 30)


def find_job(v, n):
    return next((j for j in v["jobs"] if j.get("number")==n),None)


def command_for(v,n,action,name=None,sha=None):
    if not fresh(v) or not p.positive(n) or not (job:=find_job(v,n)):
        raise ValueError("task not in current live snapshot")
    if action in ("cancel","resume","retry","status"):
        return "/"+action
    if not v.get("exports_enabled") or not p.match(p.NAME,name):
        raise ValueError("artifact controls unavailable")
    if not any(a.get("name")==name for a in job.get("artifacts",[])):
        raise ValueError("artifact is not in current catalog")
    if action=="artifact-info":
        return "/artifact-info output "+name
    if action=="export" and p.match(p.SHA,sha) and any(
            op.get("name")==name and op.get("kind")=="artifact-info"
            and op.get("phase")=="completed" and op.get("info",{}).get("sha256")==sha
            for op in job.get("transfers",[])):
        return "/export output "+name+" "+sha
    raise ValueError("unsupported or unpinned command")


def post_command(hub, queue_id, owner_id, number, cmd, job):
    hub.private(hub.queue,queue_id)
    if hub.api("user").get("id")!=owner_id:
        raise HubError("dashboard GitHub account does not match configured operator")
    issue=hub.api(f"repos/{hub.queue}/issues/{number}")
    task=p.task(issue,{"authorized_user_ids":[owner_id],"targets":{job["repo"]:True}})
    if issue.get("number")!=number or not task or task["ticket"]!=job["ticket"]:
        raise HubError("issue does not match live task identity")
    hub.post(number,cmd)


def page(title,body,refresh=False):
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            +("<meta http-equiv='refresh' content='3'>" if refresh else "")
            +"<title>"+h(title)+"</title><style>"+CSS+"</style></head><body><main>"
            +body+"</main></body></html>").encode()


def render(v, root, control, csrf=None):
    live=fresh(v)
    state="Online" if live else "Offline / stale"
    jobs=v["jobs"]
    active=v.get("active")
    queue=v["queue"]
    def form(n,action,label,name=None,sha=None,danger=False):
        if not control or not live:
            return ""
        fields={"number":n,"action":action,"csrf":csrf or ""}
        if name is not None: fields["name"]=name
        if sha is not None: fields["sha"]=sha
        return (f'<form method="post" action="{h(root)}command">'
                + "".join(f'<input type="hidden" name="{h(k)}" value="{h(val)}">' for k,val in fields.items())
                +f'<button class="{"danger" if danger else ""}">{h(label)}</button></form>')
    parts=[f'<header><div><h1>Codex Dispatcher</h1><p class="muted">{h(queue)} · private local monitor</p></div>'
           f'<span class="pill {"good" if live else "warn"}">{state}</span></header>',
           '<section class="summary">',
           f'<div class="card"><span class="muted">Worker</span><strong>{("Task #"+str(active)) if p.positive(active) else ("Idle" if live else "Unknown")}</strong></div>',
           f'<div class="card"><span class="muted">Queued</span><strong>{sum(j["phase"]=="queued" for j in jobs)}</strong></div>',
           f'<div class="card"><span class="muted">Completed</span><strong>{sum(j["phase"]=="completed" for j in jobs)}</strong></div>',
           f'<div class="card"><span class="muted">Controls</span><strong>{"Enabled" if control and live else "Read-only"}</strong></div></section>']
    if not jobs:
        parts.append('<article><h2>No tasks yet</h2><p class="muted">Waiting for the private GitHub queue.</p></article>')
    if not v.get("details"):
        parts.append('<p class="muted small">Activity types only. Message and command excerpts are disabled.</p>')
    for j in jobs:
        n=j["number"]
        if not p.positive(n): continue
        phase=j["phase"]
        started=j.get("started_at")
        elapsed=""
        if isinstance(started,(int,float)):
            end=j.get("finished_at") or (time.time() if live else v["updated_at"])
            if isinstance(end,(int,float)):
                elapsed=f" · {max(0,int(end-started))}s"
        parts.append(f'<article><div class="top"><div><h2>{h(j["ticket"])} · #{n}</h2><p class="muted">{h(j["repo"])} · <code>{h(j["branch"])}</code></p></div>'
                     f'<div><span class="pill">{h(phase)}</span><p class="small muted">Turn {h(j["turn"])}{h(elapsed)}</p></div></div>')
        parts.append(f'<a href="https://github.com/{h(queue)}/issues/{n}" target="_blank" rel="noreferrer">Open queue issue ↗</a>')
        if j.get("cleanup_unverified"):
            parts.append('<p class="warn">Process cleanup unverified. All new work blocked.</p>')
        parts.append('<div class="controls">'+form(n,"status","Request status"))
        if phase in ("queued","running"):
            parts.append(form(n,"cancel","Cancel turn",danger=True))
        if phase in ("cancelled","failed","interrupted") and not j.get("cleanup_unverified"):
            parts.append(form(n,"resume","Resume session") if j.get("session_available") else form(n,"retry","Retry task"))
        parts.append('</div><div class="grid"><section><h3>Recent activity</h3>')
        if not j["activity"]: parts.append('<p class="muted">No events captured.</p>')
        for e in j["activity"][-12:]:
            text=e.get("text")
            code=f'<code>{h(text)}</code>' if text else ""
            parts.append(f'<div class="event">{h(e["event"])} · {h(e.get("kind",""))} {h(e.get("status",""))}'
                         +(f' · exit {h(e["exit_code"])}' if "exit_code" in e else "")+code+'</div>')
        parts.append('</section><section><h3>Checkout and tests</h3>')
        parts.append(f'<p class="small muted">HEAD</p><code>{h(j.get("commit") or "Not reported")}</code>'
                     f'<p class="small muted">{"Uncommitted changes" if j.get("dirty") is True else "Clean checkout" if j.get("dirty") is False else "Checkout not yet reported"}</p>')
        if j["tests"]:
            parts.append('<table class="table">')
            for label,result in j["tests"].items():
                parts.append(f'<tr><td>{h(label)}</td><td class="{"good" if result=="passed" else "warn"}">{h(result)}</td></tr>')
            parts.append('</table><p class="muted small">Codex-reported results, not CI.</p>')
        else: parts.append('<p class="muted">No tests reported.</p>')
        changes=j.get("changes",{})
        if changes.get("files") or changes.get("stat"):
            parts.append('<h3>Changed files / diff summary</h3><pre>'+h(changes.get("files",""))+"\n"+h(changes.get("stat",""))+'</pre>')
        parts.append('</section></div><h3>Generated artifacts</h3>')
        if not v.get("exports_enabled"):
            parts.append('<p class="muted">Artifact export is disabled.</p>')
        elif not j["artifacts"]:
            parts.append('<p class="muted">No eligible output files.</p>')
        for a in j["artifacts"]:
            name=a["name"]
            parts.append(f'<div class="event"><strong>{h(name)}</strong> · {h(a["bytes"])} bytes '+form(n,"artifact-info","Request SHA-256",name))
            for op in j["transfers"]:
                if op.get("name")!=name: continue
                if op.get("info",{}).get("sha256"):
                    sha=op["info"]["sha256"]
                    parts.append(f'<code>{h(sha)}</code>'+form(n,"export","Export exact hash",name,sha))
                if ref:=op.get("reference"):
                    if p.positive(ref.get("run")):
                        parts.append(f'<p><a href="https://github.com/{h(queue)}/actions/runs/{ref["run"]}" target="_blank" rel="noreferrer">Review private Actions artifact ↗</a> · {h(ref.get("artifact"))}</p><code>{h(ref.get("sha256"))}</code>')
            parts.append('</div>')
        parts.append('</article>')
    return page("Codex Dispatcher","".join(parts),refresh=True)


def make_handler(feed_dir,queue,queue_id,root,control=False,hub=None,owner_id=None):
    csrf=secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass  # Never log the private bearer URL or command forms.
        def reply(self,code,body):
            self.send_response(code)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(body)))
            self.send_header("Cache-Control","no-store")
            self.send_header("Referrer-Policy","same-origin")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)
        def allowed(self):
            origin=f"http://127.0.0.1:{self.server.server_port}"
            return (self.headers.get("Host")==origin.removeprefix("http://")
                    and self.headers.get("Origin",origin) in (origin,"null")
                    and self.headers.get("Sec-Fetch-Site") not in ("cross-site","same-site"))
        def do_GET(self):
            if not self.allowed() or self.path!=root:
                return self.reply(404,b"Not found")
            try:
                v=read_feed(feed_dir,queue,queue_id)
                return self.reply(200,render(v,root,control,csrf))
            except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError):
                return self.reply(503,page("Waiting for feed","<h1>Waiting for private feed</h1><p>Verify the worker is running and read permissions are configured.</p>",True))
        def do_POST(self):
            if not self.allowed() or self.path!=root+"command" or not control:
                return self.reply(403,b"Forbidden")
            try:
                length=int(self.headers.get("Content-Length","0"))
                if not 0<length<=2048 or self.headers.get_content_type()!="application/x-www-form-urlencoded":
                    raise ValueError("invalid form")
                fields=parse_qs(self.rfile.read(length).decode(),strict_parsing=True,max_num_fields=5)
                if any(len(v)!=1 for v in fields.values()) or set(fields)-{"number","action","name","sha","csrf"}:
                    raise ValueError("invalid form")
                # Browsers may serialize a privacy-restricted form origin as
                # null. The secret form token is mandatory even for a normal
                # same-origin request; an external page cannot read it.
                supplied=fields.get("csrf",[""])[0]
                if not supplied.isascii() or not hmac.compare_digest(supplied,csrf):
                    return self.reply(403,b"Forbidden")
                n=int(fields["number"][0]); action=fields["action"][0]
                v=read_feed(feed_dir,queue,queue_id)
                cmd=command_for(v,n,action,fields.get("name",[None])[0],fields.get("sha",[None])[0])
                post_command(hub,queue_id,owner_id,n,cmd,find_job(v,n))
                return self.reply(200,page("Command sent",f'<h1>Command sent</h1><p>{h(cmd)} was submitted to the private queue. Wait for worker acknowledgement.</p><a href="{h(root)}">Return to dashboard</a>'))
            except (ValueError,KeyError,TypeError,OSError,HubError,AttributeError):
                return self.reply(400,page("Command refused",f'<h1>Command refused</h1><p>Check the live feed, GitHub identity and scoped permissions. If delivery was uncertain, inspect the queue before retrying.</p><a href="{h(root)}">Return to dashboard</a>'))
    return Handler


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feed-dir",type=Path,required=True)
    parser.add_argument("--queue",required=True)
    parser.add_argument("--queue-id",type=int,required=True)
    parser.add_argument("--control",action="store_true")
    parser.add_argument("--owner-id",type=int)
    args=parser.parse_args()
    if not p.match(p.REPO,args.queue) or not p.positive(args.queue_id):
        parser.error("invalid queue identity")
    hub=None
    if args.control:
        gh=shutil.which("gh")
        if not gh or not p.positive(args.owner_id):
            parser.error("control requires gh and numeric --owner-id")
        hub=GitHub(gh,args.queue)
        try:
            hub.private(args.queue,args.queue_id)
            if hub.api("user").get("id")!=args.owner_id:
                raise HubError("GitHub identity mismatch")
        except HubError:
            parser.error("check scoped GitHub authentication and queue identity")
    root="/"+secrets.token_urlsafe(32)+"/"
    handler=make_handler(args.feed_dir.expanduser(),args.queue,args.queue_id,root,args.control,hub,args.owner_id)
    with ThreadingHTTPServer(("127.0.0.1",0),handler) as server:
        print(f"Open privately in your browser: http://127.0.0.1:{server.server_port}{root}",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__=="__main__":
    main()
