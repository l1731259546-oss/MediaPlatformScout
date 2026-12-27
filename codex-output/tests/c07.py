"""C07: application CLI + A06 OpenCLI pilot. Real model access only via --live."""
import argparse
import asyncio
from contextlib import asynccontextmanager, ExitStack, nullcontext
import csv
from dataclasses import asdict, replace
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import c05
from c05 import CODE, c01
from dev_platformsearcher.collection import Listing
from dev_platformsearcher.browser_session import BrowserSession
from dev_platformsearcher.opencli_executor import OpenCLIExecutor
from dev_platformsearcher.task_state import TaskState, WorkKey
from dev_platformsearcher.work_store import WorkStore, MediaInput, Capture

ROOT = CODE.parent/".scratch/tmp/c07"
SITE = CODE/"fixtures/browser-pilot/site"
BASE = "https://scout.invalid/"
SAMPLE = ("a01","a14","a02")
SKILL = "opencli-browser"
SKILL_PATH = f"/skills/collector/{SKILL}/SKILL.md"
LIMIT = 2
CAP = 5
PATCHES = ExitStack()
REQUEST = ("在 fixture 的 A06 模拟页收集画面左半边有黄色大方块的单图，排除外部推广。"
           "Orchestrator 规划时必须点名技能 opencli-browser。预览没有颜色信息，"
           "Collector 先保留所有非推广候选，Reviewer 看原图决定。")


class Endpoint:
    def __init__(self, live):
        self.live, self.sent, self.read = live, 0, False
        self.images = []

    def record(self, req):
        if self.live and req.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
            return None
        c01.require(self.sent < CAP and str(req.url)==os.environ["OPENAI_BASE_URL"]+"/chat/completions",
                    "unexpected_dispatch")
        self.sent += 1
        messages = json.loads(req.content)["messages"]
        last = messages[-1]
        content = last["content"]
        text = content[0]["text"] if isinstance(content,list) else content
        if "仅规划本次采集" in text and last["role"]=="user":
            data = dict(platforms=["fixture"],queries=["构成系列"],exclude=[],fields=[],
                        media=["image"],full_video=False,skill=SKILL)
        elif last["role"]=="tool":
            call, = messages[-2]["tool_calls"]
            assert call["function"]["name"]=="read_file" and call["id"]==last["tool_call_id"]
            assert json.loads(call["function"]["arguments"])["file_path"]==SKILL_PATH
            assert "Browser tools for agents" in text
            self.read = True
            prompt = next(m["content"] for m in messages if m["role"]=="user")
            previews = json.loads(prompt.splitlines()[-1])
            assert all("外部推广" not in title for title in previews.values())
            data = {"indices":list(map(int,previews))}
        elif "材料：" in text:
            meta = json.loads(text.split("材料：",1)[1])
            assert len(content)==2 and content[1]["image_url"]["url"].startswith("data:image/png;base64,")
            self.images.append(meta["work_id"])
            # Synthetic replies exercise the two decision paths only. Scoring reads labels separately.
            data = dict(decision="通过" if meta["work_id"]=="a01" else "不通过",
                        reason="模拟画面判定",evidence_note="")
        else:
            assert text.startswith("$"+SKILL+" ")
            if self.live:
                return None
            response = c05.response(req,{},len(text))
            body = response.json()
            body["choices"][0].update(finish_reason="tool_calls",message=dict(role="assistant",content="",
                tool_calls=[dict(id="call_read",type="function",function=dict(name="read_file",
                arguments=json.dumps({"file_path":SKILL_PATH})))]))
            import httpx2
            return httpx2.Response(200,request=req,json=body)
        if not self.live:
            return c05.response(req,data,len(text))


def setup(mode):
    global endpoint
    endpoint = Endpoint(mode=="live")
    if not endpoint.live:
        keep = {k:os.environ[k] for k in ("HOME","PATH","DISPLAY","XAUTHORITY","TMPDIR") if k in os.environ}
        c05.offline_env()
        os.environ.update(keep)
    c05.intercept(PATCHES,endpoint)


class Replay:
    """Simulate browser/CLI transport only. Selection, entry, storage and review are real code."""
    def __init__(self):
        self.pages = {}
        self.media = {}

    async def navigate(self,platform,tab,url):
        async def cdp(page):
            async def send(command):
                return {"targetInfo":{"targetId":tab}}
            return SimpleNamespace(send=send,detach=lambda:asyncio.sleep(0))
        self.pages[tab] = SimpleNamespace(url=url,is_closed=lambda:False,
                                         context=SimpleNamespace(new_cdp_session=cdp))
        return 200

    async def perform(self,platform,tab,operation):
        return await operation(self.pages[tab])


