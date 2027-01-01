"""C13 CLI acceptance. --live requires exactly one approved row. No batch auto-retry."""
import argparse
import asyncio
import base64
from collections import Counter
from functools import partial
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import queue
import re
import signal
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import zlib

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(CODE/"src"))
ROOT = CODE.parent/".scratch/tmp/c13"
BASE = "https://scout.invalid/"
LIMITS = dict(T03=6,T05=5,T08=7,T09=13,T10=8,T11=8,T14=25)
# The initial seven rows used 64/72. Reallocate the 8 unused slots and
# 12 from the 206-project ceiling to one retry each (5+7+8), up to 84.
RETRY = {"T05":4,"T08":7,"T11":3}
INITIAL = dict(T03=6,T05=4,T08=7,T09=13,T10=6,T11=3,T14=25)
RETRY_CAP = sum(INITIAL.values())+sum(LIMITS[k] for k in RETRY)
CASES = tuple(f"T{i:02d}" for i in range(1,15))
PARTS = dict(T01=("login","restart"), T03=("mixed","full"), T04=("pixels","project"),
             T10=("L1","L2","R1","R2"), T11=("blue","red"),
             T12=("budget","exhaust","zero","stop"))
PLATFORM = "fixture"
MARKER = "C13_DO_NOT_EXPORT_31F987"
COMMON = "在 fixture 采集全部非推广候选，保留来源，不使用额外技能或工具。"
BLUE = COMMON+"只按标题筛选含蓝色茶杯的作品，无需图像证据。"
RED = BLUE.replace("蓝色","红色")
COMMENTS = COMMON+"唯一通过条件是标题含蓝色茶杯。另为后续新作品采集评论字段 comments。评论不参与通过判定，历史作品缺评论仅在 evidence_note 提示，不补采。"
VISION = COMMON+"保留画面左侧有黄色大方块的作品，图集任一张或视频任一帧符合即可。预览不显示颜色。"
BROWSER = {
    "T01":[["a01"]], "T02":[["a01"],["a02"],["a01"],["a07","a19"]],
    "T03":[["a01","a04","a03","a22","a14"]],
    "T04":[["a01","a01","a02","a04","a07","a19"]],
    "T10":[["a01","a14","a02"],["a07"]],
}


def write(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2))


def log(path,**data):
    with path.open("a") as f:
        print(json.dumps(data,ensure_ascii=False),file=f)


def lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def reserve(path,case,part,batch=None,retry=False):
    import fcntl
    with path.open("a+") as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        f.seek(0)
        used = [json.loads(x) for x in f]
        if retry:
            if (case not in RETRY or not batch or
                    Counter(x["case"] for x in used if not x.get("retry"))!=INITIAL):
                raise RuntimeError("C13_retry_baseline")
            active = [x for x in used if x.get("retry")]
        else:
            active = used
        count = sum(x["case"]==case for x in active)
        if (len(used)>=(RETRY_CAP if retry else 72) or count>=LIMITS[case] or
                case=="T11" and sum(x["case"]==case and x["part"]==part for x in active)>=4):
            raise RuntimeError("C13_request_limit")
        print(json.dumps(dict(case=case,part=part,ns=time.time_ns(),batch=batch,retry=retry)),file=f,flush=True)
        os.fsync(f.fileno())


def spec(case,part):
    def item(i,red=False,**extra):
        key = f"W{i:03d}"
        if case in ("T05","T11"):
            # The CLI shows title only before detail. Keep the test negative reachable.
            extra["description"] = extra.get("description","")+" 详情记录："+("红色" if red else "蓝色")+"茶杯"
            return dict(id=key,title="茶杯系列 "+key,platform=PLATFORM,source=BASE+"work/"+key,**extra)
        return dict(id=key,title=("红色" if red else "蓝色")+"茶杯 "+key,
                    platform=PLATFORM,source=BASE+"work/"+key,**extra)
    detail = COMMON+"预览不显示颜色，全部茶杯都须进入详情逐件审核。仅按详情描述保留蓝色茶杯，无需图像证据。"
    wait = {"wait":"模拟下一页暂未就绪"}
    if case in BROWSER and part!="project":
        pages = [["a03"]] if part=="full" else BROWSER[case]
        prompt = VISION if case in ("T03","T10") else COMMON+"保留所有作品。"
        if part=="full":
            prompt += "必须保存完整视频文件。"
        return prompt,dict(T01=1,T02=3,T03=4,T04=6,T10=4)[case],pages,None
    if case=="T04":
        return BLUE,3,None,[[item(1,project_id="room"),item(2,project_id="room"),item(3)]]
    if case=="T05":
        return detail,3,None,[[item(1),item(2,True),item(3,missing=["作者未知"])]]
    if case=="T06":
        return BLUE,2,None,[[item(1)],wait,[item(2)]]
    if case=="T07":
        return BLUE,100,None,[[item(i) for i in range(1,81)],wait,[item(81,True)]]
    if case=="T08":
        return BLUE,2,None,[[item(1)],wait,[item(2,comments=["测试评论：釉色清晰"])]]
    if case=="T09":
        return BLUE,3,None,[[item(i) for i in range(1,4)]]
    if case=="T11":
        tag = "CASE_"+part.upper()
        return (detail if part=="blue" else detail.replace("蓝色","红色"))+" 任务代号 "+tag,2,None,[
            [item(i,i==2,description=tag+"_ITEM_"+str(i)) for i in (1,2)]]
    if case=="T12":
        if part=="budget":
            return BLUE,2,None,[[item(1),item(2),item(3)]]
        if part=="stop":
            return BLUE,3,None,[[item(1)],wait,[item(2)]]
        return BLUE,3,None,[[item(1,part=="zero"),item(2,part=="zero")]]
    if case=="T14":
        return BLUE,20,None,[[item(j) for j in range(i,i+5)] for i in (1,6,11,16)]
    raise ValueError(case)


