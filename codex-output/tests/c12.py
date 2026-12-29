"""Conditional Browser Use benchmark. Run --offline or --live --first; never auto-expand live."""
import argparse
import asyncio
import csv
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import queue
import re
import signal
import statistics
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(CODE/"src"))
ROOT = CODE.parent/".scratch/tmp/c12"
SITE = CODE/"fixtures/browser-pilot/site"
BASE = "https://scout.invalid/"
PAGES = (("a01","a14","a02"),("a04","a19"))
IDS = ("a01","a02","a04","a19")
COMMON = ("在 fixture 收集构成系列图片，排除外部推广。图集算一件。预览不显示颜色，"
          "收集所有非推广候选，逐件根据图片审核。无需额外字段、工具或技能。")
V1 = COMMON+"保留至少一张图左半边有黄色大方块的作品。"
V2 = COMMON+"只保留所有图片左半边都没有黄色大方块的作品。"
PHASES = ("plan","select","review")
CAP = {"stable":7,"change":10}
stamp = time.monotonic_ns


def dump(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2))


def record(path,**data):
    with path.open("a") as f:
        print(json.dumps(data,ensure_ascii=False),file=f)


def rows(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def protocol(batch):
    return json.loads((batch/"manifest.json").read_text()).get("protocol","v1")


def ledger_path(batch, live):
    if not live:
        return batch/"simulated.jsonl"
    version = protocol(batch)
    return ROOT/{"v1":"live-requests.jsonl","v2":"live-requests-v2.jsonl","v3":"live-requests-v3.jsonl"}[version]


def reserve(path, name, pair, cap, batch=None):
    """Charge before transport, including failed sends. A crash cannot restore quota."""
    import fcntl
    with path.open("a+") as ledger:
        fcntl.flock(ledger,fcntl.LOCK_EX)
        ledger.seek(0)
        used = [json.loads(line) for line in ledger]
        # One charged planning failure before the intact 34-request first pair.
        # Reallocate one unused C11 request (26/32); later pairs stay at 34 each.
        extra = int(path.name not in ("live-requests-v2.jsonl","live-requests-v3.jsonl") and bool(used) and used[0].get("ns")==1798466004831386354
                    and used[0]["name"]=="1-stable-single" and used[0]["pair"]==1)
        if (pair not in (1,2,3) or len(used)>=102+extra or
                sum(x["pair"]==pair for x in used)>=34+(extra if pair==1 else 0) or
                sum(x["name"]==name and x.get("batch")==batch for x in used)>=cap):
            raise RuntimeError("C12_request_limit")
        print(json.dumps(dict(name=name,pair=pair,batch=batch,ns=time.time_ns())),file=ledger,flush=True)
        os.fsync(ledger.fileno())


class Endpoint:
    def __init__(self,root,live):
        self.root,self.live = root,live
        self.pair, self.task, self.arm = root.name.split("-")
        self.lock = threading.Lock()

    def record(self,req):
        import c05
        if self.live and req.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
            return None
        if req.method!="POST" or str(req.url)!=os.environ["OPENAI_BASE_URL"]+"/chat/completions":
            raise RuntimeError("unexpected_endpoint")
        body = json.loads(req.content)
        messages = body["messages"]
        content = messages[-1]["content"]
        text = content[0]["text"] if isinstance(content,list) else content
        phase = "plan" if "仅规划本次采集" in text else "review" if "材料：" in text else "select"
        # No delegated models or unpaired tools may enter either arm.
        if (body.get("tools") or body.get("enable_thinking") is not False
                or body.get("model")!=c05.c01.MODEL.partition(":")[2]):
            raise RuntimeError("model_or_tools_not_matched")
        with self.lock:
            try:
                reserve(ledger_path(self.root.parent,self.live),
                        self.root.name,int(self.pair),CAP[self.task],self.root.parent.name)
            except RuntimeError:
                (self.root/"blocked").touch()
                raise
            record(self.root/"inputs.jsonl",phase=phase,ns=stamp(),chars=len(str(messages)),
                   system=sha256(str(messages[:-1]).encode()).hexdigest(),
                   user=sha256(str(content).encode()).hexdigest(),tools=[],
                   options={k:body.get(k) for k in ("model","temperature","max_tokens","max_completion_tokens","enable_thinking")})
        if self.live:
            return None
        if phase=="plan":
            answer = dict(platforms=["fixture"],queries=["构成系列"],exclude=["外部推广"],
                          media=["image"],full_video=False,fields=[],skill=None)
        elif phase=="select":
            answer = dict(indices=[int(i) for i in json.loads(text.splitlines()[-1])])
        else:
            assert len(content)>=2 and all(x["type"]=="image_url" for x in content[1:])
            key = json.loads(text.split("材料：",1)[1])["work_id"]
            yellow = key in ("a01","a04")
            answer = dict(decision="通过" if yellow!=(V2 in text) else "不通过",
                          reason="左侧有黄色方块" if yellow else "左侧无黄色方块",evidence_note="")
        return c05.response(req,answer,len(str(messages)))


def single_service(base):
    """One agent and one chat model. Only the task lifecycle/IO and bounded operations are shared."""
    from langchain.agents import create_agent
    from langchain_core.messages import SystemMessage
    from dev_platformsearcher import collector, reviewer, models
    from dev_platformsearcher.orchestrator import _check_openai_endpoint
    from dev_platformsearcher.task_planning import TaskPlanner
    from dev_platformsearcher.collection import Exploration
    from dev_platformsearcher.review_execution import ReviewExecutor
    from dev_platformsearcher.review_replanning import ReviewRecovery
    from dev_platformsearcher.work_store import WorkStore
    from dev_platformsearcher.deduplication import deduplicate

    class Brain:
        # Reuse request/validation functions only. No TaskPlanner or Exploration instance.
        skills = ()
        def __init__(self,cfg,on_call):
            model = models.create_model("orchestrator",cfg.models,
                     on_call=lambda c:on_call(replace(c,role="single")))
            _check_openai_endpoint(model)
            model.metadata = {**model.metadata,"agent_role":"single"}
            self.agent = create_agent(model,tools=[],name="single")
            self.seen = set()

        async def ainvoke(self,payload,**kwargs):
            if isinstance(payload,list):  # One-work evidence from ReviewExecutor.
                return (await self.agent.ainvoke({"messages":payload}))["messages"][-1]
            prompt = SystemMessage(content="你是独立采集助手。你负责规划、选择与逐件审核，按当前阶段指令返回结果，不委派。")
            return await self.agent.ainvoke({"messages":[prompt,*payload["messages"]]})

        def invoke(self,payload,**kwargs):
            prompt = collector._PROMPT.replace("你是 Collector。","你是独立采集助手，当前阶段负责选择。")
            return self.agent.invoke({"messages":[SystemMessage(content=prompt),*payload["messages"]]})

        async def plan(self,task,platforms,exclude):
            state = task.progress()
            request = TaskPlanner._request(self,state,platforms,exclude)
            return TaskPlanner._finish(self,task,state,platforms,exclude,await self.ainvoke(request))

        async def select(self,page,instruction,direction):
            # Same preview filter, integer schema and parser, bound to this one graph.
            proxy = SimpleNamespace(agent=self,direction=direction,seen=self.seen)
            return await asyncio.to_thread(Exploration._select,proxy,instruction,page)

    class Serial(base):
        @classmethod
        def create(cls,task,config,*,backend,trace,on_call):
            assert backend=="browser-use"
            brain = Brain(config,on_call)
            store = WorkStore(task)
            evidence = ReviewExecutor(store,dict(model=brain,system_prompt=reviewer._PROMPT.replace(
                "你是 Reviewer。","你是独立采集助手，当前阶段负责审核。")),config.review)
            service = cls(store,None,None,ReviewRecovery(evidence,brain),trace=trace)
            service.brain = brain
            return service

        async def decide(self,cap,version,historical):
            self._queued = 1
            self._peak = max(self._peak,1)
            self._emit("work",capture_id=cap.id,platform=cap.key.platform,
                       work_id=cap.key.work_id,historical=historical)
            self._activity("single","reviewing",capture_id=cap.id)
            result = await self.recovery.review(cap,version,trace_id=self._trace_id)
            self._queued = 0
            self._reviewed += 1
            self._passed += int(result.decision=="通过")
            self._emit("review",capture_id=cap.id,platform=cap.key.platform,work_id=cap.key.work_id,
                       review_version=version,attempt=result.attempt,decision=result.decision,
                       reason=result.reason,evidence_note=result.evidence_note,exhausted=result.exhausted)

        async def _phase(self,source):
            self._activity("single","planning")
            plan = await self.brain.plan(self.task,self._platforms,self._exclusions)
            version = plan.snapshot.requirement.version
            if self._history:
                assert self._history=="all"
                self._history = ()
                for group in deduplicate(self.store).groups:
                    await self.decide(group.representative,version,True)
            while not self.stopping and self.task.progress().remaining:
                self._activity("single","exploring")
                self._fetch = asyncio.ensure_future(source(plan.queries[0]))
                try:
                    page = await self._fetch
                except asyncio.CancelledError:
                    if self.stopping and not asyncio.current_task().cancelling():
                        break
                    raise
                finally:
                    self._fetch = None
                if page is None:
                    return "source_exhausted"
                self._activity("single","collecting")
                instruction = plan.collector_instruction(self.task)
                chosen = await self.brain.select(page,instruction,plan.queries[0])
                for i,item in enumerate(page):
                    if self.stopping or not self.task.progress().remaining:
                        break
                    if i not in chosen or item.promoted or item.key in self.brain.seen:
                        continue
                    self.brain.seen.add(item.key)
                    cap = await asyncio.to_thread(item.load_detail,instruction)
                    if any(g.representative.key==cap.key for g in deduplicate(self.store).groups):
                        await self.decide(cap,version,False)
                self._emit("page",saved=len(self.store.keys()),candidates=len(chosen))
            return "terminated" if self.stopping else "budget"
    return Serial


def setup(root,live,scenario,arm):
    import c11
    from dev_platformsearcher import cli
    stack = c11.STACK
    def override(obj,name,new):
        stack.enter_context(patch.object(obj,name,new))
    # C11 station, CDP, mock and credential setup only. All writes and caps are C12-local.
    override(c11,"ROOT",ROOT)
    override(c11,"Endpoint",Endpoint)
    override(c11,"samples",lambda case:PAGES)
    c11.setup(root,"live" if live else "offline",scenario,False)
    os.environ["MPS_BROWSER_PROFILE"] = "c12-"+uuid4().hex
    # Install model hooks in the same worker thread as production graph construction.
    create = cli._build_service
    def configured(*args):
        _install_hooks(root,scenario,arm,override)
        return create(*args)
    override(cli,"_build_service",configured)


def _install_hooks(root,scenario,arm,override):
    from dev_platformsearcher import cli, intervention, models
    from dev_platformsearcher.work_store import WorkStore
    from langchain_openai import ChatOpenAI
    from dev_platformsearcher import task_planning as planning
    hint = ('\n本实验严格返回七字段 JSON。platforms=["fixture"]，queries 为非空中文搜索短语数组，'
            'exclude 必须原样填 ["外部推广"]，禁止英文翻译、同义替换和添加条件。'
            'media=["image"]，full_video=false，fields=[]，skill=null。')
    override(planning,"_INSTRUCTIONS",planning._INSTRUCTIONS+hint)
    validate = planning.TaskPlanner._finish
    def checked(*args,**kwargs):
        try:
            return validate(*args,**kwargs)
        except planning.PlanningError as exc:
            record(root/"planning-errors.jsonl",reason=str(exc))
            raise
    override(planning.TaskPlanner,"_finish",checked)
    factory = models.init_chat_model
    def build(*a,**kw):
        kw.update(extra_body={"enable_thinking":False},temperature=0,max_tokens=1024,
                  max_retries=0,timeout=60)
        model = factory(*a,**kw)
        record(root/"models.jsonl",role=kw["metadata"]["agent_role"] if arm=="multi" else "single")
        return model
    override(models,"init_chat_model",build)
    # Browser execution is supplied by the shared CLI. No model-side tools in either arm.
    override(ChatOpenAI,"bind_tools",lambda self,*args,**kw:self)
    finish = models._UsageObserver.on_llm_end
    def usage(self,response,*,run_id,**kw):
        meta = response.generations[0][0].message.usage_metadata or {}
        record(root/"usage.jsonl",run=str(run_id),ns=stamp(),
               input=meta.get("input_tokens"),output=meta.get("output_tokens"),
               cached=(meta.get("input_token_details") or {}).get("cache_read"))
        return finish(self,response,run_id=run_id,**kw)
    override(models._UsageObserver,"on_llm_end",usage)
    save = WorkStore.save
    def saved(self,*a,**kw):
        cap = save(self,*a,**kw)
        record(root/"saves.jsonl",id=cap.id,ns=stamp())
        return cap
    override(WorkStore,"save",saved)
    if arm=="single":
        override(intervention,"Intervention",single_service(intervention.Intervention))
    if scenario=="change":
        pages = cli.browser_pages
        @asynccontextmanager
        async def gated(args,service,cfg):
            async with pages(args,service,cfg) as fetch:
                async def get(direction):
                    if service.task.progress().requirement.version==1 and len(service.store.keys())>=2:
                        start = stamp()
                        try:
                            await asyncio.Future()  # Cancelled by the ordinary revise command.
                        finally:
                            record(root/"gate.jsonl",start=start,end=stamp())
                    return await fetch(direction)
                yield get
        override(cli,"browser_pages",gated)


def child(root,live):
    from dev_platformsearcher.cli import main
    pair,scenario,arm = root.name.split("-")
    return main([V1,"--browser-url",BASE+"page0","--platform","fixture","--backend","browser-use",
                 "--root",str(root),"--limit","4","--json","--dev"],
                worker_setup=partial(setup,root,live,scenario,arm))


def elapsed(end,start):
    return round((end-start)/1e6,3) if end is not None and start is not None else None


def execute(root,live,report):
    """External CLI observer. Only use this parent's monotonic clock for user latency."""
    cmd = [sys.executable,"-B",str(Path(__file__).resolve()),"--child",str(root),str(int(live))]
    messages = queue.Queue()
    submitted = stamp()
    with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,
                          start_new_session=True) as proc:
        def listen():
            for line in proc.stdout:
                if line.startswith("{"):
                    messages.put((stamp(),json.loads(line)))
            messages.put((stamp(),None))
        threading.Thread(target=listen,daemon=True).start()
        events,old = [],set()
        changed = start = first = passed = terminal = ready = reply = effective = processing = new = None
        final = None
        try:
            while True:
                if stamp()-submitted>300_000_000_000:
                    raise TimeoutError("round_timeout")
                if terminal and not ready and final and final.is_file() and final.read_bytes():
                    ready = stamp()
                try:
                    now,row = messages.get(timeout=.01 if terminal else 1)
                except queue.Empty:
                    continue
                if row is None:
                    break
                row["observed_ns"] = now
                events.append(row)
                record(root/"events.jsonl",**row)
                kind,d = row["kind"],row.get("data",{})
                if kind=="started":
                    report.update(task_id=row["task_id"],trace_id=d.get("trace_id"))
                    final = root/row["task_id"]/"final.html"
                if kind=="activity" and d.get("action")=="planning":
                    start = start or now
                if kind=="review" and d["decision"] in ("通过","不通过") and d["reason"].strip():
                    first = first or now
                    if d["decision"]=="通过":
                        passed = passed or now
                    if d["review_version"]==2:
                        new = new or now
                    else:
                        old.add(d["work_id"])
                        if len(old)==2 and report["scenario"]=="change" and changed is None:
                            changed = stamp()
                            proc.stdin.write("revise "+json.dumps(dict(requirement=V2,history="all"),
                                                                 ensure_ascii=False)+"\n")
                            proc.stdin.flush()
                if kind=="change_requested":
                    processing = now
                if kind=="reply" and row["command"]==1 and d.get("kind")=="change_requested":
                    reply = now
                if kind=="requirement_changed":
                    effective = now
                if kind=="finished":
                    terminal = now
                if kind in ("invalid","error"):
                    report["cli_error"] = row.get("error")
            report["exit_code"] = proc.wait(timeout=10)
            if terminal and not ready and final and final.is_file() and final.read_bytes():
                ready = stamp()
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid,signal.SIGKILL)
            report["exit_ms"] = elapsed(stamp(),submitted)
            report["timing_ms"] = dict(start=elapsed(start,submitted),first=elapsed(first,submitted),
                first_pass=elapsed(passed,submitted),change_sent=elapsed(changed,submitted),
                change_processing=elapsed(processing,changed),change_response=elapsed(reply,changed),
                change_effective=elapsed(effective,changed),first_new=elapsed(new,changed),
                total=elapsed(ready,submitted))
            limits = dict(start=5000,first=30000)
            if report["scenario"]=="change":
                limits["change_response"] = 3000
            report["thresholds"] = {k:(None if report["timing_ms"][k] is None else
                                       report["timing_ms"][k]<=v) for k,v in limits.items()}
    assert report["exit_code"]==0 and ready and first and start and "cli_error" not in report
    if report["scenario"]=="change":
        assert changed and processing and reply and effective and new
    return events