class ReplayExecutor(OpenCLIExecutor):
    async def _dispatch(self,args):
        command = args[0]
        if command=="bind":
            self.page = self.session.pages[args[2]]
        elif command=="state":
            return {"url":self.page.url}
        elif command=="open":
            self.page.url = args[1]
        elif command=="snapshot":
            path = SITE/self.page.url.removeprefix(BASE)
            if path.stem in SAMPLE:
                self.session.media[path.stem] = path.with_suffix(".png").read_bytes()
            return {"snapshot":re.sub("<[^>]*>"," ",path.read_text())}
        else:
            assert command=="unbind"


@asynccontextmanager
async def source(mode,service,cfg):
    stage = {"stage":"source_setup"}
    try:
        async with pages(mode,service,cfg,stage) as fetch:
            stage["stage"] = "workflow"
            yield fetch
            stage["stage"] = "browser_shutdown"
    except Exception as exc:
        # Never dump Playwright logs, environment, page content or credentials.
        message = str(exc).lower()
        reason = next((label for label,markers in (
            ("display_unavailable", ("missing x server", "without having a xserver", "cannot open display")),
            ("sandbox_denied", ("setsockopt: operation not permitted", "no usable sandbox")),
            ("browser_missing", ("executable doesn't exist",)),
        ) if any(marker in message for marker in markers)), type(exc).__name__)
        stage.update(reason=reason, error=type(exc).__name__, sent=endpoint.sent,
                     display_present=bool(os.getenv("DISPLAY")),task_id=service.task.task_id)
        (service.task.directory/"failure.json").write_text(json.dumps(stage,indent=2))
        raise


@asynccontextmanager
async def pages(mode,service,cfg,stage):
    directory = service.task.directory
    loop = asyncio.get_running_loop()
    replay = mode=="offline"
    assert cfg.langsmith.tracing==(mode=="live")
    assert all(getattr(cfg.models,r)==c01.MODEL for r in ("collector","orchestrator","reviewer"))
    manager = nullcontext(Replay()) if replay else BrowserSession(
        replace(cfg.browser,profile_dir=directory/"browser"),extension_dir=CODE/"tools/opencli-extension")
    stage["stage"] = "browser_launch"
    async with manager as session:
        stage["stage"] = "bridge_startup"
        media = session.media if replay else {}
        if not replay:
            async def route(r):
                req = r.request
                if req.service_worker and req.method=="GET" and req.url=="http://127.0.0.1:19825/ping":
                    return await r.continue_()
                name = req.url.removeprefix(BASE).split("#")[0]
                if not req.url.startswith(BASE) or not (name in ("index.html","a/index.html")
                        or re.fullmatch(r"a/a(?:01|02|14)\.(?:png|html)",name)):
                    return await r.abort()
                path = SITE/name
                if name.endswith(".png"):
                    media[path.stem] = path.read_bytes()
                    return await r.fulfill(body=media[path.stem],content_type="image/png")
                return await r.fulfill(path=path)
            ctx = session._context
            await ctx.route("**/*",route)
            workers = ctx.service_workers or [await ctx.wait_for_event("serviceworker",timeout=12000)]
            assert any(w.url.startswith("chrome-extension://") for w in workers)
        cls = ReplayExecutor if replay else OpenCLIExecutor
        executor = cls(session,service.store,platform="fixture",landing=BASE+"index.html",
                       executable=CODE/"tools/node_modules/.bin/opencli",trace=service.trace)
        details = {}
        supplied = False

        async def resolve(key,url,instruction):
            assert instruction.startswith("$"+SKILL+" ") and endpoint.read
            executor.requested_skill = SKILL
            start, first = time.monotonic(), len(executor.operations)
            work = key.work_id
            def package(view):
                body = view["snapshot"]
                assert work in body and "Studio" in body and work in media
                return dict(metadata=dict(title=work,description=body,work_id=work,type="image"),
                            media=[MediaInput("image","image/png",media[work])])
            cap = await executor.detail(key,url,package)
            assert isinstance(cap,Capture)
            details[work] = dict(detail_ms=round((time.monotonic()-start)*1000,2),
                                 commands=len(executor.operations)-first,
                                 tool_ms=round(sum(o.elapsed_ms for o in executor.operations[first:]),2))
            return cap

        def load(key,url,instruction):
            return asyncio.run_coroutine_threadsafe(resolve(key,url,instruction),loop).result()

        async def fetch(direction):
            nonlocal supplied
            if supplied:
                return None
            supplied = True
            result = await executor.feed(BASE+"a/index.html")
            snapshot = result["snapshot"]
            page = []
            for work in SAMPLE:
                match = re.search(work+r"\s*·\s*[^\n]*?单图",snapshot)
                assert match,work
                preview = match.group()
                key = WorkKey("fixture",work)
                url = BASE+"a/"+work+".html"
                page.append(Listing(key,preview,url,promoted="外部推广" in preview,
                                    load_detail=partial(load,key,url)))
            assert service.task.progress().used==0
            return page
        try:
            yield fetch
        finally:
            evidence = dict(mode=mode,details=details,operations=[asdict(o) for o in executor.operations],
                            sent=endpoint.sent,skill_read=endpoint.read,images=endpoint.images,
                            blocked=c01.BLOCKED)
            (directory/"evidence.json").write_text(json.dumps(evidence,indent=2))