def fixture_png(key):
    # Deterministic high-entropy pixels matching the B09 regression geometry.
    def chunk(tag,body):
        return struct.pack(">I",len(body))+tag+body+struct.pack(">I",zlib.crc32(tag+body))
    x0,y0,w,h = (7,6,82,84) if key=="a04" else (0,0,96,96)
    def pixel(x,y):
        if key=="a07" and x>=80 and y>=80:
            return bytes([255]*3)
        shift = 55 if key=="a19" else 0
        return bytes(((13*x+7*y+shift)%256,(3*x+19*y)%256,(x*y+shift)%256))
    raw = b"".join(b"\0"+b"".join(pixel(x,y) for x in range(x0,x0+w)) for y in range(y0,y0+h))
    return (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,2,0,0,0))+
            chunk(b"IDAT",zlib.compress(raw))+chunk(b"IEND",b""))


def setup(folder,case,part,mode):
    import c11
    from dev_platformsearcher import review_execution as review,task_planning
    from dev_platformsearcher.work_store import WorkStore
    from dev_platformsearcher.task_state import TaskState
    stack = c11.STACK
    live = mode=="live"
    def override(obj,name,fn):
        stack.enter_context(patch.object(obj,name,fn))
    override(c11,"ROOT",ROOT)
    override(c11,"samples",lambda _:spec(case,part)[2])
    if case=="T04" and part=="pixels":
        original = c11.FakePage.evaluate
        async def pixels(page,script):
            if script!=c11.fixture_source._MEDIA:
                return await original(page,script)
            key = Path(page.url).stem
            return dict(media=[["image","image/png",base64.b64encode(fixture_png(key)).decode()]],
                        title=key,video=False,missing=[])
        override(c11.FakePage,"evaluate",pixels)

    current = {}
    class Endpoint:
        def __init__(self,root,enabled):
            self.live = enabled

        def record(self,req):
            if live and req.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
                return None
            if req.method!="POST" or str(req.url)!=os.environ["OPENAI_BASE_URL"]+"/chat/completions":
                raise RuntimeError("unexpected_endpoint")
            body = json.loads(req.content)
            messages = body["messages"]
            content = messages[-1]["content"]
            text = content[0]["text"] if isinstance(content,list) else content
            seen = json.dumps(messages,ensure_ascii=False)
            assert MARKER not in seen
            if case=="T11":
                assert ("CASE_RED" if part=="blue" else "CASE_BLUE") not in seen
            if "仅规划本次采集" in text:
                phase = "plan"
                answer = dict(platforms=[PLATFORM],queries=["作品"],exclude=[],skill=None,
                              fields=["comments"] if COMMENTS in text else [],
                              media=["image","video"] if case=="T03" else ["image"],full_video=part=="full")
            elif "当前是审核技术故障重规划" in text:
                phase = "replan"
                answer = dict(section="tail",priority="text")
            elif "材料：" in text:
                phase = "review"
                evidence = text.split("材料：",1)[1].splitlines()[0]
                obj = json.loads(evidence)
                key = obj.get("id",obj.get("work_id"))
                if case=="T11":
                    own = "CASE_"+part.upper()+"_ITEM_"+str(int(key[1:]))
                    assert own in seen and len(re.findall("CASE_(BLUE|RED)_ITEM_",seen))==1
                if case=="T08" and COMMENTS in text:
                    assert ("测试评论" in text)==(key=="W002")
                if case in ("T05","T11"):
                    assert "详情记录" not in obj["title"]
                    match = ("红色" if part=="red" else "蓝色") in obj["description"]
                else:
                    match = ("红色" if RED in text else "蓝色") in obj["title"] if key.startswith("W") else key!="a02"
                answer = dict(decision="通过" if match else "不通过",reason="模拟审核依据当前材料",evidence_note="")
            else:
                phase = "select"
                if case in ("T05","T11"):
                    previews = json.loads(text.splitlines()[-1])
                    assert all(not re.search("蓝色|红色|CASE_",v) for v in previews.values())
                if not live:
                    answer = dict(indices=[int(i) for i in json.loads(text.splitlines()[-1])])
            if live:
                try:
                    batch = folder.parent.parent
                    reserve(ROOT/"live-requests.jsonl",case,part,batch.name,(batch/"prior.json").exists())
                except RuntimeError:
                    (folder/"blocked").touch()
                    raise
            log(folder/"requests.jsonl",phase=phase,ns=time.time_ns(),size=len(seen),
                digest=sha256(seen.encode()).hexdigest())
            if not live:
                return c11.c05.response(req,answer,len(seen))

    override(c11,"Endpoint",Endpoint)
    if case=="T01" and mode=="browser":
        original_enter = c11.BrowserSession.__aenter__
        async def same_profile(session):
            from dataclasses import replace
            session.config = replace(session.config,profile_dir=folder.parent/"dedicated")
            await original_enter(session)
            ctx = session._context
            if part=="login":
                await ctx.add_cookies([dict(name="t01",value="simulated",url=BASE,expires=time.time()+3600)])
            assert any(c["name"]=="t01" and c["value"]=="simulated" for c in await ctx.cookies(BASE))
            (folder/"profile-ok").touch()
            return session
        override(c11.BrowserSession,"__aenter__",same_profile)
    c11.setup(folder,mode,part if case=="T10" else case,False)
    os.environ["C13_SIMULATED_API_KEY"] = MARKER
    save = WorkStore.save
    def saved(store,*a,**kw):
        cap = save(store,*a,**kw)
        log(folder/"saved.jsonl",ns=time.time_ns(),key=cap.key.work_id,id=cap.id)
        return cap
    override(WorkStore,"save",saved)
    enter = TaskState.enter_detail
    def visit(task,key):
        result = enter(task,key)
        log(folder/"visits.jsonl",ns=time.time_ns(),key=key.work_id,used=task.progress().used)
        return result
    override(TaskState,"enter_detail",visit)
    finish = task_planning.TaskPlanner._finish
    def plan(planner,*a,**kw):
        result = finish(planner,*a,**kw)
        log(folder/"plans.jsonl",fields=result.fields,media=result.media,version=result.snapshot.requirement.version)
        return result
    override(task_planning.TaskPlanner,"_finish",plan)
    attempt = review.ReviewExecutor.attempt
    async def measure(executor,cap,version,*,plan=None,trace_id=None):
        info = plan or executor.initial(cap)
        n = len(executor.store.reviews(cap.key,version))+1
        current.update(key=cap.key.work_id,n=n)
        start = time.time_ns()
        result = await attempt(executor,cap,version,plan=plan,trace_id=trace_id)
        if case=="T14":
            await asyncio.sleep(.12)
        log(folder/"attempts.jsonl",key=cap.key.work_id,version=version,n=n,start=start,end=time.time_ns(),
            chars=info.chars,visuals=info.visuals,error=result.error)
        return result
    override(review.ReviewExecutor,"attempt",measure)
    parse = review.response_object
    def inject(message,role):
        obj = parse(message,role)
        if (case=="T09" and (current["key"]=="W001" and current["n"]<=2 or current["key"]=="W002")
                or case=="T14" and not live and current["key"]=="W001" and current["n"]==1):
            if obj.get("decision")=="通过":
                if live:
                    from langsmith import trace
                    with trace("C13.inject_after_response",inputs=dict(current)):
                        pass
                log(folder/"injections.jsonl",**current,ns=time.time_ns(),stage="after_valid_response")
                raise review.ResponseError("reviewer","c13_injected_execution_failure")
        return obj
    override(review,"response_object",inject)


