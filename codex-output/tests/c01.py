"""C01 integration smoke. Explicit --offline, --live or --readback REPORT."""
import argparse
import asyncio
import json
import logging
import os
import sys
import warnings
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

MODEL = "openai:qwen3.6-flash"
MARK = "C01_SYNTHETIC_814"
MASK = "Execution failed (details withheld)"
# Two sequential scopes followed by two concurrent scopes.
CASES = {
    "seq1": ("orchestrator", "PLAN"),
    "seq2": (None, None),
    "async1": ("collector", "IMAGE"),
    "async2": ("reviewer", "PASS"),
}
FIELDS = ("ID TRACE_ID PARENT_RUN_IDS RUN_TYPE NAME START_TIME END_TIME ERROR METADATA "
          "EXTRA INPUTS OUTPUTS ATTACHMENTS EVENTS PROMPT_TOKENS COMPLETION_TOKENS TOTAL_TOKENS").split()
BLOCKED = []
ROUTES = set()


def require(condition, code):
    if not condition:
        raise AssertionError(code)


def guard(event, args):
    if event in ("socket.getaddrinfo", "socket.connect", "socket.sendto", "socket.gethostbyname") or (
            event == "open" and os.path.basename(str(args[0])) == ".env"):
        BLOCKED.append(event)
        raise PermissionError("offline")


def setup(args):
    if args.offline:
        sys.addaudithook(guard)
        os.environ.clear()
        os.environ.update(OPENAI_API_KEY="sk-c01-synthetic", OPENAI_BASE_URL="https://fake.invalid/v1",
                          LANGSMITH_API_KEY="lsv2_c01_synthetic")
        for role in ("ORCHESTRATOR","COLLECTOR","REVIEWER"):
            os.environ[f"MPS_{role}_MODEL"] = MODEL
    for k in list(os.environ):
        if k.startswith(("LANGCHAIN_", "LANGSMITH_", "OTEL_")) and k not in {
                "LANGSMITH_PROJECT", "LANGSMITH_WORKSPACE_ID", "LANGSMITH_ENDPOINT", "LANGSMITH_API_KEY"}:
            del os.environ[k]
    require(os.getenv("LANGSMITH_API_KEY","").strip(), "missing_langsmith_key")
    require(os.getenv("LANGSMITH_ENDPOINT","").strip().rstrip("/") in {
        "", "https://api.smith.langchain.com", "https://eu.api.smith.langchain.com"}, "check_langsmith_endpoint")
    os.environ.update(LANGSMITH_PROJECT=os.getenv("LANGSMITH_PROJECT","").strip() or "default",
                      LANGSMITH_TRACING="false" if args.readback else "true")
    if args.readback:
        return
    urls = {os.getenv(k,"").strip().rstrip("/") for k in
            ("OPENAI_API_BASE","OPENAI_BASE_URL","BASE_URL")} - {""}
    require(len(urls)==1 and os.getenv("OPENAI_API_KEY","").strip(), "check_openai_config")
    url = urls.pop()
    u = urlsplit(url)
    require(u.scheme=="https" and u.hostname and u.hostname!="api.openai.com" and
            u.username is None and not u.query and not u.fragment, "check_model_endpoint")
    os.environ.update(OPENAI_BASE_URL=url, OPENAI_API_BASE=url)


def instrument(stack):
    # Only record fixed endpoint names. No hostnames, headers, request bodies or IDs.
    import requests
    from langsmith._httpx import httpx
    def observe(request):
        url = urlsplit(str(request.url))
        if url.hostname not in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
            return
        path = url.path
        if path.endswith("/v2/runs/query"):
            ROUTES.add("v2/runs/query")
        elif path.endswith("/runs/query"):
            ROUTES.add("legacy/runs/query")
        else:
            for route in ("runs/multipart","runs/batch","runs","sessions","info"):
                if path.endswith("/"+route):
                    ROUTES.add(route)
                    break
            if request.method=="PATCH" and "/runs/" in path:
                ROUTES.add("runs/{id}")
    sync = requests.Session.send
    asynchronous = httpx.AsyncClient.send
    def send(self, request, **kwargs):
        observe(request)
        return sync(self,request,**kwargs)
    async def asend(self, request, **kwargs):
        observe(request)
        return await asynchronous(self,request,**kwargs)
    stack.enter_context(patch.object(requests.Session,"send",send))
    stack.enter_context(patch.object(httpx.AsyncClient,"send",asend))