def child():
    from dev_platformsearcher.cli import main
    mode = sys.argv[2]
    assert mode in {"offline","browser","live"}
    return main(sys.argv[3:],worker_setup=partial(setup,mode),source_factory=partial(source,mode))


def score(report,root,rows):
    task = TaskState.open(root,report["task_id"])
    store = WorkStore(task)
    evidence = json.loads((task.directory/"evidence.json").read_text())
    report.update(evidence)
    finish, = [row["data"] for row in rows if row["kind"]=="finished"]
    calls, = [row["calls"] for row in rows if row["kind"]=="usage"]
    report.update(calls=calls,used=task.progress().used,end_reason=finish["reason"])
    with (SITE.parent/"evaluator/labels.csv").open() as f:
        expected = {r["id"] for r in csv.DictReader(f) if r["id"] in SAMPLE and r["eligible"]=="1"}
    visited = {k.work_id for k in task.visited()}
    saved = {k.work_id for k in store.keys()}
    accepted = set()
    reviewers = [c for c in calls if c["role"]=="reviewer"]
    shared = [c for c in calls if c["role"]!="reviewer"]
    complete = usable = 0
    for work,review in zip(report["images"],reviewers,strict=True):
        key = WorkKey("fixture",work)
        capture, = store.captures(key)
        media, = capture.media
        with store.open_media(media.ref) as fp:
            content = fp.read()
        ok = (capture.source==BASE+"a/"+work+".html" and capture.metadata["work_id"]==work
              and "Studio" in capture.metadata["description"] and content==(SITE/"a"/(work+".png")).read_bytes()
              and media.sha256==hashlib.sha256(content).hexdigest())
        complete += int(ok)
        result, = store.reviews(key,1)
        usable += int(result.capture_id==capture.id and result.decision in {"通过","不通过"}
                      and bool(result.reason) and not result.error)
        if result.decision=="通过":
            accepted.add(work)
        report["details"][work].update(review_ms=review["duration_ms"],decision=result.decision,
            review_tokens=review["total_tokens"],allocated_tokens=review["total_tokens"]+
                sum(c["total_tokens"] for c in shared)/len(reviewers))
    report.update(recall=len(saved&expected)/len(expected),precision=len(saved&expected)/max(len(saved),1),
                  false_positive=sorted(saved-expected),missed=sorted(expected-saved),
                  complete_rate=complete/max(len(visited),1),consumable_rate=usable/max(len(saved),1),
                  accepted=sorted(accepted),review_mismatches=sorted(expected^accepted),
                  total_tokens=sum(c["total_tokens"] for c in calls),tokens_mock=report["mode"]!="live",
                  shared_model_ms=sum(c["duration_ms"] for c in shared),
                  mean_wall_ms=report["wall_ms"]/max(len(visited),1))
    html = (task.directory/"final.html").read_text()
    assert all((f"<h2>{w}</h2>" in html)==(w in accepted) for w in SAMPLE)
    assert report["used"]==LIMIT and finish["reason"]=="budget"
    assert visited==saved==set(report["images"])=={"a01","a02"}
    assert complete==usable==LIMIT and accepted==expected
    assert report["sent"]==len(calls)==CAP and report["skill_read"] and not report["blocked"]
    assert [c["role"] for c in calls]==["orchestrator","collector","collector","reviewer","reviewer"]
    assert all(not o["error"] for o in report["operations"])
    assert bool(report["trace_id"])==(report["mode"]=="live")