def child(folder,case,part,mode):
    from dev_platformsearcher.cli import main
    requirement,limit,pages,feed = spec(case,part)
    args = [requirement,"--limit",str(limit),"--dev","--json","--root",str(folder),
            "--platform",PLATFORM,"--backend","browser-use"]
    if pages:
        args.extend(["--browser-url",BASE+"page0"])
    else:
        write(folder/"feed.json",feed)
        args.extend(["--feed",str(folder/"feed.json")])
    write(folder/"argv.json",args)
    return main(args,worker_setup=partial(setup,folder,case,part,mode))


def execute(folder,case,part,mode):
    cmd = [sys.executable,"-B",str(Path(__file__).resolve()),"--child",str(folder),case,part,mode]
    q = queue.Queue()
    waiting,reviewed = set(),Counter()
    sent = []
    with subprocess.Popen(cmd,text=True,stdout=subprocess.PIPE,stdin=subprocess.PIPE,start_new_session=True) as p:
        def listen():
            for line in p.stdout:
                if line.startswith("{"):
                    q.put(json.loads(line))
            q.put(None)
        threading.Thread(target=listen,daemon=True).start()
        def send(text):
            sent.append(text)
            log(folder/"commands.jsonl",text=text,ns=time.time_ns())
            print(text,file=p.stdin,flush=True)
        try:
            while True:
                row = q.get(timeout=180)
                if row is None:
                    break
                log(folder/"events.jsonl",**row)
                k,d = row["kind"],row.get("data",{})
                if k=="started":
                    directory = Path(d["directory"])
                if k=="review":
                    reviewed[d["review_version"]] += 1
                    if case=="T06" and reviewed[1]==1:
                        first_review_ns = row["time_ns"]
                if d.get("action")=="WAITING_FOR_USER":
                    waiting.add(d["version"])
                if k=="error" or k=="invalid" and case!="T10":
                    raise RuntimeError(row["error"])
                if case=="T10" and part.startswith("L"):
                    if not sent and waiting:
                        send("resume")
                    if k=="invalid":
                        (folder/"early-denied").touch()
                    if len(sent)==1 and (folder/"early-denied").exists() and reviewed[1]>=2:
                        (folder/"restore").touch()
                        send("resume")
                if case=="T12" and part=="stop" and waiting and not sent:
                    send("stop")
                if case=="T06" and waiting and reviewed[1] and not sent:
                    send("export")
                if k=="reply" and "path" in d:
                    stage = Path(d["path"]).read_text()
                    assert not (directory/"final.html").exists()
                    assert "W001" in stage and "W002" not in stage
                    # Snapshot export can finish ahead of the independent live publisher.
                    # Bound the check from the actual review, not from the export reply.
                    from dev_platformsearcher.html_report import PUBLISH_MS
                    while "W001" not in (directory/"live.html").read_text():
                        if time.time_ns() >= first_review_ns + PUBLISH_MS*1_000_000:
                            raise AssertionError("live publication timeout")
                        time.sleep(.01)
                    send("resume")
                if case in ("T07","T08"):
                    count = 80 if case=="T07" else 1
                    if not sent and 1 in waiting and reviewed[1]==count:
                        send("status")
                        send("revise "+json.dumps(dict(requirement=RED if case=="T07" else COMMENTS,
                             fields=[] if case=="T07" else ["comments"],history="all"),ensure_ascii=False))
                    if len(sent)==2 and 2 in waiting and reviewed[2]==count:
                        send("status")
                        if case=="T07":
                            send("budget +50")
                            send("status")
                        send("resume")
            assert p.wait(timeout=30)==0
        finally:
            if p.poll() is None:
                os.killpg(p.pid,signal.SIGKILL)