def simulate(stack):
    import httpx2
    from langsmith import Client
    init = Client.__init__
    def isolated(client,*args,**kwargs):
        kwargs.update(auto_batch_tracing=False,info={})
        init(client,*args,**kwargs)
    def respond(client,request,**kwargs):
        require(str(request.url)=="https://fake.invalid/v1/chat/completions","unexpected_url")
        prompt = json.loads(request.content)["messages"][-1]["content"]
        return httpx2.Response(200,request=request,json=dict(id="chatcmpl-test",object="chat.completion",
            created=1721234567,model=MODEL.split(":")[1],choices=[dict(index=0,finish_reason="stop",
            message=dict(role="assistant",content=prompt.split()[-1]))],
            usage=dict(prompt_tokens=12,completion_tokens=1,total_tokens=13)))
    async def async_response(*args,**kwargs):
        await asyncio.sleep(0)
        return respond(*args,**kwargs)
    stack.enter_context(patch.object(httpx2.Client,"send",respond))
    stack.enter_context(patch.object(httpx2.AsyncClient,"send",async_response))
    stack.enter_context(patch.object(Client,"__init__",isolated))
    return [stack.enter_context(patch.object(Client,name,autospec=True))
            for name in ("_create_run","_update_run")]


async def exercise(report,offline):
    from langsmith import traceable
    from langsmith.run_helpers import get_current_run_tree
    from dev_platformsearcher.config import load_config
    from dev_platformsearcher.models import create_model
    from dev_platformsearcher.observability import TaskTrace
    cfg = load_config()
    records, models = [], {}
    for role,answer in CASES.values():
        if role is None:
            continue
        require(getattr(cfg.models,role)==MODEL,"unexpected_model")
        model = create_model(role,cfg.models,on_call=records.append)
        for client in (model.root_client,model.root_async_client):
            require(str(client.base_url).rstrip("/")==os.environ["OPENAI_BASE_URL"],"endpoint_mismatch")
            client.max_retries = 0
            client.timeout = 90.0
        models[role] = model

    class PlannedError(Exception):
        pass

    @traceable(name="C01.lookup",run_type="tool")
    def lookup(text,count,fail=False,probe=None):
        if fail:
            raise PlannedError(text)
        return {"count":count,"text":text,"probe":probe}

    barrier = asyncio.Barrier(2)
    async def scenario(name):
        role,answer = CASES[name]
        task_id = "C01-"+name+"-"+uuid4().hex
        case = report["cases"][name] = dict(task_id=task_id,steps=[])
        trace = TaskTrace(task_id,cfg.langsmith,
                          module_id="C01",test_id=name)
        with trace.task():
            require(trace.trace_id,"missing_trace")
            case["trace_id"] = str(trace.trace_id)
            if name.startswith("async"):
                await asyncio.wait_for(barrier.wait(),10)
            for attempt in ([1,2] if name=="seq2" else [1]):
                try:
                    with trace.event("C01.attempt",attempt=attempt,work_id=name) as step:
                        case["steps"].append(str(step))
                        probe = None
                        if offline:
                            probe = [{"api_key":"opaque-test-value","note":"sample "+os.environ["OPENAI_API_KEY"],
                                      "headers":{"Authorization":"Bearer test-auth-value"}}]
                        result = lookup(MARK,attempt,name=="seq2" and attempt==1,probe)
                        require(result["text"]==MARK and result["probe"]==probe,"tool_result")
                except PlannedError:
                    require(name=="seq2" and attempt==1,"unexpected_failure")
            if role:
                uid = uuid4()
                prompt = MARK+" 模拟蓝色陶瓷作品，仅回复 "+answer
                opts = {"run_id":uid}
                if name.startswith("async"):
                    reply = await models[role].ainvoke(prompt, config=opts)
                else:
                    reply = models[role].invoke(prompt, config=opts)
                matched = [c for c in records if c.run_id==uid]
                require(len(matched)==1 and matched[0].success and matched[0].role==role,"callback")
                c = matched[0]
                case.update(run_id=str(uid),role=role,output_match=reply.text.strip()==answer,
                    duration_ms=round(c.duration_ms,2),input_tokens=c.input_tokens,
                    output_tokens=c.output_tokens,total_tokens=c.total_tokens)
        case["status"] = trace.status
        require(get_current_run_tree() is None,"leaked_scope")

    await scenario("seq1")
    await scenario("seq2")
    await asyncio.gather(scenario("async1"),scenario("async2"))
    require(len(records)==3,"duplicate_model")
    require(len({v["trace_id"] for v in report["cases"].values()})==4,"shared_trace")
    # Keep ambient tracing enabled to catch accidental fallback to a global client.
    with patch("dev_platformsearcher.observability._TraceClient") as constructor:
        disabled = TaskTrace("C01-disabled",replace(cfg.langsmith,tracing=False))
        with disabled.task():
            with disabled.event("C01.off") as step:
                require(step is None and get_current_run_tree() is None,"disabled_scope")
                require(lookup(MARK,2)["count"]==2,"disabled_tool")
                if offline:
                    require(models["reviewer"].invoke("模拟 PASS").text=="PASS","disabled_model")
        require(not constructor.called and disabled.trace_id is None and disabled.status=="disabled","disabled")
    report["disabled"] = True


