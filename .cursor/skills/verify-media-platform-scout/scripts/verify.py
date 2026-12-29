#!/usr/bin/env python3
"""Private zero-model Scout console and reproducible HTTP journey."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Thread
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[4]
CODE = ROOT / "codex-output"
sys.path.insert(0, str(CODE / "tests"))
import web_frontend as fixture
from web_frontend import web, c06

BASE = ROOT / ".scratch/tmp/verify-scout"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")


def setup(out):
    import atexit
    fixture.offline()
    def record():
        save(out / "guard.json", dict(blocked=c06.c01.BLOCKED,
             tracing=os.getenv("LANGSMITH_TRACING"), endpoint=os.getenv("OPENAI_BASE_URL") == "https://fake.invalid/v1"))
    atexit.register(record)


def child():
    from functools import partial
    from dev_platformsearcher.cli import main
    out = Path(sys.argv[sys.argv.index("--root") + 1])
    return main(sys.argv[2:], worker_setup=partial(setup,out))


def request(server, path, data=None):
    method = "GET" if data is None else "POST"
    body = b"" if data is None else json.dumps(data).encode()
    host = f"127.0.0.1:{server.server_port}"
    headers = {"Host": host, "Content-Length": str(len(body)), "Content-Type": "application/json"}
    if data is not None:
        headers.update({"X-Scout": server.app.token, "Origin": "http://" + host})
    if isinstance(server, fixture.PipeServer):
        lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k,v in headers.items()), "", ""]
        stream = fixture.Stream("\r\n".join(lines).encode() + body)
        server.pending.put(stream)
        server.writer.write(b"1")
        assert stream.done.wait(10)
        response = fixture.HTTPResponse(fixture.Stream(stream.data))
        response.begin()
    else:
        conn = fixture.HTTPConnection(web.HOST, server.server_port, timeout=10)
        conn.request(method, path, body, headers)
        response = conn.getresponse()
    with response:
        result = response.read()
        assert response.status == (200 if data is None else 202), (path, response.status)
    return result


def doctor(server, feed):
    page = request(server, "/").decode()
    assert re.search("'X-Scout':'([a-f0-9]+)'", page)[1] == server.app.token
    assert all(x in page for x in ('id="start"', 'id="feed"', 'data-act="resume"'))
    s = json.loads(request(server, "/api/state"))
    assert s["source"] == str(feed) and s["phase"] == "idle" and not s["busy"]
    return dict(phase=s["phase"], source=s["source"], owned=True,
                frontend_sha256=hashlib.sha256(Path(web.__file__).read_bytes()).hexdigest())


def prove(server, out):
    state = {}
    def step(action, ready, **args):
        payload = dict(action=action, task_id=state.get("task_id",""), **args)
        save(out / (action+"-request.json"), payload)
        request(server, "/api/command", payload)
        end = time.monotonic()+90
        while True:
            state.update(json.loads(request(server, "/api/state")))
            if ready() or state["phase"] == "failed" or time.monotonic() >= end:
                save(out / (action+"-state.json"), state)
                assert state["phase"] != "failed" and ready(), action
                return
            time.sleep(.15)

    step("start", lambda: state["waiting"] and len(state["reviews"])==1, requirement=c06.V1, limit=2)
    task = state["task_id"]
    base = "/task/"+task+"/"
    assert state["used"]==1 and state["reviews"][0]["decision"]=="通过"
    assert request(server, base+state["reviews"][0]["image"]) == fixture.PNG.read_bytes()
    step("status", lambda: "已保存" in state["message"])
    step("budget", lambda: state["limit"]==3)
    step("export", lambda: state.get("stage") in state["reports"] and "live.html" in state["reports"])
    stage = request(server, base+state["stage"])
    assert "蓝色茶杯" in stage.decode() and b"<html" in request(server, base+"live.html")
    step("revise", lambda: state["version"]==2 and len(state["reviews"])==1, requirement=c06.V2)
    assert state["used"]==1 and state["reviews"][0]["decision"]=="不通过"
    step("resume", lambda: state["waiting"]=="再次确认" and len(state["reviews"])==2)
    assert state["used"]==2 and state["reviews"][0]["decision"]=="通过"
    step("stop", lambda: not state["busy"])
    assert state["message"]=="terminated" and request(server,base+state["stage"])==stage
    final = request(server, base+"final.html").decode()
    assert "红色茶杯" in final and "蓝色茶杯" not in final
    with sqlite3.connect((out/task/"task.sqlite3").as_uri()+"?mode=ro", uri=True) as db:
        rows = db.execute("SELECT work_id,version,decision,trace_id FROM review_attempts ORDER BY version,work_id").fetchall()
    save(out/"reviews.json",rows)
    assert rows == [("1",1,"通过",None),("1",2,"不通过",None),("2",2,"通过",None)]
    assert json.loads((out/"guard.json").read_text()) == dict(blocked=[], tracing="false", endpoint=True)


def run(mode):
    out = BASE / uuid4().hex
    out.mkdir(parents=True,mode=0o700)
    print("Evidence",out,flush=True)
    feed = out/"seed.json"
    def item(i,color):
        return dict(id=str(i),title=color+"茶杯",platform="Pinterest",source=f"https://example.invalid/{i}")
    save(feed, [[item(1,"蓝色")],{"wait":"人工验证"},[item(2,"红色")],{"wait":"再次确认"}])
    app = web.Console(out, ["--feed",str(feed)], [sys.executable,"-B",str(Path(__file__).resolve()),"child"])
    try:
        server = web.ThreadingHTTPServer((web.HOST,0),web.Handler)
        transport = "tcp"
    except PermissionError:
        if mode=="muse":
            feed.unlink()
            raise SystemExit("NOT_VERIFIED: Muse requires same-host loopback TCP")
        server = fixture.PipeServer((web.HOST,0),web.Handler)
        transport = "pipe-http"
    server.app = app
    thread = Thread(target=server.serve_forever,daemon=True)
    thread.start()
    result = dict(mode=mode,transport=transport,status="FAIL")
    try:
        save(out/"doctor.json",doctor(server,feed))
        print("READY",transport,flush=True)
        if mode=="prove":
            prove(server,out)
            result["status"]="PASS"
        else:
            print(f"http://127.0.0.1:{server.server_port}/",c06.V1,c06.V2,sep="\n",flush=True)
            try:
                while thread.is_alive():
                    time.sleep(1)
            except KeyboardInterrupt:
                result["status"]="MUSE_REVIEW_REQUIRED"
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
        app.close()
        feed.unlink(missing_ok=True)
        result["closed"]=not thread.is_alive() and (app.proc is None or app.proc.poll() is not None)
        save(out/"result.json",result)
        print(result)
        assert result["closed"]


if __name__=="__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    if sys.argv[1:2]==["child"]:
        sys.exit(child())
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=("prove","muse"))
    run(parser.parse_args().mode)