if __name__=="__main__" and sys.argv[1:2]==["--child"]:
    _,_,path,case,part,mode = sys.argv
    sys.exit(child(Path(path),case,part,mode))


def scan(text):
    assert MARKER not in text and not re.search(
        r"(?i)(?:lsv2_|sk-)[a-z0-9_-]{16,}|bearer\s+[a-z0-9._-]{16,}",text), "sensitive_marker"


async def remote(report):
    import c05
    from langsmith import Client
    if not await c05.verify(report):
        return False
    client = Client(auto_batch_tracing=False,timeout_ms=10000)
    try:
        project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
        data = [r.model_dump() async for r in client.runs.query(project_ids=[str(project.id)],
                trace_id=report["trace_id"],selects=c05.c01.FIELDS)]
        scan(json.dumps(data,default=str))
        if report["phases"].get("replan")==4:
            report["fault_markers"] = sum(d.get("name")=="C13.inject_after_response" for d in data)
            assert report["fault_markers"]==5
        return bool(data) and {str(d["id"]) for d in data if d["run_type"]=="llm"}=={
            c["id"] for c in report["calls"]}
    finally:
        client.close(timeout=10)


def html_check(directory,events):
    final = (directory/"final.html").read_text()
    assert final==(directory/"live.html").read_text()
    scan(final)
    assert "http-equiv=\"refresh\"" not in final and "<script" not in final.lower()
    version = next(e["data"]["version"] for e in events if e["kind"]=="finished")
    current = [e["data"] for e in events if e["kind"]=="review" and e["data"]["review_version"]==version]
    good = [r for r in current if r["decision"]=="通过"]
    cards = [c.split("</article>")[0] for c in final.split("<article>")[1:]]
    assert len(cards)==len(good)==len({r["work_id"] for r in good})
    for row in current:
        key = row["work_id"]
        matched = [c for c in cards if f"fixture · {key}</small>" in c]
        if row["decision"]!="通过":
            assert not matched
            continue
        card, = matched
        source = BASE+("work/"+key if key.startswith("W") else key[0]+"/"+key+".html")
        assert f'href="{source}"' in card
        assert row["reason"].strip() and escape(row["reason"]) in card and escape(row["evidence_note"]) in card
    return dict(version=version,passed=len(good),digest=sha256(final.encode()).hexdigest())