def captured(mocks):
    rows = {}
    for index,mock in enumerate(mocks):
        require(mock.call_count==17,"unexpected_upload_count")
        seen = set()
        for call in mock.call_args_list:
            data = call.args[1]
            uid = str(data["id"])
            require(uid not in seen and (not index or uid in rows),"duplicate_or_orphan")
            seen.add(uid)
            require(not data.get("attachments"),"unexpected_attachment")
            require(all(key not in str(data) for key in (
                os.environ["OPENAI_API_KEY"], os.environ["LANGSMITH_API_KEY"],
                "opaque-test-value", "test-auth-value")), "credential_in_upload")
            if (data.get("inputs") or {}).get("probe"):
                probe = data["inputs"]["probe"][0]
                require(probe["api_key"]=="[redacted]" and probe["note"]=="sample [redacted]"
                        and probe["headers"]["Authorization"]=="[redacted]", "nested_credentials")
            row = rows.setdefault(uid,{})
            row.update(data)
            row["id"] = uid
            row["trace_id"] = str(row["trace_id"])
            if not index:
                parent = data.get("parent_run_id")
                row["parent_run_ids"] = [str(parent)] if parent else []
    require(sum(bool((r.get("inputs") or {}).get("probe")) for r in rows.values())==5,
            "missing_tool_probes")
    return list(rows.values())


def timestamp(v):
    return datetime.fromisoformat(v) if isinstance(v,str) else v


def meta(row):
    return row.get("metadata") or (row.get("extra") or {}).get("metadata",{})