def expected(change):
    with (SITE.parent/"evaluator/labels.csv").open() as f:
        gold = {r["id"]:r["eligible"]=="1" for r in csv.DictReader(f)}
    assert len({gold[k] for k in IDS[:2]})==2
    return {f"{v}:{k}":("通过" if gold[k]==(v==1) else "不通过")
            for v,keys in ([(1,IDS[:2]),(2,IDS)] if change else [(1,IDS)]) for k in keys}


def score(root,r,events):
    from dev_platformsearcher.task_state import TaskState
    from dev_platformsearcher.work_store import WorkStore
    from collections import Counter
    single,change = r["arm"]=="single",r["scenario"]=="change"
    task = TaskState.open(root,r["task_id"])
    store = WorkStore(task)
    target = expected(change)
    calls, = [e["calls"] for e in events if e["kind"]=="usage"]
    r["calls"] = calls
    roles = [e["role"] for e in rows(root/"models.jsonl")]
    assert sorted(roles)==(["single"] if single else ["collector","orchestrator","reviewer"])
    assert set(roles)=={c["role"] for c in calls}
    inputs = rows(root/"inputs.jsonl")
    usage = {e["run"]:e for e in rows(root/"usage.jsonl")}
    assert len(inputs)==len(calls)==len(usage)==CAP[r["scenario"]]
    assert not (root/"blocked").exists()
    assert Counter(x["phase"] for x in inputs)==dict(plan=1+change,select=2,review=len(target))
    r["inputs"] = {p:[x["user"] for x in inputs if x["phase"]==p] for p in PHASES}
    r["options"] = inputs[0]["options"]
    assert all(x["options"]==r["options"] and not x["tools"] for x in inputs)
    # Single calls are serial and callbacks ordered. Concurrent role identity comes from run IDs.
    stages = {}
    for i,c in enumerate(calls):
        u = usage[c["id"]]
        if single:
            assert u["ns"]>=inputs[i]["ns"] and (i+1==len(inputs) or u["ns"]<=inputs[i+1]["ns"])
        stage = inputs[i]["phase"] if single else c["role"]
        stages.setdefault(stage,[]).append(dict(ms=c["duration_ms"],total=c["total_tokens"],
                                               **{k:u[k] for k in ("input","output","cached")}))
    def sum_known(seq):
        values = list(seq)
        return None if None in values else round(sum(values),3)
    r["stages"] = {s:dict(requests=len(items),**{k:sum_known(x[k] for x in items)
                   for k in ("ms","input","output","cached","total")}) for s,items in stages.items()}
    r["tokens"] = sum_known(c["total_tokens"] for c in calls)
    r["tokens_mock"] = not r["live"]
    r["roles"] = roles
    r["requests"] = len(calls) if r["live"] else 0
    assert bool(r["trace_id"])==r["live"]
    gates = rows(root/"gate.jsonl")
    assert len(gates)==int(change)
    r["gate_ms"] = elapsed(gates[0]["end"],gates[0]["start"]) if gates else None
    reviews = [e for e in events if e["kind"]=="review"]
    work = [e for e in events if e["kind"]=="work"]
    last, = [e["data"] for e in events if e["kind"]=="finished"]
    changes = [e["data"] for e in events if e["kind"]=="requirement_changed"]
    assert len(changes)==int(change) and all(d["used"]==d["remaining"]==2 for d in changes)
    r["peak"] = last["peak"]
    saves = rows(root/"saves.jsonl")
    r["timing_ms"]["tail"] = elapsed(reviews[-1]["observed_ns"],saves[-1]["ns"])
    ops = json.loads((task.directory/"operations.json").read_text())
    assert list(ops)==["browser-use"] and all(not o["error"] for o in ops["browser-use"])
    r["operations"] = len(ops["browser-use"])
    network = [n["path"] for n in rows(root/"network.jsonl") if n["path"]]
    r["network"] = network
    assert network==["page0","a/a01.html","a/a02.html","page1","a/a04.html","a/a19.html"]
    assert last["reason"]=="budget" and task.progress().limit==task.progress().used==4
    assert tuple(k.work_id for k in task.visited())==IDS and len(saves)==4
    assert [e["data"]["work_id"] for e in work]==[s.split(":")[1] for s in target]
    assert sum(bool(e["data"].get("historical")) for e in work)==2*change
    actual,assets,notes = {},{},{}
    for key in store.keys():
        k = key.work_id
        cap, = store.captures(key)
        assert cap.source==BASE+"a/"+k+".html" and cap.metadata["work_id"]==k
        assert cap.metadata["title"] and cap.metadata["description"] and not cap.missing
        assert len(cap.media)==(2 if k=="a04" else 1)
        assets[k] = []
        for m in cap.media:
            with store.open_media(m.ref) as f:
                b = f.read()
            assert m.kind=="image" and b.startswith(b"\x89PNG") and sha256(b).hexdigest()==m.sha256
            assets[k].append(m.sha256)
        for a in store.reviews(key):
            identity = f"{a.version}:{k}"
            assert identity not in actual and a.attempt==1 and not a.error
            assert a.capture_id==cap.id and a.reason.strip() and a.decision in ("通过","不通过")
            event, = [e["data"] for e in reviews if e["data"]["work_id"]==k and
                      e["data"]["review_version"]==a.version]
            assert (event["decision"],event["reason"],event["evidence_note"],event["capture_id"])==(
                    a.decision,a.reason,a.evidence_note,cap.id)
            actual[identity] = a.decision
            notes[identity] = dict(reason=a.reason,evidence_note=a.evidence_note)
    assert set(actual)==set(target) and len(reviews)==len(actual)
    html = (task.directory/"final.html").read_text()
    current = str(1+change)+":"
    delivered = [key for key in actual if key.startswith(current) and actual[key]=="通过"]
    assert html.count("<article>")==len(delivered)
    for key in delivered:
        url = BASE+"a/"+key.split(":")[1]+".html"
        card, = [s.split("</article>")[0] for s in html.split("<article>")[1:] if url in s.split("</article>")[0]]
        assert all(escape(v) in card for v in notes[key].values())
    valid = sum(target[k]=="通过" for k in delivered)
    r.update(assets=assets,labels=target,decisions=actual,notes=notes,
             mismatches=[k for k in target if actual[k]!=target[k]],valid=valid,
             per_valid_ms=r["timing_ms"]["total"]/valid if valid else None,
             per_valid_tokens=r["tokens"]/valid if valid and r["tokens"] is not None else None,
             candidate_recall=1.0,candidate_precision=sum(v=="通过" for v in target.values())/len(target))
    if r["live"]:
        import c05
        assert asyncio.run(c05.verify(r)), "trace_not_verified"
        r["remote_linked"] = True