def group_keys(result):
    return sorted(sorted(m.key.work_id for m in g.members) for g in result.groups)


def score(folder,case,part,mode,out):
    from dev_platformsearcher.task_state import TaskState
    from dev_platformsearcher.work_store import WorkStore
    from dev_platformsearcher.deduplication import deduplicate, _decode
    events = lines(folder/"events.jsonl")
    def data(kind):
        return [e["data"] for e in events if e["kind"]==kind]
    assert not any(e["kind"]=="error" for e in events)
    assert [r["sequence"] for r in events if "sequence" in r]==list(range(1,1+sum("sequence" in r for r in events)))
    start, = [r for r in events if r["kind"]=="started"]
    end, = data("finished")
    task = TaskState.open(folder,start["task_id"])
    store = WorkStore(task)
    calls, = [r["calls"] for r in events if r["kind"]=="usage"]
    visits = lines(folder/"visits.jsonl")
    requests = lines(folder/"requests.jsonl")
    phases = Counter(x["phase"] for x in requests)
    attempts = lines(folder/"attempts.jsonl")
    network = lines(folder/"network.jsonl")
    saved = lines(folder/"saved.jsonl")
    plans = lines(folder/"plans.jsonl")
    reviews = data("review")
    used = task.progress().used
    live = mode=="live"
    out.update(task_id=task.task_id,trace_id=start["data"]["trace_id"],calls=calls,
               requests=len(requests) if live else 0,phases=dict(phases),reason=end["reason"],
               used=used,saved=len(saved),reviewed=len(reviews),roles=sorted({c["role"] for c in calls}),
               tokens=sum(c["total_tokens"] for c in calls) if live else None,langsmith=live)
    assert bool(out["trace_id"])==live and not (folder/"blocked").exists()
    assert len(requests)==len(calls)
    assert used==end["used"]==len(task.visited())==len(visits)
    assert not any(e["kind"]=="invalid" for e in events) or case=="T10"
    if end["reason"]!="terminated":
        assert end["pending"]==0 and len(reviews)==len(data("work"))
    if live:
        assert len(calls)<=LIMITS[case] and out["roles"]==["collector","orchestrator","reviewer"]
        out["verified"] = asyncio.run(remote(out))
        assert out["verified"], "trace_unverified"
    for file in folder.rglob("*"):
        if file.is_file() and "browser" not in file.parts and file.suffix in (".json",".jsonl",".html"):
            scan(file.read_text())
    out["html"] = html_check(task.directory,events)
    caps = {}
    for key in store.keys():
        cap, = store.captures(key)
        assert cap.source and cap.metadata
        caps[key.work_id] = cap
        for media in cap.media:
            with store.open_media(media.ref) as f:
                raw = f.read()
            assert raw and sha256(raw).hexdigest()==media.sha256
            if media.kind=="subtitle":
                assert raw.startswith(b"WEBVTT")
            if media.kind in ("image","cover","frame"):
                assert raw.startswith(b"\x89PNG")
                if case=="T03":
                    assert _decode(store,media) is not None
    if case=="T01":
        session, = lines(folder/"session.jsonl")
        assert session["closed"] and session["peak_managed_boundary"]<=2 and used==1
        if mode=="browser":
            assert (folder/"profile-ok").exists()
        out.update(session=session,profile=mode=="browser",desktop="NOT_VERIFIED")
    elif case=="T02":
        out["counts"] = [e["used"] for e in data("page")]
        assert out["counts"]==[1,2,2,3] and used==3 and end["reason"]=="budget"
        assert [x["key"] for x in visits]==["a01","a02","a07"] and len(reviews)==3
        assert not any("a19.html" in n["path"] for n in network)
    elif case=="T03":
        out["media"] = {k:dict(Counter(m.kind for m in c.media)) for k,c in caps.items()}
        m = out["media"]
        if part=="full":
            assert "video" in plans[0]["media"]
            out["full_video_saved"] = "video" in m["a03"]
            out["missing"] = caps["a03"].missing
            assert out["full_video_saved"] or "video" in out["missing"], "full_video_absent_without_notice"
        else:
            assert used==4 and set(caps)=={"a01","a04","a03","a22"}
            assert m["a01"]=={"image":1} and m["a04"]=={"image":2}
            assert all(m[k].get("frame",0)>=1 and m[k].get("cover")==1 for k in ("a03","a22"))
            assert m["a03"]["subtitle"]==1 and "subtitle" in caps["a22"].missing
            assert any(r["work_id"]=="a22" and "subtitle" in r["evidence_note"] for r in reviews)
            assert len(reviews)==4 and all(r["decision"]=="通过" for r in reviews)
    elif case=="T04":
        if part=="pixels":
            basic = deduplicate(store,compare_images=False)
            default = deduplicate(store)
            out.update(L1=group_keys(basic),L2=group_keys(default),
                       hints=[(h.left.work_id,h.right.work_id,h.reason) for h in default.hints])
            assert not default.unavailable and used==5
            assert out["L1"]==[["a01","a02"],["a04"],["a07"],["a19"]]
            assert out["L2"]==[["a01","a02","a04"],["a07"],["a19"]]
            assert any({a,b}=={"a01","a07"} for a,b,_ in out["hints"])
            assert all(caps[m.key.work_id].source in m.sources for g in default.groups for m in g.members)
            assert {r["work_id"] for r in reviews}=={"a01","a07","a19"} and out["html"]["passed"]==3
        else:
            assert len(deduplicate(store).groups)==3 and used==3
            out["L3"] = group_keys(deduplicate(store,by_project=True))
            assert out["L3"]==[["W001","W002"],["W003"]]
    elif case=="T05":
        assert [r["decision"] for r in reviews]==["通过","不通过","通过"]
        assert "作者未知" in reviews[-1]["evidence_note"]
        assert len(caps)==len(attempts)==3 and all(x["n"]==1 for x in attempts)
        assert "红色茶杯" in caps["W002"].metadata["description"]
    elif case=="T06":
        stage, = task.directory.glob("stage-*.html")
        assert stage.read_text().count("<article>")==1 and out["html"]["passed"]==2
        exported, = [e for e in events if e["kind"]=="reply" and "path" in e["data"]]
        assert exported["display_ns"] < saved[1]["ns"]
    elif case in ("T07","T08"):
        n = 80 if case=="T07" else 1
        assert len(plans)==2 and len(reviews)==2*n+1 and used==len(caps)==n+1
        historical = [w["capture_id"] for w in data("work") if w.get("historical")]
        assert historical==[r["capture_id"] for r in reviews[:n]]
        assert [r["capture_id"] for r in reviews[n:2*n]]==historical
        assert [r["review_version"] for r in reviews]==[1]*n+[2]*(n+1)
        assert reviews[-1]["decision"]=="通过" and len({v["key"] for v in visits})==n+1
        if case=="T07":
            out["remaining"] = [r["remaining"] for r in data("reply") if "remaining" in r]
            assert out["remaining"]==[20,20,70] and task.progress().limit==150
            assert all(x["decision"]=="通过" for x in reviews[:80])
            assert all(x["decision"]=="不通过" for x in reviews[80:160])
            assert out["html"]["passed"]==1
        else:
            assert "comments" not in plans[0]["fields"] and "comments" in plans[1]["fields"]
            assert "comments" not in caps["W001"].metadata and caps["W002"].metadata["comments"]
            assert "comments" in reviews[1]["evidence_note"] and all(r["decision"]=="通过" for r in reviews)
    elif case=="T09":
        out["attempts"] = dict(Counter(a["key"] for a in attempts))
        assert out["attempts"]=={"W001":3,"W002":3,"W003":1}
        assert len(lines(folder/"injections.jsonl"))==5 and phases["replan"]==4
        for k in ("W001","W002"):
            cuts = [x["chars"] for x in attempts if x["key"]==k]
            assert cuts[0]>cuts[1]>cuts[2]
        assert [r["decision"] for r in reviews]==["通过",None,"通过"]
        assert reviews[1]["exhausted"] and len(caps)==3 and out["html"]["passed"]==2
    elif case=="T10":
        fault, = [n for n in network if n["injected"]]
        if part.startswith("L"):
            wait, = [e["time_ns"] for e in events if e["kind"]=="activity" and e["data"]["action"]=="WAITING_FOR_USER"]
            restore, = [n for n in network if n["path"]=="restore"]
            assert network.index(restore)==network.index(fault)+1 and (folder/"early-denied").exists()
            assert any(wait<a["start"]<a["end"]<restore["ns"] for a in attempts)
            assert used==len(reviews)==3 and end["reason"]=="source_exhausted"
        else:
            assert network[-1]==fault and end["reason"]=="access_restricted" and used==len(reviews)==2
    elif case=="T11":
        assert [r["decision"] for r in reviews]==(["通过","不通过"] if part=="blue" else ["不通过","通过"])
        assert phases["review"]==2
        if part=="red":
            previous = folder.parent/"blue"
            prior = lines(previous/"events.jsonl")[0]["task_id"]
            assert task.task_id!=prior
            old = WorkStore(TaskState.open(previous,prior))
            assert len(old.keys())==2 and all("CASE_BLUE" in old.captures(k)[0].metadata["description"] for k in old.keys())
    elif case=="T12":
        assert end["reason"]==dict(budget="budget",exhaust="source_exhausted",zero="source_exhausted",stop="terminated")[part]
        if part=="stop":
            stop, = [e["sequence"] for e in events if e["kind"]=="termination_requested"]
            assert used==1 and not any(e["kind"]=="work" and e["sequence"]>stop for e in events)
        else:
            assert used==len(reviews)==2 and out["html"]["passed"]==(0 if part=="zero" else 2)
    elif case=="T14":
        assert sorted(out["roles"])==["collector","orchestrator","reviewer"]
        assert all(a["end"]<=b["start"] for a,b in zip(attempts,attempts[1:]))
        assert end["peak"]>1 and len(reviews)==used==20 and phases["select"]==4
        assert phases["replan"]==int(not live) and all(r["decision"]=="通过" for r in reviews)
        assert all(c["total_tokens"] is not None for c in calls)
        out.update(peak=end["peak"],tail_ms=(attempts[-1]["end"]-saved[-1]["ns"])/1e6,
                   tokens_by_role={r:sum(c["total_tokens"] for c in calls if c["role"]==r) for r in out["roles"]})
        assert out["tail_ms"]>=0


