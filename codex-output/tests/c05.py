"""C05. Synthetic feed, mock HTTP by default only with explicit --offline."""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import ExitStack, nullcontext
import json
import logging
import os
from pathlib import Path
import re
import statistics
import sys
import tempfile
from unittest.mock import patch

import c01

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE/"src"))
TMP = CODE.parent/".scratch/tmp/c05"


def offline_env():
    sys.addaudithook(c01.guard)
    os.environ.clear()
    os.environ.update(OPENAI_API_KEY="sk-offline", OPENAI_BASE_URL="https://fake.invalid/v1",
                      LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
    for role in ("ORCHESTRATOR", "COLLECTOR", "REVIEWER"):
        os.environ["MPS_"+role+"_MODEL"] = c01.MODEL


class Transport:
    """Inspect the actual outbound context. Retain sizes and synthetic markers only."""
    def __init__(self, live, cap):
        self.live, self.cap = live, cap
        self.sizes = defaultdict(list)
        self.seen = []
        self.sent = 0

    def record(self, request):
        if request.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com") and self.live:
            return None
        c01.require(str(request.url)==os.environ["OPENAI_BASE_URL"]+"/chat/completions"
                    and self.sent<self.cap,"unexpected_dispatch")
        self.sent += 1
        body = json.loads(request.content)
        messages = body["messages"]
        text = messages[-1]["content"]
        if isinstance(text,list):
            text = text[0]["text"]
        payload = json.dumps(messages,ensure_ascii=False)
        markers = re.findall(r"C05W\d{5}", payload)
        if "材料：" in text:
            role = "reviewer"
            assert len(messages)==2 and [m["role"] for m in messages]==["system","user"]
            assert markers==[f"C05W{len(self.seen):05d}"], "history_leak_or_wrong_work"
            self.seen.extend(markers)
            answer = dict(decision=True,reason="标题为蓝色茶杯",evidence_note="")
        elif "仅规划本次采集" in text:
            role = "orchestrator"
            assert not markers
            answer = dict(platforms=["Pinterest"],queries=["蓝色茶杯"],exclude=[],
                          media=["image"],full_video=False,fields=[],skill=None)
        else:
            role = "collector"
            previews = json.loads(text.splitlines()[-1])
            assert not markers
            answer = dict(indices=list(map(int,previews)))
        self.sizes[role].append(len(payload))
        if self.live:
            return None
        return response(request,answer,len(payload))


def response(request, answer, chars):
    import httpx2
    content = json.dumps(answer,ensure_ascii=False)
    # A length-based fixture for exercising accounting, not a provider tokenizer.
    ip,op = (chars+3)//4,(len(content)+3)//4
    return httpx2.Response(200,request=request,json=dict(id="chatcmpl-smoke",object="chat.completion",
        model=c01.MODEL.split(":")[1],created=1721234567,choices=[dict(index=0,finish_reason="stop",
        message=dict(role="assistant",content=content))],
        usage=dict(prompt_tokens=ip,completion_tokens=op,total_tokens=ip+op)))


def intercept(stack, transport):
    import httpx2
    sync, asynchronous = httpx2.Client.send, httpx2.AsyncClient.send
    def send(client, request, **kw):
        result = transport.record(request)
        if result is not None:
            return result
        assert transport.live
        return sync(client,request,**kw)
    async def asend(client, request, **kw):
        result = transport.record(request)
        if result is not None:
            return result
        assert transport.live
        return await asynchronous(client,request,**kw)
    stack.enter_context(patch.object(httpx2.Client,"send",send))
    stack.enter_context(patch.object(httpx2.AsyncClient,"send",asend))


def stats(values):
    return dict(first=values[0],last=values[-1],mean=round(statistics.mean(values),2),
                minimum=min(values),maximum=max(values))


def calls_summary(calls, transport):
    rows = {}
    for role,chars in transport.sizes.items():
        group = [c for c in calls if c.role==role]
        assert len(chars)==len(group) and all(c.success for c in group)
        assert all(type(c.total_tokens) is int and c.total_tokens==c.input_tokens+c.output_tokens
                   for c in group)
        rows[role] = dict(calls=len(group),context_chars=stats(chars),
            input_tokens=stats([c.input_tokens for c in group]),
            total_tokens=sum(c.total_tokens for c in group),
            duration_ms=stats([round(c.duration_ms,2) for c in group]))
    return rows


async def pressure(root, cfg, report, t, trace, transport, count):
    from dev_platformsearcher.workflow import Events, Listing, Workflow
    from dev_platformsearcher.task_state import TaskState, WorkKey
    from dev_platformsearcher.work_store import WorkStore
    calls = []
    w = Workflow.create(t,cfg,backend="browser-use",trace=trace,on_call=calls.append)
    next_id = 0
    async def source(direction):
        nonlocal next_id
        assert direction and next_id<count
        page = []
        for i in range(next_id,min(next_id+5,count)):
            title = f"蓝色茶杯 {i:05d}"
            page.append(Listing(WorkKey("Pinterest",str(i)),title,f"https://example.invalid/{i}",
                        metadata=dict(title=title,type="image",platform="Pinterest",
                                      record=f"C05W{i:05d}",description="蓝色陶瓷茶杯。"*30)))
        next_id += len(page)
        if next_id in (10,30,100):
            print("feed",next_id,flush=True)
        return page
    end = await w.run(source,platforms=["Pinterest"])
    report["calls"] = [dict(id=str(c.run_id),role=c.role,total_tokens=c.total_tokens) for c in calls]
    assert end.data["used"]==end.data["reviewed"]==count and end.data["pending"]==0
    assert end.data["reason"]=="budget" and len(transport.seen)==count
    assert Counter(c.role for c in calls)==dict(orchestrator=1,collector=count//5,reviewer=count)
    assert len(calls)==transport.sent
    opened = TaskState.open(root,t.task_id)
    log = Events(opened).read(limit=end.sequence)
    assert len(log)==end.sequence
    reviews = [e for e in log if e.kind=="review"]
    pages = [e for e in log if e.kind=="page"]
    assert len(reviews)==count and len(pages)==count//5
    started = log[0].time_ns
    drain = next(e.time_ns for e in log if e.data.get("action")=="draining")
    handoff = {e.data["capture_id"]:e.time_ns for e in log if e.kind=="work"}
    waits = [(e.time_ns-handoff[e.data["capture_id"]])/1e6 for e in log
             if e.data.get("action")=="reviewing"]
    assert len(waits)==count
    store = WorkStore(opened)
    assert len(store.keys())==count and opened.progress().used==count
    for i in range(count):
        key = WorkKey("Pinterest",str(i))
        cap, = store.captures(key)
        row, = store.reviews(key,1)
        assert cap.metadata["record"]==f"C05W{i:05d}" and cap.id==row.capture_id
        assert row.decision and row.attempt==1 and row.trace_id==report.get("trace_id")
    reviewer = [c for c in calls if c.role=="reviewer"]
    report.update(roles=calls_summary(calls,transport),isolated=count,reopened=count,
        wall_ms=(end.time_ns-started)/1e6,first_decision_ms=(reviews[0].time_ns-started)/1e6,
        peak_pending=end.data["peak"],pending_end=end.data["pending"],passed=end.data["passed"],
        tail_ms=max(0,(reviews[-1].time_ns-drain)/1e6),queue_wait_ms=stats(waits),
        orchestrator_activities=sum(e.data.get("role")=="orchestrator" for e in log),
        disk_bytes=sum(p.stat().st_size for p in t.directory.rglob("*") if p.is_file()),
        checkpoints=[dict(n=n,review_input_mean=statistics.mean(c.input_tokens for c in reviewer[:n]),
                          elapsed_ms=(reviews[n-1].time_ns-started)/1e6,
                          peak_pending=reviews[n-1].data["peak"]) for n in (10,30,100) if n<=count])
    if not transport.live:
        assert len(set(transport.sizes["reviewer"]))==1


async def verify(report):
    from langsmith import Client
    client = Client(auto_batch_tracing=False,timeout_ms=10000)
    try:
        project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
        for delay in (1,2,4,8):
            await asyncio.sleep(delay)
            rows = [r.model_dump() async for r in client.runs.query(project_ids=[str(project.id)],
                    trace_id=report["trace_id"],selects=c01.FIELDS)]
            nodes = {str(r["id"]):r for r in rows}
            if report["trace_id"] not in nodes or not all(c["id"] in nodes for c in report["calls"]):
                continue
            if not all(r.get("end_time") and not r.get("error") and
                       c01.meta(r).get("task_id")==report["task_id"] for r in rows):
                continue
            for c in report["calls"]:
                r = nodes[c["id"]]
                assert r["inputs"] and r["outputs"] and c01.meta(r).get("agent_role")==c["role"]
                assert c01.meta(r).get("total_tokens",r.get("total_tokens"))==c["total_tokens"]
            return True
        return False
    finally:
        client.close(timeout=10)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline",action="store_true")
    mode.add_argument("--live",action="store_true")
    mode.add_argument("--readback",type=Path)
    parser.add_argument("--count",type=int,choices=[10,30,100])
    args = parser.parse_args()
    if not __debug__ or (not args.offline and args.count is not None):
        parser.error("assertions required, --count is offline only")
    TMP.mkdir(parents=True,exist_ok=True)
    if args.offline:
        offline_env()
    else:
        logging.disable(logging.CRITICAL)
        c01.setup(args)
    count = args.count or (100 if args.offline else 10)
    report = dict(result="NOT_VERIFIED",token_source="synthetic" if args.offline else "provider")
    try:
        if args.readback:
            path = args.readback.resolve()
            assert path.parent==TMP and path.match("live-*.json")
            report = json.loads(path.read_text())
            assert report["stage"]=="readback"
            report["result"]="NOT_VERIFIED"
        else:
            from dev_platformsearcher.config import load_config
            from dev_platformsearcher.task_state import TaskState
            cfg = load_config()
            assert cfg.langsmith.tracing==args.live
            assert all(getattr(cfg.models,r)==c01.MODEL for r in ("collector","reviewer","orchestrator"))
            with tempfile.TemporaryDirectory(dir=TMP) as tmp, ExitStack() as stack:
                root = Path(tmp)
                t = TaskState.create(root,"在 Pinterest 找标题含蓝色茶杯的图片，按标题判断，无需目视。",count)
                report.update(task_id=t.task_id,stage="run")
                transport = Transport(args.live,1+count//5+count)
                intercept(stack,transport)
                trace = None
                if args.live:
                    from dev_platformsearcher.observability import TaskTrace
                    trace = TaskTrace(t.task_id,cfg.langsmith,module_id="C05",test_id="pressure")
                    stack.enter_context(trace.task())
                    assert trace.trace_id
                    report["trace_id"]=str(trace.trace_id)
                with asyncio.Runner(loop_factory=c01.offline_loop if args.offline else None) as loop:
                    loop.run(pressure(root,cfg,report,t,trace,transport,count))
        if args.offline:
            assert not c01.BLOCKED
            report["result"]="PASS"
        else:
            report["stage"]="readback"
            if asyncio.run(verify(report)):
                report["result"]="PASS"
    except Exception as exc:
        if args.offline:
            raise
        report["result"]="NOT_VERIFIED"
        while isinstance(exc,BaseExceptionGroup):
            exc=exc.exceptions[0]
        report["error_type"]=type(exc).__name__
    name = ("offline-" if args.offline else "live-")+report["task_id"]+".json"
    (TMP/name).write_text(json.dumps(report,indent=2))
    print(json.dumps({k:v for k,v in report.items() if k!="calls"}))
    return 0 if report["result"]=="PASS" else 1

if __name__=="__main__":
    sys.exit(main())