def one(batch,scenario,arm,pair,live):
    root = batch/f"{pair}-{scenario}-{arm}"
    root.mkdir()
    report = dict(protocol=protocol(batch),pair=pair,scenario=scenario,arm=arm,live=live,result="NOT_VERIFIED")
    try:
        events = execute(root,live,report)
        score(root,report,events)
        report["result"] = "QUALITY_MISMATCH" if report["mismatches"] else "PASS"
        return report
    except BaseException as e:
        report["error"] = type(e).__name__
        raise
    finally:
        ledger = ledger_path(batch,live)
        report["reserved"] = sum(x["name"]==root.name and x.get("batch")==batch.name for x in rows(ledger))
        dump(root/"report.json",report)
        record(batch/"rounds.jsonl",**report)
        print(root.name,report["result"],report.get("thresholds"),report["reserved"],flush=True)


def has_note(value):
    # Only discard whole boilerplate statements. A specific limitation must survive.
    text = re.sub(r"[\s。！!，,；;：:、.]+","",value)
    return bool(text) and not re.fullmatch(
        r"(?:无(?:提示|证据提示)?|(?:仅)?(?:依据|根据|基于)(?:所)?(?:提供的)?(?:图片|图像|画面)(?:进行|作出)?(?:判定|判断))",text)