def crosscheck(batch):
    checked = {}
    for case in ("T05","T06","T08"):
        folder = batch/case/"main"
        ev = lines(folder/"events.jsonl")
        directory = folder/next(r["task_id"] for r in ev if r["kind"]=="started")
        for path in folder.rglob("*"):
            if path.is_file() and path.suffix in (".html",".json",".jsonl"):
                scan(path.read_text())
        checked[case] = html_check(directory,ev)
    assert [checked[k]["passed"] for k in ("T05","T06","T08")]==[2,2,2]
    return checked


def pending(case,mode):
    items = []
    if case in LIMITS and mode!="live":
        items.append("live_trace")
    if case=="T01":
        items.append("desktop_manual_login_focus_processes")
        if mode!="browser":
            items.append("persistent_profile")
    if case in ("T02","T03","T10") and mode=="offline":
        items.append("real_browser")
    if case in ("T03","T05","T06","T08","T09","T10","T13","T14"):
        items.append("manual_inspection")
    if case=="T10" and mode=="live":
        items.append("link_browser_L2_R1_R2")
    if case=="T14" and mode=="live":
        items.append("link_T09")
    if case=="T03" and mode=="live":
        items.append("link_full_video_check")
    return items


def run_case(batch,case,mode,rescore=False):
    directory = batch/case
    directory.mkdir(exist_ok=True)
    result = dict(case=case,mode=mode,pending=pending(case,mode),parts={})
    parts = PARTS.get(case,("main",))
    if mode=="live" and case in ("T03","T10"):
        parts = parts[:1]
    for part in parts:
        folder = directory/part
        row = result["parts"][part] = {}
        try:
            if case=="T13":
                row["compared"] = crosscheck(batch)
            else:
                if not rescore:
                    folder.mkdir()
                    execute(folder,case,part,mode)
                elif not (folder/"events.jsonl").exists():
                    raise FileNotFoundError("missing_events")
                score(folder,case,part,mode,row)
                ev = lines(folder/"events.jsonl")
                row["workflow_ms"] = round((next(x["time_ns"] for x in ev if x["kind"]=="finished")-
                                  next(x["time_ns"] for x in ev if x["kind"]=="started"))/1e6,2)
            row["status"] = "PASS"
        except Exception as exc:
            import traceback
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            row.update(status="FAIL" if isinstance(exc,AssertionError) else "NOT_VERIFIED",
                       error=type(exc).__name__,line=frame.lineno)
            if isinstance(exc,AssertionError) and str(exc) in (
                    "full_video_absent_without_notice","sensitive_marker","trace_unverified"):
                row["check"] = str(exc)
            if mode=="live":
                break
        finally:
            print(case,part,row.get("status"),row.get("check",row.get("line","")),flush=True)
            if mode=="live":
                row["reserved"] = sum(x.get("batch")==batch.name and x["case"]==case and x["part"]==part for x in lines(ROOT/"live-requests.jsonl"))
    states = {r["status"] for r in result["parts"].values()}
    result["automated"] = "FAIL" if "FAIL" in states else "NOT_VERIFIED" if "NOT_VERIFIED" in states else "PASS"
    result["acceptance"] = "NOT_VERIFIED" if result["automated"]=="PASS" and result["pending"] else result["automated"]
    write(directory/"report.json",result)
    return result


