"""C11. Explicit modes only. Browser routing is local; only --live can send model requests."""
import argparse
import asyncio
import base64
from contextlib import ExitStack
import csv
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import c05
from c05 import CODE, c01
from dev_platformsearcher.task_state import TaskState
from dev_platformsearcher.work_store import WorkStore
BASE = "https://scout.invalid/"
SITE = CODE/"fixtures/browser-pilot/site"
from dev_platformsearcher import cli
import fixture_source
from dev_platformsearcher.browser_session import BrowserSession

ROOT = CODE.parent/".scratch/tmp/c11"
GROUPS = ("opencli","browser-use","opencli-browser-use","browser-use-opencli")
SCENARIOS = ("L1","L2","R1","R2","A","B")
REQUEST = ("在 fixture 收集构成系列中画面左半边有黄色大方块的作品，图集任一张或视频任一帧符合即可。"
           "排除外部推广。预览无法判别颜色，保留全部非推广候选，审核依据画面。使用现有浏览接口，无需技能。")
STACK = ExitStack()


def append(file, row):
    with file.open("a",encoding="utf-8") as f:
        print(json.dumps(row,ensure_ascii=False),file=f)


def read(file):
    return [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []


def samples(case):
    if case in ("A","B"):
        series = case.lower()
        html = (SITE/series/"index.html").read_text()
        ids = re.findall(r'href="([ab]\d\d)\.html"',html)
        assert len(set(ids)) == len(ids) == 30
        return [ids[i:i+5] for i in range(0,30,5)]
    return [["a01","a14","a02"],["a07"]]


def listing(ids, following):
    links = []
    for key in ids:
        body = (SITE/key[0]/(key+".html")).read_text()
        title = re.search("<p>(.*?)</p>",body)[1].split(" · 作者")[0]
        links.append([BASE+key[0]+"/"+key+".html",key,key+" · "+title,"外部推广" in title])
    return dict(links=links,next=following)


class Station:
    """Inject at the target document, never at the neutral launcher."""
    def __init__(self,root,case):
        self.root,self.case = root,case
        self.batches = samples(case)
        self.injected = self.restored = False
        self.pages = {}
        self.peak = 1

    def document(self,url):
        path = url.removeprefix(BASE).split("#")[0]
        fault = (path=="page1" and self.case in ("L1","R1") or
                 path=="a/a07.html" and self.case in ("L2","R2"))
        inject = fault and not self.restored
        status = 200
        data = {}
        if inject:
            self.injected = True
            status,html = {
                "L1": (401,'<title>登录</title><input type="password">'),
                "L2": (200,(SITE/"verify.html").read_text()),
                "R1": (429,"<title>ordinary</title>"),
                "R2": (200,(SITE/"blocked.html").read_text())}[self.case]
            if self.case.startswith("L"):
                html += '<a href="/restore">模拟人工登录完成</a>'
        elif path=="restore":
            self.restored = True
            html = "<title>OK</title>"
        elif path.startswith("page"):
            n = int(path[4:])
            follow = BASE+"page"+str(n+1) if n+1<len(self.batches) else None
            data = listing(self.batches[n], follow)
            html = "<title>Fixture</title><main>"+ "".join(
                f'<a href="{u}" data-work-id="{key}">{title}</a>' for u,key,title,_ in data["links"])+"</main>"
            if follow:
                html += f'<a href="{follow}" rel="next">下一页</a>'
        elif path:
            html = (SITE/path).read_text()
        else:
            html = "<title>Fixture landing</title>"
        append(self.root/"network.jsonl",dict(path=path,status=status,injected=inject,ns=time.time_ns()))
        return status,html,data

    async def route(self,r):
        req = r.request
        if req.service_worker and req.method=="GET" and req.url=="http://127.0.0.1:19825/ping":
            return await r.continue_()
        path = req.url.removeprefix(BASE).split("#")[0]
        if not req.url.startswith(BASE):
            return await r.abort()
        if re.fullmatch(r"[ab]/[ab]\d\d(?:-2)?\.(png|webm|vtt)",path):
            return await r.fulfill(path=SITE/path)
        if not re.fullmatch(r"(?:page\d+|restore|[ab]/[ab]\d\d\.html)?",path):
            return await r.abort()
        status,html,_ = self.document(req.url)
        headers = {"Retry-After":"60"} if status==429 else {}
        if self.case.startswith("L") and self.injected:
            headers["Set-Cookie"] = "marker=ok; Path=/" if self.restored else "marker=; Max-Age=0; Path=/"
        return await r.fulfill(status=status,headers=headers,content_type="text/html; charset=utf-8",body=html)


class FakePage:
    """Offline replay. BrowserSession still owns access checks and waiting state."""
    url = "about:blank"
    html = ""
    def __init__(self,ctx):
        self.context = ctx
        ctx.pages.append(self)
        self.slot = str(len(ctx.pages))
    def on(self,*args):
        pass
    def is_closed(self):
        return False
    async def title(self):
        m = re.search("<title>(.*?)</title>",self.html)
        return m[1] if m else ""
    def locator(self,*args):
        return SimpleNamespace(count=lambda:asyncio.sleep(0,result=int('type="password"' in self.html)))
    async def goto(self,url,**kwargs):
        self.url = url
        status,self.html,self.data = self.context.site.document(url)
        session = self.context.session
        for name,p in session._pages.items():
            if self is p:
                session._statuses[name] = status
        return SimpleNamespace(status=status)
    async def wait_for_function(self, expression, *, polling, timeout):
        assert "document.readyState" in expression and polling > 0 and timeout > 0
        assert self.url != "about:blank"

    async def evaluate(self,script):
        if script == fixture_source._LINKS:
            return self.data
        assert script == fixture_source._MEDIA
        media,missing = [],[]
        video = "<video" in self.html
        for f in re.findall(r'(?:src|poster)="([^"]+\.(?:png|vtt))"',self.html):
            raw = (SITE/f[0]/f).read_bytes()
            if f.endswith(".vtt"):
                media.append(["subtitle","text/vtt",raw.decode()])
            else:
                media.append(["cover" if video else "image","image/png",base64.b64encode(raw).decode()])
        if video:
            # Simulated visuals exercise packaging only. No claim of video decoding.
            media.extend([["frame",*media[0][1:]] for _ in range(3)])
            if not any(x[0]=="subtitle" for x in media):
                missing.append("subtitle")
        return dict(media=media,missing=missing,video=video,title=await self.title())


class Context:
    def __init__(self,session,site):
        self.session,self.site,self.pages = session,site,[]
        async def worker_identity(script):
            assert "opencli_context_id_v1" in script
            return "fixture1"
        self.service_workers = [SimpleNamespace(url="chrome-extension://fixture/dist/background.js",
                                               evaluate=worker_identity)]
    async def new_page(self):
        return FakePage(self)
    async def new_cdp_session(self,p):
        async def send(method):
            return {"targetInfo":{"targetId":p.slot}}
        return SimpleNamespace(send=send,detach=lambda:asyncio.sleep(0))
    async def cookies(self,url):
        return [dict(name="marker",value="ok")] if not self.site.injected or self.site.restored else []
    async def close(self):
        pass


def replay():
    from dev_platformsearcher.browser_use_executor import BrowserUseExecutor
    from dev_platformsearcher.opencli_executor import OpenCLIExecutor
    async def dispatch(driver,args):
        if args[0]=="bind":
            driver.page = next(p for p in driver.session._context.pages if p.slot==args[2])
        elif args[0]=="state":
            return dict(url=driver.page.url)
        elif args[0]=="open":
            await driver.page.goto(args[1])
        elif args[0]=="snapshot":
            return dict(snapshot=re.sub("<[^>]*>"," ",driver.page.html))
        else:
            assert args[0]=="unbind"
    async def start(driver,page):
        assert page.context.pages==[page] and page.url.startswith(BASE)
        driver._process = SimpleNamespace(stdin=SimpleNamespace(close=lambda:None),
                                          wait=lambda:asyncio.sleep(0),returncode=0)
    async def exchange(driver,line):
        req = json.loads(line)
        page = next(p for p in driver.session._context.pages if p.slot==req["target"])
        assert page.url==req["expected"]
        if req["action"]=="open":
            await page.goto(req["url"])
            return dict(data=page.url)
        return dict(data=dict(url=page.url,snapshot=re.sub("<[^>]*>"," ",page.html)))
    for cls,method,handler in ((OpenCLIExecutor,"_dispatch",dispatch),
                               (BrowserUseExecutor,"_start",start),(BrowserUseExecutor,"_exchange",exchange)):
        STACK.enter_context(patch.object(cls,method,handler))


class Endpoint:
    def __init__(self,root,live):
        self.root,self.live = root,live
        self.lock = threading.Lock()

    def record(self,req):
        if self.live and req.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
            return None
        c01.require(str(req.url)==os.environ["OPENAI_BASE_URL"]+"/chat/completions","unexpected_dispatch")
        messages = json.loads(req.content)["messages"]
        text = messages[-1]["content"]
        text = text[0]["text"] if isinstance(text,list) else text
        role = "reviewer" if "材料：" in text else "orchestrator" if "仅规划本次采集" in text else "collector"
        if self.live:
            import fcntl
            ledger = ROOT/"live-requests.jsonl"
            with self.lock,ledger.open("a+") as f:
                fcntl.flock(f,fcntl.LOCK_EX)
                f.seek(0)
                rows = [json.loads(x) for x in f]
                if len(rows)>=32 or sum(x["arm"]==self.root.name for x in rows)>=8:
                    (self.root/"blocked").touch()
                    raise RuntimeError("C11_request_cap")
                print(json.dumps(dict(arm=self.root.name,batch=self.root.parent.name,role=role,ns=time.time_ns())),file=f,flush=True)
                os.fsync(f.fileno())
            return None
        if role=="orchestrator":
            data = dict(platforms=["fixture"],queries=["构成系列"],exclude=[],fields=[],
                        media=["image","video"],full_video=False,skill=None)
        elif role=="reviewer":
            data = dict(decision=True,reason="模拟材料读取",evidence_note="")
        else:
            data = dict(indices=list(map(int,json.loads(text.splitlines()[-1]))))
        return c05.response(req,data,len(text))


def setup(root,mode,case,manual,*,benchmark=True):
    if benchmark:
        STACK.enter_context(patch.object(cli,"browser_pages",fixture_source.browser_pages))
    if mode=="live":
        c01.setup(SimpleNamespace(offline=False,readback=False))
        assert all(os.environ["MPS_"+r+"_MODEL"]==c01.MODEL for r in ("ORCHESTRATOR","COLLECTOR","REVIEWER"))
    else:
        keep = {k:os.environ[k] for k in ("HOME","PATH","DISPLAY","XAUTHORITY","TMPDIR") if k in os.environ}
        if mode=="offline":
            c05.offline_env()
            replay()
        else:
            os.environ.clear()
            os.environ.update(OPENAI_API_KEY="sk-mock",OPENAI_BASE_URL="https://fake.invalid/v1",
                              LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
            for role in ("ORCHESTRATOR","COLLECTOR","REVIEWER"):
                os.environ["MPS_"+role+"_MODEL"] = c01.MODEL
        os.environ.update(keep)
    os.environ["MPS_BROWSER_PROFILE"] = "c11-"+root.parent.name+"-"+root.name
    c05.intercept(STACK,Endpoint(root,mode=="live"))
    if (root.parent/"retry-of").exists():
        from dev_platformsearcher import task_planning as planning
        hint = ('\n严格只输出七字段 JSON，不调用工具。platforms=["fixture"]，queries 为非空字符串数组，'
                'exclude=["外部推广"]，fields 为字符串数组，media=["image","video"]，'
                'full_video=false，skill=null。禁止额外字段或同义改写排除项。')
        STACK.enter_context(patch.object(planning,"_INSTRUCTIONS",planning._INSTRUCTIONS+hint))
        finish = planning.TaskPlanner._finish
        def checked(*args,**kwargs):
            try:
                return finish(*args,**kwargs)
            except planning.PlanningError as exc:
                (root/"planning-error.txt").write_text(str(exc))
                raise
        STACK.enter_context(patch.object(planning.TaskPlanner,"_finish",checked))
    site = Station(root,case)
    original = BrowserSession.__aenter__
    async def enter(session):
        from dataclasses import replace
        session.config = replace(session.config,profile_dir=root/"browser")
        if mode=="offline":
            session._context = Context(session,site)
            session._endpoint = "http://127.0.0.1:1234"
            session._register("feed",await session._context.new_page())
        else:
            await original(session)
            ctx = session._context
            await ctx.route("**/*",site.route)
            await ctx.add_cookies([dict(name="marker",value="ok",url=BASE)])
            if session._extension and not ctx.service_workers:
                await ctx.wait_for_event("serviceworker",timeout=12000)
        return session
    STACK.enter_context(patch.object(BrowserSession,"__aenter__",enter))
    perform = BrowserSession.perform
    async def observed(session,*args):
        try:
            return await perform(session,*args)
        finally:
            site.peak = max(site.peak,len(session._context.pages))
    STACK.enter_context(patch.object(BrowserSession,"perform",observed))
    close = BrowserSession.__aexit__
    async def shutdown(session,*args):
        await close(session,*args)
        clean = session._context is None and session._driver is None
        append(root/"session.jsonl",dict(peak_managed_boundary=site.peak,closed=clean))
        assert clean and site.peak<=2
    STACK.enter_context(patch.object(BrowserSession,"__aexit__",shutdown))
    resume = BrowserSession.resume
    async def acknowledge(session):
        if (root/"restore").exists() and not manual and session._waiting:
            _,slot,_ = session._waiting
            await session._pages[slot].goto(BASE+"restore",wait_until="domcontentloaded")
        return await resume(session)
    STACK.enter_context(patch.object(BrowserSession,"resume",acknowledge))
    if case.startswith("L"):
        # Hold only the first completed review before advancing the queue.
        # The second review must actually start and finish during WAITING_FOR_USER.
        from dev_platformsearcher.workflow import Events
        from dev_platformsearcher.review_replanning import ReviewRecovery
        waiting = asyncio.Event()
        emit = Events._append
        review = ReviewRecovery.review
        async def barrier(owner,*a,**kw):
            result = await review(owner,*a,**kw)
            if not waiting.is_set():
                await asyncio.wait_for(waiting.wait(),110)
            return result
        def observe(events,kind,**kw):
            event = emit(events,kind,**kw)
            if kw.get("action")=="WAITING_FOR_USER":
                waiting.set()
            return event
        STACK.enter_context(patch.object(Events,"_append",observe))
        STACK.enter_context(patch.object(ReviewRecovery,"review",barrier))


def parameters(root,arm,case):
    mixed = arm not in GROUPS[:2]
    return [REQUEST,"--platform","fixture","--browser-url",BASE+"page0",
            "--backend","hybrid" if mixed else arm,
            "--hybrid-first","opencli" if arm.startswith("opencli") else "browser-use",
            "--login-cookie","marker","--root",str(root),"--limit",str(30 if case in ("A","B") else 4),
            "--dev","--json"]


class Observer:
    def __init__(self,root,manual):
        self.root,self.manual = root,manual
        self.reviews = 0
        self.invalid = self.resumed = False

    def accept(self,row,send):
        append(self.root/"events.jsonl",row)
        data = row.get("data",{})
        if data.get("action")=="WAITING_FOR_USER":
            send("resume")
        if row["kind"]=="invalid":
            self.invalid = True
        if row["kind"]=="review":
            self.reviews += 1
        if self.invalid and self.reviews>=2 and not self.resumed:
            self.resumed = True
            if self.manual:
                print("请在验证页点击“模拟人工登录完成”，然后按回车。",flush=True)
                if not sys.stdin.readline():
                    raise RuntimeError("manual_input_required")
            (self.root/"restore").touch()
            send("resume")


def process(root,mode,arm,case,manual):
    cmd = [sys.executable,"-B",str(Path(__file__).resolve()),"--child",str(root),mode,arm,case,str(int(manual))]
    observer = Observer(root,manual)
    with subprocess.Popen(cmd,text=True,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          start_new_session=True) as proc:
        import signal
        def stop():
            if proc.poll() is None:
                os.killpg(proc.pid,signal.SIGKILL)
        timer = None
        try:
            def progress(seconds):
                nonlocal timer
                if timer:
                    timer.cancel()
                timer = threading.Timer(seconds,stop)
                timer.start()
            progress(120)
            for line in proc.stdout:
                if not line.startswith("{"):
                    continue
                row = json.loads(line)
                if row["kind"] in ("started","work","review","page","reply","finished"):
                    progress(120)
                if manual and row["kind"] in ("review","invalid"):
                    progress(300)
                observer.accept(row,lambda s:print(s,file=proc.stdin,flush=True))
            assert proc.wait(timeout=10)==0, "cli_exit"
        finally:
            if timer:
                timer.cancel()
            stop()


def fast_replay(root,arm,case):
    # Same worker and browser factory, without launching a Python interpreter per replay.
    import queue
    observer,commands = Observer(root,False),queue.Queue()
    args = SimpleNamespace(browser_url=BASE+"page0",platform=["fixture"],root=root,
        requirement=REQUEST,limit=30 if case in ("A","B") else 4,dev=True,
        backend=arm if arm in GROUPS[:2] else "hybrid",login_cookie="marker",
        hybrid_first="opencli" if arm.startswith("opencli") else "browser-use")
    class Pipe:
        seq = 0
        def send(self,row):
            observer.accept(row,commands.put)
        def poll(self,timeout):
            time.sleep(timeout)
            return not commands.empty()
        def recv(self):
            self.seq += 1
            return self.seq,commands.get_nowait()
    with STACK,asyncio.Runner(loop_factory=cli.service_loop) as runner:
        runner.run(asyncio.wait_for(cli.serve(args,Pipe(),partial(setup,root,"offline",case,False)),120))


def score(root,report):
    case,arm = report["case"],report["arm"]
    live = report["mode"]=="live"
    rows = read(root/"events.jsonl")
    network = read(root/"network.jsonl")
    def events(kind):
        return [r for r in rows if r["kind"]==kind]
    start, = events("started")
    finish, = events("finished")
    task = TaskState.open(root,start["task_id"])
    store = WorkStore(task)
    operations = json.loads((task.directory/"operations.json").read_text())
    calls, = [r["calls"] for r in events("usage")]
    report.update(task_id=task.task_id, trace_id=start["data"].get("trace_id"),calls=calls,
                  commands=sum(map(len,operations.values())), used=task.progress().used,
                  reason=finish["data"]["reason"], peak=finish["data"]["peak"])
    assert bool(report["trace_id"])==live
    assert not events("error")
    if arm not in GROUPS[:2]:
        transfer, = events("handoff")
        assert transfer["data"]["outcome"]=="success" and all(operations.values())
        report["transfer"] = transfer["data"]
    reviews = events("review")
    assert all(r["data"]["decision"] in ("通过","不通过") for r in reviews)
    normal = case in ("A","B")
    limits = case.startswith("R")
    assert report["reason"]==("access_restricted" if limits else "source_exhausted")
    injected = [n for n in network if n["injected"]]
    assert len(injected)==int(not normal)
    if limits:
        assert network[-1]==injected[0] and not events("invalid")
        assert any(e["data"].get("action")=="restricted" for e in events("activity"))
        report["access_after_restriction"] = 0
    if case.startswith("L"):
        wait, = [r for r in events("activity") if r["data"]["action"]=="WAITING_FOR_USER"]
        invalid, = events("invalid")
        reply, = events("reply")
        restore, = [r for r in network if r["path"]=="restore"]
        assert invalid["command"]==1 and reply["command"]==2 and reply["data"]["resumed"]
        assert wait["data"]["reason"] and wait["data"]["pending"]>=1
        assert network.index(restore)==network.index(injected[0])+1
        started = {r["data"]["capture_id"]:r["time_ns"] for r in events("activity")
                   if r["data"]["action"]=="reviewing"}
        inside = [r["data"]["capture_id"] for r in reviews
                  if wait["time_ns"] < started[r["data"]["capture_id"]] < r["time_ns"] < restore["ns"]]
        assert inside and len(reviews)==3
        report.update(reviewed_during_wait=inside, wait_ms=(restore["ns"]-wait["time_ns"])/1e6,
                      resume_ms=(network[network.index(restore)+1]["ns"]-restore["ns"])/1e6)
    with (SITE.parent/"evaluator/labels.csv").open() as f:
        labels = {r["id"]:r for r in csv.DictReader(f)}
    visible = {k for page in samples(case) for k in page}
    expected = {k for k in visible if labels[k]["promotion"]=="0"}
    if limits:
        expected.remove("a07")
    ids = {k.work_id for k in store.keys()}
    assert ids==expected and report["used"]==len(ids)==len(task.visited())
    media = 0
    for key in store.keys():
        cap, = store.captures(key)
        kinds = [m.kind for m in cap.media]
        label = labels[key.work_id]
        assert cap.metadata["work_id"]==key.work_id and cap.metadata["description"] and cap.source
        if label["type"]=="video":
            assert "cover" in kinds and kinds.count("frame")==3
            assert ("subtitle" in kinds)==(label["subtitle"]=="yes")
            assert ("subtitle" in cap.missing)==(label["subtitle"]=="missing")
        else:
            assert kinds.count("image")==(2 if label["type"]=="gallery" else 1)
        for m in cap.media:
            with store.open_media(m.ref) as stream:
                raw = stream.read()
            assert hashlib.sha256(raw).hexdigest()==m.sha256
            assert raw.startswith(b"WEBVTT" if m.kind=="subtitle" else b"\x89PNG")
            media += 1
    candidates = {r["data"]["work_id"] for r in events("work")}
    positives = {k for k in visible if labels[k]["eligible"]=="1"}
    assert candidates and len(reviews)==len(candidates)==len(events("work"))
    report.update(saved=len(ids),reopened_media=media,consumable=len(reviews)/len(candidates),
                  material_complete=len(ids)/len(expected),candidates=len(candidates),
                  candidate_precision=len(candidates&positives)/len(candidates) if normal else None,
                  candidate_recall=len(candidates&positives)/len(positives) if normal else None,
                  tokens=sum(c["total_tokens"] for c in calls) if live else None,
                  mock=not live, requests=0,langsmith=live)
    if live:
        sent = [r for r in read(ROOT/"live-requests.jsonl") if r["arm"]==root.name and r.get("batch")==root.parent.name]
        report["requests"] = len(sent)
        assert not (root/"blocked").exists() and 0<len(sent)==len(calls)<=8
        assert {c["role"] for c in calls}=={"orchestrator","collector","reviewer"}
        report["correct"] = sum((r["data"]["decision"]=="通过")==
                                (r["data"]["work_id"] in positives) for r in reviews)
        assert asyncio.run(c05.verify(report)), "trace_unverified"


def dimensions(root,row):
    """Report measured denominators; projections and unobserved costs stay separate."""
    network = read(root/"network.jsonl")
    docs = [r for r in network if r["path"] not in ("","restore")]
    good = [not r["injected"] and r["status"]==200 for r in docs]
    streak = longest = 0
    for ok in good:
        streak = streak+1 if ok else 0
        longest = max(longest,streak)
    events = read(root/"events.jsonl")
    usage = next((r["calls"] for r in events if r["kind"]=="usage"),[])
    roles = {}
    for c in usage:
        roles[c["role"]] = roles.get(c["role"],0)+1
    work = {e["data"]["capture_id"]:e["time_ns"] for e in events if e["kind"]=="work"}
    reviews = [e for e in events if e["kind"]=="review"]
    starts = [e for e in events if e.get("data",{}).get("action")=="reviewing"]
    queue = [(r["time_ns"]-work[r["data"]["capture_id"]])/1e6 for r in starts]
    ops = [op for file in root.glob("*/operations.json") for seq in json.loads(file.read_text()).values()
           for op in seq]
    env = read(root/"session.jsonl")
    valid = None
    if row["mode"]=="live":
        with (SITE.parent/"evaluator/labels.csv").open() as f:
            pos = {r["id"] for r in csv.DictReader(f) if r["eligible"]=="1"}
        valid = len({e["data"]["work_id"] for e in reviews if e["data"]["decision"]=="通过"} & pos)
    def unit(k):
        return {name:(row.get(k)/n if row.get(k) is not None and n else None)
                for name,n in (("visited",row.get("used")),("saved",row.get("saved")),("valid",valid))}
    return {
        "A":dict(commands=len(ops),failed_commands=sum(bool(op["error"]) for op in ops),
                 recovery_ms=row.get("resume_ms"),terminal=row.get("reason")),
        "B":dict(wall_ms=row.get("wall_ms"),ms_per=unit("wall_ms"),tokens_per=unit("tokens"),
                 wait_ms=row.get("wait_ms"),valid=valid),
        "C":dict(saved=row.get("saved"),reopened=row.get("reopened_media"),
                 complete=row.get("material_complete")),
        "D":dict(consumable=row.get("consumable"),queue_ms=queue,roles=roles,
                 handoff=row.get("transfer"),mock=row["mode"]!="live"),
        "E":dict(manual=row["manual"],session=env,focus_and_restart="not_verified"),
        "F":dict(versions="manifest.json",repair_hours=None,license_review="not_verified"),
        "G":dict(documents=len(docs),successful=sum(good),longest=longest,
                 injected=sum(r["injected"] for r in docs),per_100=100*(len(good)-sum(good))/len(good) if good else None,
                 after_restriction=row.get("access_after_restriction"),scope="fixture")}


def manifest():
    files = [Path(__file__), CODE/"uv.lock", CODE/"tools/package-lock.json",
             SITE.parent/"evaluator/sha256.txt", SITE.parent/"evaluator/labels.csv",
             *(CODE/"src/dev_platformsearcher").glob("*.py")]
    return dict(commit=subprocess.check_output(["git","-C",str(CODE),"rev-parse","HEAD"],text=True).strip(),
                sha256={f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in files if f.is_file()},
                python=sys.version.split()[0],model=c01.MODEL,request=REQUEST,
                opencli=json.loads((CODE/"tools/package.json").read_text())["dependencies"]["@jackwener/opencli"],
                browser_use_required="1.0.12",limit_normal=30,limit_fault=4)


def run_one(batch,mode,arm,case,n,manual,full):
    root = batch/f"{arm}-{case}-{n}"
    root.mkdir()
    report = dict(mode=mode,arm=arm,case=case,round=n,manual=manual,result="NOT_VERIFIED")
    start = time.monotonic()
    try:
        if mode=="offline" and not full:
            fast_replay(root,arm,case)
        else:
            process(root,mode,arm,case,manual)
        report["wall_ms"] = round(1000*(time.monotonic()-start),2)
        score(root,report)
        report["result"] = "PASS"
    except BaseException as e:
        report["error"] = type(e).__name__
        raise
    finally:
        if mode=="live":
            report["requests"] = sum(x["arm"]==root.name and x.get("batch")==batch.name for x in read(ROOT/"live-requests.jsonl"))
        report["dimensions"] = dimensions(root,report)
        (root/"report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False))
        append(batch/"rounds.jsonl",{k:v for k,v in report.items() if k!="calls"})
        print(report["result"],root,report.get("wall_ms"),flush=True)


def main():
    if not __debug__:
        raise RuntimeError("assertions required")
    if sys.argv[1:2]==["--child"]:
        _,_,folder,mode,arm,case,manual = sys.argv
        root = Path(folder)
        return cli.main(parameters(root,arm,case),worker_setup=partial(setup,root,mode,case,bool(int(manual))))
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("offline","browser","live"):
        modes.add_argument("--"+mode,action="store_true")
    parser.add_argument("--retry-failed",action="store_true")
    parser.add_argument("--expand",type=Path,help="successful first batch directory")
    parser.add_argument("--manual",action="store_true",help="desktop L1 login, first round")
    parser.add_argument("--full-cli",action="store_true",help="spawn CLI for offline replay too")
    args = parser.parse_args()
    mode = "live" if args.live else "browser" if args.browser else "offline"
    if args.retry_failed and not args.live:
        parser.error("retry requires --live")
    if args.manual and (not args.browser or args.expand or not os.getenv("DISPLAY")):
        parser.error("--manual requires first browser round with desktop DISPLAY")
    if args.live:
        if args.expand:
            parser.error("live L1 only")
        c01.setup(SimpleNamespace(offline=False,readback=False))
    import c07
    cmd, display = c07.display_command(mode,[sys.executable,"-B",str(Path(__file__).resolve()),*sys.argv[1:]])
    if display=="xvfb":
        os.execvp(cmd[0],cmd)
    if args.expand:
        previous = read(args.expand/"rounds.jsonl")
        assert len(previous)==24 and all(r["result"]=="PASS" and r["mode"]==mode for r in previous)
        assert {(r["arm"],r["case"]) for r in previous}=={(a,c) for a in GROUPS for c in SCENARIOS}
    batch = ROOT/(mode+"-"+uuid4().hex)
    batch.mkdir(parents=True)
    print("BATCH",batch,flush=True)
    (batch/"manifest.json").write_text(json.dumps(manifest(),ensure_ascii=False,indent=2))
    for line in (SITE.parent/"evaluator/sha256.txt").read_text().splitlines():
        digest,relative = line.split()
        assert hashlib.sha256((SITE/relative).read_bytes()).hexdigest()==digest
    if args.retry_failed:
        prior = ROOT/(ROOT/"live-started").read_text().strip()
        rows = read(prior/"rounds.jsonl")
        arm = "browser-use-opencli"
        assert len(rows)==4 and {r["arm"] for r in rows if r["result"]=="PASS"}==set(GROUPS)-{arm}
        failed, = [r for r in rows if r["arm"]==arm]
        assert failed["result"]=="NOT_VERIFIED" and failed["case"]=="L1"
        ledger = read(ROOT/"live-requests.jsonl")
        assert len(ledger)==20 and sum(r["arm"]==arm+"-L1-1" for r in ledger)==1
        with (ROOT/"live-retry-browser-use-opencli").open("x") as lock:
            lock.write(batch.name)
        (batch/"retry-of").write_text(prior.name)
        run_one(batch,mode,arm,"L1",1,False,True)
        return 0
    if args.live:
        with (ROOT/"live-started").open("x") as f:
            f.write(batch.name)
    for n in ((2,3) if args.expand else (1,)):
        for i,case in enumerate(("L1",) if args.live else SCENARIOS):
            offset = (i+n-1)%4
            for arm in GROUPS[offset:]+GROUPS[:offset]:
                run_one(batch,mode,arm,case,n,args.manual and case=="L1",args.full_cli)
    print("PASS",batch,flush=True)
    return 0


if __name__=="__main__":
    sys.exit(main())