def compare(a,b):
    assert a["arm"]=="single" and b["arm"]=="multi"
    checks = {k:a[k]==b[k] for k in ("assets","labels","network","decisions","options")}
    checks["evidence"] = a["inputs"]["review"]==b["inputs"]["review"]
    checks["gold"] = not a["mismatches"] and not b["mismatches"]
    present = has_note if a.get("protocol") in ("v2","v3") else bool
    checks["notes"] = all(present(a["notes"][k]["evidence_note"])==present(b["notes"][k]["evidence_note"])
                          for k in a["notes"])
    equal = all(checks.values())
    result = dict(pair=a["pair"],scenario=a["scenario"],equal=equal,checks=checks,
                  live=a["live"],manual_reason_review="pending" if a["live"] else "mock")
    if equal:
        result.update(delta_ms=round(b["timing_ms"]["total"]-a["timing_ms"]["total"],3),
                      ratio=b["timing_ms"]["total"]/a["timing_ms"]["total"],
                      delta_tokens=b["tokens"]-a["tokens"] if None not in (b["tokens"],a["tokens"]) else None)
    return result


def summary(batch,previous):
    runs = rows(batch/"rounds.jsonl")
    if previous:
        runs = rows(previous/"rounds.jsonl")+runs
    version = protocol(batch)
    assert all(r.get("protocol","v1")==version for r in runs)
    pairs = []
    def stats(v):
        return dict(n=len(v),mean=statistics.mean(v),median=statistics.median(v),min=min(v),max=max(v),
                    stdev=statistics.stdev(v) if len(v)>1 else None)
    metrics = {}
    alerts = []
    for scenario in CAP:
        valid = []
        for i in (1,2,3):
            items = {r["arm"]:r for r in runs if r["pair"]==i and r["scenario"]==scenario}
            if len(items)!=2 or any(r["result"]=="NOT_VERIFIED" for r in items.values()):
                continue
            pair = compare(items["single"],items["multi"])
            pairs.append(pair)
            if pair["equal"]:
                valid.append(pair)
        if valid:
            diffs = [p["delta_ms"] for p in valid]
            metrics[scenario+"-paired-ms"] = stats(diffs)
            if min(diffs)<0<max(diffs):
                alerts.append(scenario+" direction_changed")
        for arm in ("single","multi"):
            subset = [r for r in runs if r["scenario"]==scenario and r["arm"]==arm and
                      r["result"]=="PASS" and any(p["pair"]==r["pair"] for p in valid)]
            if not subset:
                continue
            for key in ("start","first","total","change_response","tail","tokens","valid"):
                values = [r["timing_ms"].get(key,r.get(key)) for r in subset]
                if None not in values:
                    stat = metrics[f"{scenario}-{arm}-{key}"] = stats(values)
                    if key=="total" and stat["stdev"] and stat["stdev"]/stat["mean"]>.2:
                        alerts.append(scenario+" "+arm+" CV>20%")
    info = dict(protocol=version,backend="browser-use",conditional=True,pairs=pairs,rounds=len(runs),
                equal_pairs=sum(p["equal"] for p in pairs),statistics=metrics,alerts=alerts,
                thresholds={k:[r.get("thresholds",{}).get(k) for r in runs] for k in ("start","first","change_response")},
                reserved=sum(r["reserved"] for r in runs),real_requests=sum(r["reserved"] for r in runs if r["live"]))
    prior = (previous or batch)/"prior.json"
    info["prior_reserved"] = json.loads(prior.read_text())["reserved"] if prior.exists() else 0
    info["charged_including_failure"] = info["reserved"]+info["prior_reserved"]
    info["timing_failures"] = [dict(pair=r["pair"],scenario=r["scenario"],arm=r["arm"],metric=k,
                                    ms=r["timing_ms"][k]) for r in runs
                                   for k,v in r.get("thresholds",{}).items() if v is False]
    info["protocol_complete"] = (len(runs)==2*len(pairs) and all(p["equal"] for p in pairs))
    dump(batch/"summary.json",info)
    return info


