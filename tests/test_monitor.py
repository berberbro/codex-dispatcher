import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from dispatcher import dashboard as d, monitor as m
from dispatcher.service import Broker, State, start
from test_dispatcher import CFG, FakeGH, TARGET, issue


class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.feed=self.root/"feed"
        self.feed.mkdir(mode=0o700)
        self.state_dir=self.root/"state"
        self.state_dir.mkdir(mode=0o700)
        self.cfg=dict(CFG,monitor_dir=str(self.feed),enable_exports=True)
        self.state=State(self.state_dir,91)
        self.hub=FakeGH()
        self.broker=Broker(self.cfg,self.hub,self.state,1)
        self.broker.discover()
        self.job=self.broker.jobs["1"]
        self.job.update(phase="running",turn=1,session="PRIVATE_SESSION")
        self.job["task"]["prompt"]="PRIVATE_PROMPT"
        folder=self.broker.folder(self.job)
        folder.mkdir()
        self.log=folder/"turn-1.jsonl"
        self.log.write_text("\n".join(json.dumps(row) for row in [
            {"type":"thread.started","thread_id":"PRIVATE_SESSION"},
            {"type":"item.completed","item":{"type":"agent_message","text":"<script>unsafe</script>"}},
            {"type":"item.started","item":{"type":"command_execution","command":"echo hello","aggregated_output":"PRIVATE_STDOUT"}},
            {"type":"item.completed","item":{"type":"reasoning","text":"PRIVATE_REASONING"}},
        ])+"\n")
        out=folder/"repo"/".dispatcher-outputs"
        out.mkdir(parents=True)
        (out/"smoke.zip").write_bytes(b"synthetic")
        (out/"linked.zip").symlink_to(out/"smoke.zip")
        os.mkfifo(out/"pipe")
        self.job["tests"]={"unit":"passed","secret":"private"}
        self.job["exports"]={"4":{"kind":"artifact-info","name":"smoke.zip","root":"output","phase":"completed","info":{"sha256":"a"*64,"bytes":9}}}

    def test_feed_whitelist_opt_in_and_permissions(self):
        m.publish(self.cfg,self.broker)
        path=self.feed/"dashboard.json"
        raw=path.read_text()
        for value in ("PRIVATE_SESSION","PRIVATE_PROMPT","PRIVATE_STDOUT","PRIVATE_REASONING","<script>","echo hello","linked.zip","pipe"):
            self.assertNotIn(value,raw)
        self.assertEqual(path.stat().st_mode&0o777,0o600)
        v=m.read_feed(self.feed,CFG["queue_repo"],91)
        self.assertEqual(v["jobs"][0]["artifacts"],[{"name":"smoke.zip","bytes":9}])
        m.publish(dict(self.cfg,monitor_details=True),self.broker)
        v=m.read_feed(self.feed,CFG["queue_repo"],91)
        html=d.render(v,"/secret/",True).decode()
        self.assertIn("&lt;script&gt;unsafe",html)
        self.assertNotIn("<script>",html)
        self.assertIn("echo hello",html)
        self.assertNotIn("PRIVATE_STDOUT",html)
        with self.assertRaises(ValueError):
            m.read_feed(self.feed,CFG["queue_repo"],92)
        m.publish(self.cfg,self.broker,False)
        self.assertFalse(d.fresh(m.read_feed(self.feed,CFG["queue_repo"],91)))

    def test_symlink_feed_and_public_directory_rejected(self):
        target=self.root/"other"
        target.mkdir(mode=0o700)
        alias=self.root/"alias"
        alias.symlink_to(target)
        with self.assertRaises(OSError):
            m.publish(dict(self.cfg,monitor_dir=str(alias)),self.broker)
        self.feed.chmod(0o755)
        with self.assertRaises(ValueError):
            m.publish(self.cfg,self.broker)

    def test_commands_require_fresh_snapshot_and_exact_digest(self):
        v=m.snapshot(self.cfg,self.broker)
        self.assertEqual(d.command_for(v,1,"cancel"),"/cancel")
        self.assertEqual(d.command_for(v,1,"export","smoke.zip","a"*64),"/export output smoke.zip "+"a"*64)
        for args in ((1,"export","smoke.zip","b"*64),(1,"export","../secret","a"*64),(1,"merge"),(2,"cancel")):
            with self.assertRaises(ValueError):
                d.command_for(v,*args)
        v["updated_at"]=time.time()-60
        with self.assertRaises(ValueError):
            d.command_for(v,1,"cancel")

    def test_loopback_http_control_and_host_origin_gates(self):
        m.publish(self.cfg,self.broker)
        root="/private-random/"
        self.hub.api=lambda path: {"id":7} if path=="user" else issue()
        handler=d.make_handler(self.feed,CFG["queue_repo"],91,root,True,self.hub,7)
        server=ThreadingHTTPServer(("127.0.0.1",0),handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        def request(method,path,headers=None,fields=None):
            conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            headers=dict(headers or {})
            if fields:
                headers["Content-Type"]="application/x-www-form-urlencoded"
            try:
                conn.request(method,path,body=urlencode(fields) if fields else None,headers=headers)
                resp=conn.getresponse()
                return resp.status,resp.read()
            finally:
                conn.close()
        try:
            status,html=request("GET",root)
            self.assertEqual(status,200)
            csrf=re.search(rb'name="csrf" value="([^"]+)"',html).group(1).decode()
            self.assertEqual(request("POST",root+"command",fields={"number":1,"action":"cancel"})[0],403)
            self.assertEqual(request("POST",root+"command",fields={"number":1,"action":"cancel","csrf":"wrong"})[0],403)
            self.assertEqual(request("POST",root+"command",{"Origin":"null","Sec-Fetch-Site":"cross-site"},{"number":1,"action":"cancel","csrf":csrf})[0],403)
            self.assertEqual(request("GET","/")[0],404)
            self.assertEqual(request("GET",root,{"Host":"evil.example"})[0],404)
            self.assertEqual(request("POST",root+"command",{"Origin":"http://evil.example"},{"number":1,"action":"cancel","csrf":csrf})[0],403)
            self.assertEqual(request("POST",root+"command",fields={"number":1,"action":"merge","csrf":csrf})[0],400)
            self.assertEqual(self.hub.posts,[])
            self.assertEqual(request("POST",root+"command",{"Origin":"null","Sec-Fetch-Site":"same-origin"},fields={"number":1,"action":"cancel","csrf":csrf})[0],200)
            self.assertEqual(self.hub.posts,["/cancel"])
            self.assertEqual(request("POST",root+"command",{"Origin":f"http://127.0.0.1:{server.server_port}","Sec-Fetch-Site":"same-origin"},fields={"number":1,"action":"status","csrf":csrf})[0],200)
            self.assertEqual(self.hub.posts,["/cancel","/status"])
            self.hub.api=lambda path: {"id":99} if path=="user" else issue()
            self.assertEqual(request("POST",root+"command",fields={"number":1,"action":"resume","csrf":csrf})[0],400)
            self.assertEqual(self.hub.posts,["/cancel","/status"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_start_publishes_offline_snapshot_on_clean_stop(self):
        runtime=self.root/"runtime"
        runtime.mkdir(mode=0o700)
        script=self.root/"fake-codex"
        script.write_text(f"#!{sys.executable}\nprint('Logged in using ChatGPT')\n")
        script.chmod(0o700)
        cfg=dict(self.cfg,codex_bin=str(script),gh_bin=sys.executable,poll_seconds=5)
        self.hub.env={"GH_TOKEN":"synthetic"}
        self.hub.api=lambda path: {"id":CFG["reporter_user_id"]}
        during=[]
        def issues():
            during.append(m.read_feed(self.feed,CFG["queue_repo"],91))
            (runtime/"stop").touch()
            return iter([])
        self.hub.issues=issues
        for sig in (signal.SIGINT,signal.SIGTERM):
            self.addCleanup(signal.signal,sig,signal.getsignal(sig))
        with patch("dispatcher.service.run") as model:
            start(cfg,self.hub,runtime)
            model.assert_not_called()
        self.assertTrue(during[0]["online"])
        self.assertFalse(m.read_feed(self.feed,CFG["queue_repo"],91)["online"])

    def test_read_only_http_does_not_post(self):
        m.publish(self.cfg,self.broker)
        v=m.read_feed(self.feed,CFG["queue_repo"],91)
        self.assertNotIn("<form",d.render(v,"/private/",False).decode())


if __name__=="__main__":
    unittest.main()