def validate(name,case,rows):
    role,answer = CASES[name]
    root = case["trace_id"]
    checks = {}
    nodes = {r["id"]:r for r in rows}
    checks["complete"] = (len(nodes)==len(rows)==(4 if role else 5) and root in nodes
                          and all(r.get("end_time") and r.get("start_time") for r in rows))
    case["checks"] = checks
    if not checks["complete"]:
        return False
    checks["ownership"] = (case["status"]=="unverified" and not nodes[root].get("parent_run_ids")
        and nodes[root]["name"]=="MediaPlatformScout.task" and all(
        r["trace_id"]==root and meta(r).get("task_id")==case["task_id"] and meta(r).get("test_id")==name
        and timestamp(r["end_time"])>=timestamp(r["start_time"]) for r in rows))
    checks["credentials_protected"] = all(not r.get("attachments") and not r.get("events") and
        all(secret not in str(r) for secret in (os.getenv("OPENAI_API_KEY") or "sk-c01-synthetic",
                                                os.environ["LANGSMITH_API_KEY"])) for r in rows)
    checks["attempts"] = True
    expected_errors = set()
    tool_counts = {}
    for attempt,step in enumerate(case["steps"],1):
        tools = [r for r in rows if r["run_type"]=="tool" and (r.get("parent_run_ids") or [])[-1:]==[step]]
        if step not in nodes or len(tools)!=1:
            checks["attempts"] = False
            return False
        tool = tools[0]
        checks["attempts"] &= (nodes[step].get("parent_run_ids")==[root] and
            nodes[step]["name"]=="C01.attempt" and tool["name"]=="C01.lookup" and
            all(meta(r).get("attempt")==attempt and meta(r).get("work_id")==name for r in (nodes[step],tool)))
        if name=="seq2" and attempt==1:
            expected_errors.update([step,tool["id"]])
        tool_counts[tool["id"]] = attempt
    checks["failure_mask"] = all((r.get("error")==MASK if r["id"] in expected_errors else
                                   not r.get("error")) for r in rows)
    checks["tool_visible"] = True
    for uid, n in tool_counts.items():
        inputs = nodes[uid].get("inputs") or {}
        outputs = nodes[uid].get("outputs") or {}
        checks["tool_visible"] &= inputs.get("text")==MARK and inputs.get("count")==n
        if uid not in expected_errors:
            checks["tool_visible"] &= outputs.get("text")==MARK and outputs.get("count")==n
    if role:
        llm = nodes.get(case["run_id"])
        checks["model"] = bool(llm and llm["run_type"]=="llm" and llm.get("parent_run_ids")==[root]
            and meta(llm).get("agent_role")==role and meta(llm).get("ls_model_name") in (MODEL,MODEL.split(":")[1])
            and case["output_match"])
        if not llm:
            return False
        messages = (llm.get("inputs") or {}).get("messages", [])
        generations = (llm.get("outputs") or {}).get("generations", [])
        checks["prompt_visible"] = any(
            msg.get("kwargs",msg).get("content")==MARK+" 模拟蓝色陶瓷作品，仅回复 "+answer
            for batch in messages for msg in batch)
        checks["response_visible"] = any(
            gen.get("text","").strip()==answer for batch in generations for gen in batch)
        ms = (timestamp(llm["end_time"])-timestamp(llm["start_time"])).total_seconds()*1000
        case["trace_ms"] = round(ms,2)
        checks["timing"] = abs(ms-case["duration_ms"])<=max(250,ms*.1)
        checks["tokens"] = True
        for key,alias in (("input_tokens","prompt_tokens"),("output_tokens","completion_tokens"),
                          ("total_tokens","total_tokens")):
            value = meta(llm).get(key,meta(llm).get(alias,llm.get(alias)))
            checks["tokens"] &= type(value) is int and value==case[key]
    return all(checks.values())


async def readback(report):
    from langsmith import Client
    from langsmith.utils import LangSmithConnectionError, LangSmithNotFoundError
    from langsmith._exceptions import APIConnectionError
    client = Client(auto_batch_tracing=False,timeout_ms=10000)
    pending = set(CASES)
    project = None
    try:
        for attempt,delay in enumerate((1,2,4,8,15),1):
            await asyncio.sleep(delay)
            report["read_attempt"] = attempt
            try:
                if project is None:
                    report["stage"] = "read_project"
                    project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
                report["stage"] = "runs_query"
                for name in sorted(pending):
                    case = report["cases"][name]
                    rows = [r.model_dump() async for r in client.runs.query(
                        project_ids=[str(project.id)],trace_id=case["trace_id"],selects=FIELDS)]
                    if validate(name,case,rows):
                        pending.remove(name)
                if not pending:
                    return True
            except (LangSmithConnectionError,LangSmithNotFoundError,APIConnectionError) as exc:
                report.setdefault("read_errors",[]).append([attempt,report["stage"],type(exc).__name__])
        return False
    finally:
        client.close(timeout=10)


def negative_controls(report, rows):
    """A valid baseline alone would not catch a verifier that always passes."""
    from copy import deepcopy
    case = report["cases"]["seq1"]
    source = [r for r in rows if r["trace_id"] == case["trace_id"]]
    mutations = {
        "foreign_task": lambda r: meta(r).update(task_id="other"),
        "missing_prompt": lambda r: r.update(inputs={}),
        "missing_response": lambda r: r.update(outputs={}),
        "credential_leak": lambda r: r.update(extra_secret=os.environ["OPENAI_API_KEY"]),
        "attachment": lambda r: r.update(attachments={"image": "synthetic"}),
        "wrong_parent": lambda r: r.update(parent_run_ids=[]),
        "wrong_usage": lambda r: meta(r).update(total_tokens=99),
    }
    for label, change in mutations.items():
        sample = deepcopy(source)
        change(next(r for r in sample if r["id"] == case["run_id"]))
        require(not validate("seq1", deepcopy(case), sample), label)
    report["rejected_controls"] = list(mutations)


