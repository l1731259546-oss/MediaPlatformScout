"""CLI client for an owned local task service. Input pages are authorized JSON fixtures."""
import argparse
import asyncio
from contextlib import nullcontext
from dataclasses import asdict
import json
import multiprocessing as mp
from pathlib import Path
import queue
import selectors
import sys
import threading
import time

REFRESH_MS = 1000
POLL = .05
PILOT_BACKEND = "browser-use"


def default_browser_executor():
    """Resolve the pilot driver only when a browser source is requested."""
    from .browser_use_executor import BrowserUseExecutor
    return BrowserUseExecutor


def feed(path):
    from .collection import Listing
    from .task_state import WorkKey
    from .workflow import WaitingForUser
    pages = iter(json.loads(path.read_text(encoding="utf-8")))

    async def fetch(direction):
        page = next(pages, None)
        if page is None:
            return None
        if isinstance(page, dict):
            return WaitingForUser(page["wait"])
        return [Listing(WorkKey(row.get("platform","Pinterest"), str(row["id"])),
                        row["title"], row["source"], metadata=row,
                        missing=tuple(row.get("missing", [])), promoted=row.get("promoted",False),
                        detail_promotion=row.get("detail_promotion",False)) for row in page]
    return fetch


def command(service, line):
    from .task_state import WorkKey
    name, _, value = line.strip().partition(" ")
    if name=="status":
        return service.query()
    if name=="budget":
        kwargs = {"delta":int(value)} if value.startswith(("+","-")) else {"limit":int(value)}
        return asdict(service.change_budget(**kwargs))
    if name=="revise":
        data = json.loads(value)
        if data["history"]!="all":
            data["history"] = [WorkKey(*pair) for pair in data["history"]]
        return asdict(service.revise(**data))
    if name=="resume":
        service.resume()
        return {"resumed":True}
    if name=="stop":
        return asdict(service.terminate())
    raise ValueError("status | budget N/+N/-N | revise JSON | resume | stop")


async def serve(args, pipe, setup):
    if setup:
        setup()
    from .config import load_config
    from .html_report import export, publish
    from .intervention import Intervention
    from .task_state import TaskState
    from .observability import TaskTrace
    cfg = load_config()
    factory = getattr(args, "source_factory", None)
    source = None if factory else feed(args.feed)
    task = TaskState.create(args.root,args.requirement,args.limit)
    trace = TaskTrace(task.task_id,cfg.langsmith,module_id="B16") if cfg.langsmith.tracing else None
    calls = []
    service = Intervention.create(task,cfg,backend=args.backend,trace=trace,
                                  on_call=calls.append if args.dev else None)

    # Collection and review can commit several events without yielding the service loop.
    # Keep the read cursor independent and serialize writes to the same connection.
    stop_reader = threading.Event()
    write_lock = threading.Lock()

    def send(row):
        with write_lock:
            pipe.send(row)

    def forward():
        cursor = 0
        while not stop_reader.is_set():
            batch = service.events.read(cursor)
            if not batch:
                stop_reader.wait(POLL)
            for event in batch:
                row = asdict(event)
                if not args.dev:
                    row["data"].pop("trace_id",None)
                if row["kind"]=="started":
                    row["data"]["directory"] = str(task.directory)
                send(row)
                cursor = event.sequence
                if event.kind=="finished":
                    return

    async def send_events():
        try:
            await asyncio.to_thread(forward)
        finally:
            stop_reader.set()

    async def controls(run):
        while not run.done():
            if not await asyncio.to_thread(pipe.poll,POLL):
                continue
            try:
                seq,line = pipe.recv()
            except EOFError:
                if service.query()["running"]:
                    service.terminate()
                return
            received = time.time_ns()
            try:
                if line.strip()=="export":
                    target = task.directory/f"stage-{seq}.html"
                    reply = {"path":str(await asyncio.to_thread(export,task,target))}
                else:
                    reply = command(service,line)
                send(dict(kind="reply",command=seq,received_ns=received,data=reply))
            except (TypeError,ValueError,KeyError,RuntimeError) as exc:
                send(dict(kind="invalid",command=seq,received_ns=received,error=type(exc).__name__))

    with trace.task() if trace else nullcontext():
        if factory:
            service.browser_executor = default_browser_executor()
        pages = factory(service, cfg) if factory else nullcontext(source)
        async with pages as source, asyncio.TaskGroup() as group:
            group.create_task(send_events())
            run = group.create_task(service.run(source,platforms=args.platform))
            group.create_task(publish(task))
            group.create_task(controls(run))
    if args.dev:
        pipe.send(dict(kind="usage",calls=[dict(id=str(c.run_id),role=c.role,
                       duration_ms=round(c.duration_ms,2),total_tokens=c.total_tokens) for c in calls]))