async def verify(report):
    from langsmith import Client
    if not await c05.verify(report):
        return False
    client = Client(auto_batch_tracing=False,timeout_ms=10000)
    try:
        project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
        rows = [r.model_dump() async for r in client.runs.query(project_ids=[str(project.id)],
                trace_id=report["trace_id"],selects=c01.FIELDS)]
        skill = any(r["name"]=="read_file" and c01.meta(r).get("skill_name")==SKILL
                    and (r["inputs"] or {}).get("file_path")==SKILL_PATH and r["outputs"] for r in rows)
        tools = sorted(r["name"] for r in rows if r["name"].startswith("opencli."))
        report.update(remote_skill=skill,remote_commands=len(tools))
        return skill and tools==sorted("opencli."+o["command"] for o in report["operations"])
    finally:
        client.close(timeout=10)


def display_command(mode, cmd):
    if mode == "offline" or not sys.platform.startswith("linux"):
        return cmd, "not_required"
    if os.environ.get("DISPLAY", "").strip() or os.environ.get("WAYLAND_DISPLAY", "").strip():
        return cmd, "inherited"
    if not all(shutil.which(tool) for tool in ("xvfb-run", "Xvfb", "xauth")):
        raise RuntimeError("C07 有界面浏览器需要显示服务，请提供 DISPLAY 或安装 Xvfb 和 xauth")
    # Keep the virtual display alive for the entire CLI tree, including worker teardown.
    return ["xvfb-run", "-a", *cmd], "xvfb"


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    for name in ("offline","browser","live"):
        group.add_argument("--"+name,action="store_true")
    args = parser.parse_args()
    mode = "live" if args.live else "browser" if args.browser else "offline"
    if args.live:
        c01.setup(SimpleNamespace(offline=False,readback=False))
    root = ROOT/(mode+"-"+uuid4().hex)
    root.mkdir(parents=True)
    files = [CODE/"src/dev_platformsearcher"/file for file in ("collection.py","cli.py","opencli_executor.py","browser_session.py")]
    files.extend([CODE/"tools/package-lock.json",Path(__file__)])
    git = subprocess.run(["git","-C",str(CODE),"rev-parse","HEAD"],capture_output=True,text=True)
    files.extend([SITE/"a/index.html", SITE.parent/"evaluator/labels.csv",
                  *(SITE/"a"/(i+suffix) for i in SAMPLE for suffix in (".html",".png"))])
    report = dict(result="NOT_VERIFIED",mode=mode,commit=git.stdout.strip() or None,
                  opencli=json.loads((CODE/"tools/package.json").read_text())["dependencies"]["@jackwener/opencli"],
                  bridge=json.loads((CODE/"tools/opencli-extension/manifest.json").read_text())["version"] if args.live or args.browser else None,
                  model=c01.MODEL,limit=LIMIT,sample=SAMPLE,
                  sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files})
    cmd = [sys.executable,"-B",str(Path(__file__).resolve()),"--child",mode,REQUEST,"--limit",str(LIMIT),
           "--backend","opencli","--platform","fixture","--root",str(root),"--dev","--json"]
    try:
        cmd, report["display"] = display_command(mode, cmd)
        start = time.monotonic()
        proc = subprocess.run(cmd,text=True,stdout=subprocess.PIPE,stdin=subprocess.DEVNULL,timeout=360)
        report.update(cli_exit=proc.returncode,wall_ms=round((time.monotonic()-start)*1000,2))
        rows = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
        for row in rows:
            if row.get("kind")=="started":
                report.update(task_id=row["task_id"],trace_id=row["data"].get("trace_id"))
                evidence = root/row["task_id"]/"evidence.json"
                if evidence.is_file():
                    report.update(json.loads(evidence.read_text()))
            if row.get("kind")=="error":
                report.update(cli_error=row["error"])
        if proc.returncode:
            for failure in root.glob("*/failure.json"):
                report["failure"] = json.loads(failure.read_text())
            raise RuntimeError(report.get("failure") or report.get("cli_error") or "CLI startup failed")
        score(report,root,rows)
        if not args.live or asyncio.run(verify(report)):
            report["result"]="PASS"
    finally:
        dest = root/"report.json"
        dest.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        print(dest,flush=True)
        print(json.dumps({k:v for k,v in report.items() if k not in ("calls","operations","sha256")},ensure_ascii=False))
    return 0 if report["result"]=="PASS" else 1


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("assertions required")
    sys.exit(child() if sys.argv[1:2]==["--child"] else main())