def run(batch,mode,cases,rescore=False):
    results = {}
    for case in cases:
        result = run_case(batch,case,mode,rescore)
        results[case] = {k:v for k,v in result.items() if k!="parts"}
        results[case]["requests"] = sum(x.get("reserved",0) for x in result["parts"].values())
        write(batch/"summary.json",dict(mode=mode,rows=results,
            real_requests=sum(x["requests"] for x in results.values()),
            automated=Counter(r["automated"] for r in results.values()),
            acceptance=Counter(r["acceptance"] for r in results.values())))
    return int(any(x["automated"]!="PASS" for x in results.values()))


def manifest(batch,mode,cases,name="manifest.json"):
    files = [Path(__file__),CODE/"uv.lock",CODE/"tests/c11.py",CODE/"tests/c05.py",
             CODE/"fixtures/browser-pilot/evaluator/sha256.txt",*(CODE/"src/dev_platformsearcher").glob("*.py")]
    write(batch/name,dict(time_ns=time.time_ns(),commit=subprocess.check_output(["git","-C",str(CODE),"rev-parse","HEAD"],
          text=True).strip(),sha256={f.name:sha256(f.read_bytes()).hexdigest() for f in files},
          cases=cases,mode=mode,limits=LIMITS,backend="browser-use"))