def offline_loop():
    # Bound selector sleeps when the sandbox misses executor wakeups at shutdown.
    import selectors
    class BoundedSelector(selectors.DefaultSelector):
        def select(self, timeout=None):
            return super().select(.1 if timeout is None else min(.1,timeout))
    return asyncio.SelectorEventLoop(BoundedSelector())


async def replay(report, rows):
    from types import SimpleNamespace
    from langsmith import Client
    from langsmith.utils import LangSmithConnectionError
    from langsmith._httpx import httpx

    async def query(client,request,**kwargs):
        require(request.url.path.endswith("/v2/runs/query"),"legacy_query")
        trace_id = json.loads(request.content)["trace_id"]
        items = []
        for r in rows:
            if r["trace_id"] != trace_id:
                continue
            item = {k:v for k,v in r.items() if k.upper() in FIELDS}
            item["metadata"] = meta(r)
            items.append(item)
        return httpx.Response(200,request=request,
            content=json.dumps({"items":items},default=str).encode(),
            headers={"content-type":"application/json"})

    with ExitStack() as stack:
        stack.enter_context(patch.object(Client,"read_project",side_effect=[
            LangSmithConnectionError("synthetic"), SimpleNamespace(id=uuid4())]))
        stack.enter_context(patch.object(httpx.AsyncClient,"send",query))
        instrument(stack)
        result = await readback(report)
        require(report["read_attempt"]==2 and "v2/runs/query" in ROUTES,"replay_retry")
        report["simulated_read_errors"] = report.pop("read_errors")
        return result


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline",action="store_true")
    mode.add_argument("--live",action="store_true")
    mode.add_argument("--readback",type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    report = dict(stage="config",cases={},versions={k:version(k) for k in
                  ("langsmith","langchain","langchain-core","langchain-openai","openai")})
    ok = False
    try:
        setup(args)
        with ExitStack() as stack:
            if args.offline:
                mocks = simulate(stack)
            else:
                instrument(stack)
            if args.readback:
                saved = json.loads(args.readback.read_text(encoding="utf-8-sig"))
                require(saved.get("mode")=="live" and saved.get("disabled") and
                        set(saved["cases"])==set(CASES),"invalid_live_report")
                report.update(cases=saved["cases"],disabled=True,write_routes=saved.get("write_routes",[]))
            else:
                report["stage"] = "exercise"
                with asyncio.Runner(loop_factory=offline_loop if args.offline else None) as runner:
                    runner.run(asyncio.wait_for(exercise(report,args.offline),timeout=220))
                report["write_routes"] = sorted(ROUTES)
            if args.offline:
                report["stage"] = "check"
                rows = captured(mocks)
                results = [validate(k,c,[r for r in rows if r["trace_id"]==c["trace_id"]])
                           for k,c in report["cases"].items()]
                report["nodes"] = len(rows)
                require(all(results), "offline_baseline")
                negative_controls(report, rows)
                with asyncio.Runner(loop_factory=offline_loop) as runner:
                    ok = all(results) and runner.run(replay(report,rows)) and not BLOCKED
            else:
                ok = asyncio.run(readback(report))
                report["v2_query_seen"] = "v2/runs/query" in ROUTES
                ok = ok and report["v2_query_seen"] and "legacy/runs/query" not in ROUTES
            report["stage"] = "complete"
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        if type(exc) is AssertionError and str(exc).isidentifier():
            report["check"] = str(exc)
    report.update(mode="offline" if args.offline else "readback" if args.readback else "live",
                  routes=sorted(ROUTES),blocked=BLOCKED,result="PASS" if ok else "NOT_VERIFIED")
    if args.live:
        directory = Path(__file__).resolve().parents[2]/".scratch/tmp/c01"
        directory.mkdir(parents=True,exist_ok=True)
        dest = directory/("live-"+uuid4().hex+".json")
        report["report_file"] = dest.name
        dest.write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,indent=2),flush=True)
    return 0 if ok else 1


if __name__=="__main__":
    sys.exit(main())
