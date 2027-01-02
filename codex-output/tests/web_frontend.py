"""Offline HTTP -> real CLI worker -> SQLite / HTML. No real browser or model."""
import io
import json
import os
from pathlib import Path
import queue
import re
import socketserver
import sys
import threading
import time
from http.client import HTTPConnection, HTTPResponse
from unittest.mock import patch
from uuid import uuid4


DEMO = "--installed-demo" in sys.argv
if DEMO:
    from dev_platformsearcher import demo
    from types import SimpleNamespace
    c06 = SimpleNamespace(V1=demo.BLUE,V2=demo.RED)
    ROOT = Path(os.environ["MPS_HOME"])/"checks"
else:
    import c06
    ROOT = c06.TMP.parent/"web_frontend"
    PNG = c06.c05.CODE/"fixtures/browser-pilot/site/a/a01.png"


from dev_platformsearcher import web_frontend as web

def offline():
    c06.setup(False,12)
    from dev_platformsearcher.work_store import WorkStore, MediaInput
    original = WorkStore.save
    def save(store,key,*args,**kwargs):
        if key.work_id=="1":
            kwargs["media"]=[MediaInput("image","image/png",PNG.read_bytes())]
        return original(store,key,*args,**kwargs)
    c06.PATCHES.enter_context(patch.object(WorkStore,"save",save))


class Stream:
    def __init__(self,payload):
        self.reader = io.BytesIO(payload)
        self.data = bytearray()
        self.done = threading.Event()

    def makefile(self,*_):
        return self.reader

    def sendall(self,chunk):
        self.data.extend(chunk)

    def shutdown(self,*_):
        pass

    def close(self):
        self.done.set()


class PipeServer(web.ThreadingHTTPServer):
    """Same HTTP loop and handler, replacing only forbidden TCP transport in sandboxes."""
    def __init__(self,addr,handler):
        socketserver.BaseServer.__init__(self,addr,handler)
        reader,writer = os.pipe()
        self.socket = os.fdopen(reader,"rb",0)
        self.writer = os.fdopen(writer,"wb",0)
        self.pending = queue.Queue()
        self.server_port = 8765

    def get_request(self):
        self.socket.read(1)
        return self.pending.get(),(web.HOST,12345)

    def server_close(self):
        self.writer.close()
        super().server_close()


def backend_checks():
    for flags,backend,initial in [
        ([], "opencli", None),
        (["--backend","browser-use"],"browser-use",None),
        (["--backend","hybrid"],"hybrid","opencli"),
        (["--backend","hybrid","--hybrid-first","browser-use"],"hybrid","browser-use"),
    ]:
        with patch.object(sys,"argv",["web",*flags]), patch.object(web,"serve") as serve:
            web.main()
        app=serve.call_args.args[0]
        assert app.target==""
        assert app.args[app.args.index("--backend")+1]==backend
        if initial:
            assert app.args[app.args.index("--hybrid-first")+1]==initial
            app.apply(dict(kind="handoff",data=dict(source=initial,target="opencli" if initial=="browser-use" else "browser-use",outcome="success")))
        else:
            assert "--hybrid-first" not in app.args
        state=json.loads(app.snapshot())
        assert state["backend"]==backend and state["hybrid_first"]==initial
        if initial:
            assert state["handoff"]["outcome"]=="success"
    print("PASS backend routing 4/4",flush=True)


def stalled_demo():
    app = demo.console()
    app.prefix = (sys.executable, "-I", "-B", "-c", "import time; time.sleep(60)")
    app.startup_timeout = .3
    try:
        app.submit(dict(action="start", requirement=demo.BLUE, limit=2))
        until = time.monotonic()+8
        while time.monotonic()<until and json.loads(app.snapshot())["busy"]:
            time.sleep(.05)
        state = json.loads(app.snapshot())
        assert not state["busy"] and state["phase"]=="failed", state
        assert "启动超时" in state["message"] and "启动演示进程" in state["message"]
        print("PASS simulated startup timeout, child reaped", flush=True)
    finally:
        app.close()