def manifest(live):
    files = [Path(__file__).resolve(),CODE/"tests/c11.py",CODE/"tests/c05.py",CODE/"uv.lock",
             SITE.parent/"evaluator/labels.csv",SITE.parent/"evaluator/sha256.txt",
             *sorted((CODE/"src/dev_platformsearcher").glob("*.py"))]
    for line in (SITE.parent/"evaluator/sha256.txt").read_text().splitlines():
        checksum,name = line.split()
        if Path(name).stem.split("-")[0] in (*IDS,"a14"):
            assert sha256((SITE/name).read_bytes()).hexdigest()==checksum
    return dict(live=live,backend="browser-use",conditional=True,python=sys.version.split()[0],
                commit=subprocess.check_output(["git","-C",str(CODE),"rev-parse","HEAD"],text=True).strip(),
                files={str(f.relative_to(CODE)):sha256(f.read_bytes()).hexdigest() for f in files},
                tasks=[V1,V2],batches=PAGES,budget=4,tools=[],thinking=False,temperature=0,
                max_output=1024,max_retries=0,timeout=60)


def main():
    if not __debug__:
        raise RuntimeError("assertions required")
    if sys.argv[1:2]==["--child"]:
        return child(Path(sys.argv[2]),bool(int(sys.argv[3])))
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline",action="store_true")
    mode.add_argument("--live",action="store_true")
    versions = parser.add_mutually_exclusive_group()
    for name in ("v2","v3"):
        versions.add_argument("--"+name,action="store_const",dest="version",const=name,help="isolated 102-request protocol")
    step = parser.add_mutually_exclusive_group()
    step.add_argument("--first",action="store_true")
    step.add_argument("--retry-failed",action="store_true")
    step.add_argument("--remaining",type=Path)
    args = parser.parse_args()
    version = args.version or "v1"
    if args.version and args.retry_failed:
        parser.error("legacy retry is v1 only")
    if args.retry_failed:
        args.first = True
    if args.live and not (args.first or args.remaining):
        parser.error("--live needs --first or --remaining FIRST_BATCH")
    ROOT.mkdir(parents=True,exist_ok=True)
    if args.live:
        import c07
        c07.c01.setup(SimpleNamespace(offline=False,readback=False))
        cmd,display = c07.display_command("live",[sys.executable,"-B",str(Path(__file__).resolve()),*sys.argv[1:]])
        if display=="xvfb":
            os.execvp(cmd[0],cmd)
    environment = manifest(args.live)
    environment.update(protocol=version,prompt_version="visual-review-v3")
    if args.remaining:
        args.remaining = args.remaining.resolve()
        assert args.remaining.parent==ROOT
        if args.version and args.live:
            assert (ROOT/f"{version}-first.lock").read_text().strip()==args.remaining.name
        before = json.loads((args.remaining/"manifest.json").read_text())
        assert before.get("protocol","v1")==version and before["live"]==args.live
        assert before["files"]==environment["files"] and before["python"]==environment["python"]
        first = json.loads((args.remaining/"summary.json").read_text())
        assert first.get("protocol","v1")==version and first["rounds"]==4 and first["reserved"]==34
        # Keep all completed versioned pairs, even if quality prevents a speed comparison.
        assert len(first["pairs"])==2 and (args.version or first["equal_pairs"]==2)
        assert all(p["live"]==args.live and p["pair"]==1 for p in first["pairs"])
    batch = ROOT/((version+"-" if args.version else "")+("live-" if args.live else "offline-")+uuid4().hex)
    batch.mkdir()
    dump(batch/"manifest.json",environment)
    print("BATCH",batch,flush=True)
    if args.retry_failed:
        prior = ROOT/(ROOT/"first.lock").read_text().strip()
        assert prior.parent==ROOT and prior.name.startswith("live-")
        failed, = rows(prior/"rounds.jsonl")
        charge, = rows(ROOT/"live-requests.jsonl")
        assert charge["pair"]==1 and charge["name"]=="1-stable-single"
        assert (failed["pair"],failed["scenario"],failed["arm"],failed["result"],failed["cli_error"],
                failed["reserved"])==(1,"stable","single","NOT_VERIFIED","PlanningError",1)
        dump(batch/"prior.json",dict(batch=prior.name,trace=failed["trace_id"],reserved=1))
        if not args.live:
            record(batch/"simulated.jsonl",**charge)
    if args.live:
        key = "retry-first.lock" if args.retry_failed else "remaining.lock" if args.remaining else "first.lock"
        if args.version:
            key = version+"-"+key
            prior = rows(ledger_path(batch,True))
            assert len(prior)==(34 if args.remaining else 0)
            assert all(r["pair"]==1 and r["batch"]==args.remaining.name for r in prior)
        with (ROOT/key).open("x") as lock:
            lock.write(batch.name)
    plan = (2,3) if args.remaining else (1,) if args.first else (1,2,3)
    try:
        for i in plan:
            for case in CAP:
                order = ("single","multi") if (i%2==1)==(case=="stable") else ("multi","single")
                for arm in order:
                    one(batch,case,arm,i,args.live)
    finally:
        result = summary(batch,args.remaining)
    if not result["protocol_complete"] or result["rounds"]!=(4 if args.first else 12):
        return 1
    print("PASS protocol",result["equal_pairs"],"pairs; thresholds separately reported",flush=True)
    return 0


if __name__=="__main__":
    sys.exit(main())