def main():
    if not __debug__:
        raise RuntimeError("assertions required")
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--offline",action="store_true")
    modes.add_argument("--browser",action="store_true")
    modes.add_argument("--live",choices=LIMITS,metavar="ROW")
    modes.add_argument("--rescore",type=Path,help="read offline CLI evidence only")
    parser.add_argument("--retry-failed",action="store_true",help="one failed --live row, separate lock")
    parser.add_argument("--only",nargs="+",choices=CASES)
    args = parser.parse_args()
    if args.retry_failed and args.live not in RETRY:
        parser.error("retry requires --live T05, T08 or T11")
    if args.live and args.only:
        parser.error("only one live row at a time")
    mode = "live" if args.live else "browser" if args.browser else "offline"
    cases = [args.live] if args.live else args.only or (["T01","T02","T03","T10"] if args.browser else list(CASES))
    if args.browser and not set(cases)<={"T01","T02","T03","T10"}:
        parser.error("browser rows: T01 T02 T03 T10")
    if args.rescore:
        batch = args.rescore.resolve()
        if batch.parent!=ROOT or not batch.name.startswith("offline-") or not batch.is_dir():
            parser.error("expected C13 offline directory")
        return run(batch,"offline",cases,True)
    if "T13" in cases:
        cases = [k for k in CASES if k in set(cases)|{"T05","T06","T08"}]
    if args.browser or args.live in ("T03","T10"):
        import c07
        command,display = c07.display_command(mode,[sys.executable,"-B",str(Path(__file__).resolve()),*sys.argv[1:]])
        if display=="xvfb":
            os.execvp(command[0],command)
    if args.live:
        import c01
        c01.setup(SimpleNamespace(offline=False,readback=False))
    batch = ROOT/(mode+"-"+uuid4().hex)
    batch.mkdir(parents=True)
    print("BATCH",batch,flush=True)
    if args.live:
        suffix = ".live.lock"
        if args.retry_failed:
            case = args.live
            prior = ROOT/(ROOT/(case+suffix)).read_text().strip()
            assert prior.parent==ROOT and prior.name.startswith("live-")
            report = json.loads((prior/case/"report.json").read_text())
            assert report["case"]==case and report["mode"]=="live" and report["automated"]=="FAIL"
            ledger = lines(ROOT/"live-requests.jsonl")
            assert Counter(x["case"] for x in ledger if not x.get("retry"))==INITIAL
            assert not any(x["case"]==case and x.get("retry") for x in ledger)
            assert len(ledger)+LIMITS[case]<=RETRY_CAP
            dump = dict(batch=prior.name,prior_requests=RETRY[case],before=len(ledger),
                        cap=RETRY_CAP,transfer=RETRY_CAP-72)
            write(batch/"prior.json",dump)
            suffix = ".retry.lock"
        with (ROOT/(args.live+suffix)).open("x") as lock:
            lock.write(batch.name)
    manifest(batch,mode,cases)
    return run(batch,mode,cases)


if __name__=="__main__":
    sys.exit(main())