def run():
    backend_checks()
    root = ROOT/uuid4().hex
    root.mkdir(parents=True)
    feed = root/"feed.json"
    def item(i,color):
        return dict(id=str(i),title=color+"茶杯",platform="Pinterest",
                    source=f"https://example.invalid/{i}?view=detail&token=synthetic-private")
    feed.write_text(json.dumps([[item(1,"蓝色")],{"wait":"人工验证"},
                                [item(2,"红色")],{"wait":"再次确认"}]))
    if DEMO:
        stalled_demo()
        from dev_platformsearcher import launcher
        with patch.object(web,"serve") as entry:
            assert launcher.main(["demo"])==0
            app,default_port = entry.call_args.args
            assert default_port==8765
    else:
        app = web.Console(root,["--feed",str(feed)],[sys.executable,"-B",str(Path(__file__).resolve()),"--child"])
    inbox = root/"inbox"
    inbox.write_text("模拟交接目录不可写",encoding="utf-8")
    launch_args = ["--result-inbox",str(inbox),"--preset-target","https://example.invalid/list?a=1&b=2",
                   "--preset-requirement","</textarea> 中文 __TARGET__","--preset-limit","15"]
    with patch.dict(os.environ,MPS_HOME=str(root/"local")),patch.object(web,"serve") as entry:
        web.main(launch_args)
    preset = entry.call_args.args[0]
    app.result_inbox,app.result_spool = preset.result_inbox,preset.result_spool
    try:
        server = web.ThreadingHTTPServer((web.HOST,0),web.Handler)
        transport = "tcp-loopback"
    except PermissionError:
        server = PipeServer((web.HOST,0),web.Handler)
        transport = "pipe-http"
    print("BATCH",root,transport,flush=True)
    server.app = app
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    token = ""
    def request(path,data=None,code=200,**headers):
        method = "POST" if data is not None else "GET"
        body = json.dumps(data).encode() if data is not None else b""
        h = {"Host":f"127.0.0.1:{port}","Content-Length":str(len(body)),
             "Content-Type":"application/json","X-Scout":token,**headers}
        if transport=="tcp-loopback":
            conn = HTTPConnection(web.HOST,port,timeout=5)
            conn.request(method,path,body,h)
            response = conn.getresponse()
        else:
            lines = [f"{method} {path} HTTP/1.1",*(f"{k}: {v}" for k,v in h.items()),"",""]
            worker = Stream("\r\n".join(lines).encode()+body)
            server.pending.put(worker)
            server.writer.write(b'1')
            assert worker.done.wait(5)
            response = HTTPResponse(Stream(worker.data))
            response.begin()
        with response:
            result=response.read()
            assert response.status==code,(path,response.status,code)
        if transport=="tcp-loopback":
            conn.close()
        return result

    def wait(predicate):
        end = time.monotonic()+90
        while time.monotonic()<end:
            s=json.loads(request("/api/state"))
            assert s["phase"]!="failed",s
            if predicate(s):
                return s
            time.sleep(.1)
        raise AssertionError(s)

    task=""
    def send(action,code=202,**kw):
        request("/api/command",dict(action=action,task_id=task,**kw),code)
    try:
        try:
            server.app=preset
            form=request("/").decode()
            assert 'value="https://example.invalid/list?a=1&amp;b=2"' in form
            assert '&lt;/textarea&gt; 中文 __TARGET__' in form and 'value="15"' in form
            assert preset.proc is None and preset.task is None
            for initial in ("","https://example.invalid/search?q=red&size=3"):
                with patch.object(web,"serve") as entry:
                    web.main(["--browser-url",initial] if initial else [])
                browser = server.app = entry.call_args.args[0]
                browser.metered = True
                token=browser.token
                form=request("/").decode()
                assert 'id="target" type="url" required' in form and "8766/start" not in form
                assert 'value="'+initial.replace("&","&amp;")+'"' in form
                with patch("subprocess.Popen") as popen, patch("dev_platformsearcher.quota.Budget") as meter:
                    invalid=[None,"","  ","file:///test","https://u:p@bad.invalid","http://","https://x:99999","https://x y"]
                    for value in invalid:
                        raw=request("/api/command",dict(action="start",requirement="模拟测试",limit=3,browser_url=value),400)
                        assert "请填写" in json.loads(raw)["error"]
                    if not initial:
                        send("start",400,requirement="模拟测试",limit=3)
                    assert not json.loads(request("/api/state"))["busy"]
                    popen.assert_not_called()
                    meter.assert_not_called()
                from dev_platformsearcher.quota import Budget
                with patch.dict(os.environ,MPS_HOME=str(root/"meter"),MPS_BUDGET_ID=str(uuid4()),MPS_MODEL_LIMIT="30"):
                    browser.meter = Budget()
                    assert 'id="usage"' in form
                    writer = Budget()
                    for i in range(4):
                        if i:
                            writer.reserve("collector")
                        assert json.loads(request("/api/state"))["model_usage"]==dict(used=i,limit=30)
                    assert writer.used()==3
                    browser.meter=None
                with patch("subprocess.Popen",side_effect=OSError("dry-run")) as popen:
                    browser.metered=False
                    changed="https://scout.invalid/作品?q=1&n=2"
                    send("start",409,requirement="模拟测试",limit=3,browser_url=changed)
                    argv=popen.call_args.args[0]
                    assert argv[argv.index("--browser-url")+1]==changed and initial not in argv
            print("PASS URL form, prefill, override, invalid input blocks process and budget")
        finally:
            server.app=app
            token=""
        page=request("/").decode()
        assert 'id="target"' not in page
        assert all(word in page for word in ("开始采集","改需求","预算 +1","检查并继续","导出阶段页",
                                           "终止","作品信息流","/api/state","/api/command"))
        request("/api/command",{},403)
        token=re.search("'X-Scout':'([a-f0-9]+)'",page)[1]
        request("/api/state",code=403,Host="example.invalid")
        request("/api/command",{},403,Origin="https://example.invalid")
        send("start",400,requirement="  ",limit=2)
        send("start",requirement=c06.V1,limit=2)
        send("start",409,requirement=c06.V1,limit=2)
        s=wait(lambda s:s["waiting"] and len(s["reviews"])==1)
        if DEMO:
            assert s["startup_stage"]=="工作流已启动"
        assert s["used"]==1 and s["reviews"][0]["decision"]=="通过"
        assert set(s["agents"])=={"collector","orchestrator","reviewer"}
        send("budget",409)  # stale task id
        task=s["task_id"]
        base="/task/"+task+"/"
        request(base+"task.sqlite3",code=404)
        assert request(base+s["reviews"][0]["image"])==(demo.picture(False) if DEMO else PNG.read_bytes())
        send("status")
        wait(lambda s:"已保存" in s["message"])
        send("budget")
        wait(lambda s:s["limit"]==3)
        send("export")
        stage=wait(lambda s:s.get("stage") in s["reports"] and "live.html" in s["reports"])
        assert "蓝色茶杯" in request(base+stage["stage"]).decode()
        assert b"<html" in request(base+"live.html")
        send("revise",requirement=c06.V2)
        s=wait(lambda s:s["version"]==2 and len(s["reviews"])==1 and s["waiting"])
        card=s["reviews"][0]
        assert s["used"]==1 and card["decision"]=="不通过" and card["reason"] and card["image"]
        assert s["requirement"]==c06.V2
        send("resume")
        s=wait(lambda s:s["waiting"]=="再次确认" and len(s["reviews"])==2)
        assert s["reviews"][0]["decision"]=="通过" and s["used"]==2
        with patch("dev_platformsearcher.result_bundle.report_screenshot",return_value=None):
            send("stop")
            done=wait(lambda s:not s["busy"])
        import hashlib
        import zipfile
        assert "待发送" in done["result_status"]
        ready, = app.result_spool.glob("*/ready.json")
        inbox.unlink()
        with patch.dict(os.environ,MPS_HOME=str(root/"local")),patch.object(web,"serve") as restart:
            web.main(launch_args)
            web.main(launch_args)
        retried, = inbox.glob("*/ready.json")
        assert retried.read_bytes()==ready.read_bytes()
        assert retried.with_name("result.zip").read_bytes()==ready.with_name("result.zip").read_bytes()
        assert "待发送 0" in restart.call_args.args[0].result_status
        marker = json.loads(ready.read_text("utf-8"))
        archive = ready.with_name("result.zip")
        assert marker["size"]==archive.stat().st_size
        assert marker["sha256"]==hashlib.sha256(archive.read_bytes()).hexdigest()
        with zipfile.ZipFile(archive) as package:
            manifest = json.loads(package.read("manifest.json"))
            assert manifest["task_id"]==task and manifest["local_final_html"]
            assert manifest["counts"]["used"]==2 and manifest["reason"]=="terminated"
            assert "红色茶杯" in package.read("html/final.html").decode()
            events = [json.loads(line) for line in package.read("logs/events.jsonl").splitlines()]
            assert any(e.get("title")=="红色茶杯" and e.get("reason")
                       and e.get("source")=="https://example.invalid/2?view=detail" for e in events)
            assert all(b"synthetic-private" not in package.read(name) for name in package.namelist())
            assert all("sqlite" not in name for name in package.namelist())
            assert manifest["requirements"][0]["text"]==c06.V1
            raw = [name for name in package.namelist() if name.startswith("screenshots/original/")]
            assert len(raw)==manifest["original_screenshots"] and raw
            if not DEMO:
                assert all(package.read(name)==PNG.read_bytes() for name in raw)
            works = json.loads(package.read("logs/works.json"))
            assert {name for work in works for name in work["screenshots"]}==set(raw)
        from dev_platformsearcher.result_bundle import export_result
        with patch.dict(os.environ, TEST_API_KEY="synthetic-private-env"):
            target = "https://alice:synthetic-private-user@scout.invalid/home/gallery?q=red%20castle&view=1&token=synthetic-private#works"
            custom = export_result(root/"direct",None,dict(phase="finished",message="budget",
                target_url=target,requirement="检查红色城堡 https://scout.invalid/home/gallery?q=red%20castle\n"
                "Cookie: synthetic-private-cookie\nAPI_KEY=synthetic-private-env C:/Users/synthetic-private-person/file"),
                "opencli",0)
            with zipfile.ZipFile(custom/"result.zip") as package:
                manifest = json.loads(package.read("manifest.json"))
                assert manifest["target_url"]=="https://scout.invalid/home/gallery?q=red%20castle&view=1#works"
                assert "检查红色城堡 https://scout.invalid/home/gallery?q=red%20castle" in manifest["requirement"]
                assert "[redacted]" in manifest["requirement"] and "[personal-path]" in manifest["requirement"]
                assert not any(b"synthetic-private" in package.read(name) for name in package.namelist())
        assert done["message"]=="terminated" and "final.html" in done["reports"]
        final=request(base+"final.html").decode()
        assert "红色茶杯" in final and "蓝色茶杯" not in final
        assert request("/history/"+task).decode()==final
        assert "/history/"+task in request("/").decode()
        request("/history/../task.sqlite3",code=404)
        send("resume",409)
        report=dict(result="PASS",transport=transport,task_id=task,model_requests=0,
                    langsmith=False,actions=["start","status","budget","export","revise","resume","stop"])
        (root/"report.json").write_text(json.dumps(report,indent=2))
        print(report)
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
        app.close()


if __name__=="__main__":
    if sys.argv[1:2]==["--child"]:
        from dev_platformsearcher.cli import main
        sys.exit(main(sys.argv[2:],worker_setup=offline))
    run()