def service_loop():
    # Bound the wait for control and event updates even after missed executor wakeups.
    class Selector(selectors.DefaultSelector):
        def select(self, timeout=None):
            return super().select(POLL if timeout is None else min(POLL,timeout))
    return asyncio.SelectorEventLoop(Selector())


def worker(args,pipe,setup):
    try:
        with asyncio.Runner(loop_factory=service_loop) as loop:
            loop.run(serve(args,pipe,setup))
    except Exception as exc:
        while isinstance(exc,BaseExceptionGroup):
            exc = exc.exceptions[0]
        pipe.send(dict(kind="error",error=type(exc).__name__))
        raise SystemExit(1)
    finally:
        pipe.close()


def display(row, machine):
    row["display_ns"] = time.time_ns()
    if "time_ns" in row:
        row["refresh_ms"] = round((row["display_ns"]-row["time_ns"])/1e6,2)
        row["late"] = row["refresh_ms"]>REFRESH_MS
    if machine or "sequence" not in row:
        print(json.dumps(row,ensure_ascii=False),flush=True)
        return
    d = row["data"]
    detail = {k:v for k,v in d.items() if k not in
              ("used","limit","reviewed","passed","pending","peak","version")}
    print(f'{row["task_id"]} #{row["sequence"]} v{d["version"]} {row["kind"]} '
          f'已浏览 {d["used"]}/{d["limit"]} 已落盘 {row["saved"]} '
          f'待审 {d["pending"]} 已审核 {d["reviewed"]} 已通过 {d["passed"]} '
          f'{json.dumps(detail,ensure_ascii=False)} 刷新 {row["refresh_ms"]}ms'
          +(" 超时" if row["late"] else ""),flush=True)


def main(argv=None, *, worker_setup=None, source_factory=None):
    """A trusted pilot launcher may supply a picklable async context manager factory."""
    parser = argparse.ArgumentParser(description="模拟信息流任务。运行中可输入 status、budget、revise、resume、export、stop")
    parser.add_argument("requirement")
    parser.add_argument("--limit",type=int,required=True)
    if source_factory is None:
        parser.add_argument("--feed",type=Path,required=True,help="已授权 JSON 页面数组")
    parser.add_argument("--platform",action="append",default=[])
    parser.add_argument("--backend",choices=(PILOT_BACKEND,),default=PILOT_BACKEND)
    parser.add_argument("--root",type=Path,default=Path("tasks"))
    parser.add_argument("--dev",action="store_true")
    parser.add_argument("--json",action="store_true")
    args = parser.parse_args(argv)
    args.source_factory = source_factory
    if args.limit<0 or (source_factory is None and not args.feed.is_file()):
        parser.error("请指定非负浏览额度和有效的模拟信息流文件")
    ctx = mp.get_context("spawn")
    client,server = ctx.Pipe()
    proc = ctx.Process(target=worker,args=(args,server,worker_setup))
    inputs = queue.SimpleQueue()
    def read():
        with open(sys.stdin.fileno(),encoding="utf-8",closefd=False) as stream:
            for line in stream:
                inputs.put(line)
    proc.start()
    server.close()
    threading.Thread(target=read,daemon=True).start()
    seq = saved = 0
    ready = False
    try:
        while proc.is_alive() or client.poll():
            if ready and not inputs.empty():
                line = inputs.get()
                seq += 1
                display(dict(kind="accepted",command=seq),args.json)
                client.send((seq,line))
            if client.poll(POLL):
                try:
                    row = client.recv()
                except EOFError:
                    break
                if row["kind"]=="started":
                    ready = True
                if row["kind"]=="finished":
                    ready = False
                if "sequence" in row:
                    saved = row["data"].get("saved",saved)
                    row["saved"] = saved
                display(row,args.json)
    except KeyboardInterrupt:
        if proc.is_alive():
            client.send((seq+1,"stop"))
    finally:
        proc.join(5)
        if proc.is_alive():
            proc.terminate()
            proc.join(2)
        if proc.is_alive():
            proc.kill()
            proc.join()
        client.close()
    return proc.exitcode

if __name__=="__main__":
    sys.exit(main())
