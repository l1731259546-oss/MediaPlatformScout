"""CLI client for an owned local task service. Authorized browser or JSON feed."""
import argparse
import asyncio
import faulthandler
from contextlib import nullcontext, asynccontextmanager, AsyncExitStack
from functools import partial
from urllib.parse import urlsplit
from dataclasses import asdict
import json
import multiprocessing as mp
import os
import signal
from pathlib import Path
import queue
import selectors
import sys
import threading
import time

from . import runtime, quota

REFRESH_MS = 1000
POLL = .05


def feed(path):
    from .collection import Listing
    from .task_state import WorkKey
    from .workflow import WaitingForUser
    pages = iter(json.loads(path.read_text(encoding="utf-8-sig")))

    async def fetch(direction):
        page = next(pages, None)
        if page is None:
            return None
        if isinstance(page, dict):
            return WaitingForUser(page["wait"])
        return [Listing(WorkKey(row.get("platform","feed"), str(row["id"])),
                        row["title"], row["source"], metadata=row,
                        missing=tuple(row.get("missing", [])), promoted=row.get("promoted",False),
                        detail_promotion=row.get("detail_promotion",False)) for row in page]
    return fetch


@asynccontextmanager
async def browser_pages(args, service, cfg):
    from .browser_collection import BrowserFeed
    from .workflow import WaitingForUser
    origin = urlsplit(args.browser_url)
    landing = origin._replace(path="/", query="", fragment="").geturl()
    platform, = args.platform
    hybrid = args.backend == "hybrid"
    options = dict(platform=platform, landing=landing, trace=service.trace,
                   session_navigation=True)
    async with AsyncExitStack() as stack:
        session = service.browser
        drivers = {}
        if args.backend != "browser-use":
            from .opencli_executor import OpenCLIExecutor
            drivers["opencli"] = OpenCLIExecutor(session,service.store,**options,
                                             executable=runtime.opencli())
        if args.backend != "opencli":
            from .browser_use_executor import BrowserUseExecutor
            drivers["browser-use"] = BrowserUseExecutor(session,service.store,**options)
        if hybrid:
            from .hybrid_executor import HybridExecutor
            async def identity(s):
                if not args.login_cookie:
                    return s._context
                return next((c["value"] for c in await s._context.cookies(landing)
                             if c["name"] == args.login_cookie), None)
            executor = HybridExecutor(
                drivers["opencli"],drivers["browser-use"],initial=args.hybrid_first,
                login_probe=identity,trace=service.trace)
        else:
            executor = drivers[args.backend]

        async def transfer():
            target = "browser-use" if executor.owner=="opencli" else "opencli"
            try:
                return await executor.handoff(target)
            finally:
                service._emit("handoff",**asdict(executor.transfers[-1]))

        source = BrowserFeed(service,executor,lambda: drivers[executor.owner] if hybrid else executor,
                             platform,args.browser_url)
        initialized = False
        async def fetch(direction):
            nonlocal initialized
            if not initialized:
                await asyncio.shield(service.browser_ready)
                if hybrid or args.backend=="browser-use":
                    await stack.enter_async_context(executor)
                initialized = True
            batch = await source.fetch(direction)
            if hybrid and batch and not isinstance(batch,WaitingForUser) and executor.owner==args.hybrid_first:
                notice = await transfer()
                if isinstance(notice,WaitingForUser):
                    return notice
            return batch
        def restart():
            # Revisit only the original authorized list, preserving work identities.
            source.url = args.browser_url
            source.opened = False
            source.pages = {source.url}
            source.pending = None
            source.failures = 0
            source.stall_started = None

        async def recover_failure(exc):
            driver = drivers[executor.owner] if hybrid else executor
            recover = getattr(driver,"recover_source_failure",None)
            # A hybrid failure may have invalidated the handoff state.
            if hybrid or recover is None or not await recover(exc):
                return False
            restart()
            return True

        fetch.recover_failure = recover_failure
        fetch.restart = restart
        fetch.backfill = source.backfill
        try:
            yield fetch
        finally:
            if args.dev or "opencli" in drivers:
                evidence = {name:[asdict(o) for o in driver.operations if args.dev or o.error]
                            for name,driver in drivers.items() if args.dev or name=="opencli"}
                try:
                    (service.task.directory/"operations.json").write_text(
                        json.dumps(evidence,ensure_ascii=False),encoding="utf-8")
                except OSError as exc:
                    print("OpenCLI 操作诊断写入失败："+type(exc).__name__,file=sys.stderr)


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


def _build_service(args, task, cfg, calls, progress=None):
    # This import loads the agent framework. Browser workers do it off the service loop.
    from .intervention import Intervention
    from .observability import TaskTrace
    if progress:
        progress("初始化三角色")
    if getattr(args,"browser_url",None):
        from .browser_session import AccessRestricted, NavigationTimeout, NavigationTLSFailure
        from .browser_operations import CapabilityError
        from .diagnostics import error_detail
        class BrowserService(Intervention):
            async def _plan(self,*a,**kw):
                self.exploration = await super()._plan(*a,**kw)
                return self.exploration

            async def _collect(self,*a,**kw):
                try:
                    return await super()._collect(*a,**kw)
                except (AccessRestricted, NavigationTimeout, NavigationTLSFailure, CapabilityError) as exc:
                    restricted = isinstance(exc,AccessRestricted)
                    failure = error_detail(exc)
                    self._activity("collector","restricted" if restricted else "blocked",
                                   diagnostic_code=getattr(exc,"code",str(exc)),
                                   http_status=getattr(exc,"http_status",None), **failure)
                    return "access_restricted" if restricted else "navigation_blocked"
                except InterruptedError:
                    if not self.stopping:
                        raise
                    return "terminated"
        Intervention = BrowserService
    trace = TaskTrace(task.task_id,cfg.langsmith,module_id="B16") if cfg.langsmith.tracing else None
    service = Intervention.create(task,cfg,backend="opencli" if args.backend=="hybrid" else args.backend,
                               trace=trace, on_call=calls.append)
    service.model_call_count = lambda: len(calls)
    return service


async def serve(args, pipe, setup, *, progress=None):
    if progress:
        progress("加载运行配置")
    if setup:
        setup()
    from .config import load_config
    from .task_state import TaskState
    cfg = load_config()
    if progress:
        progress("创建任务数据库")
    task = TaskState.create(args.root,args.requirement,args.limit)
    calls = []
    try:
        async with AsyncExitStack() as sessions:
            if getattr(args,"browser_url",None):
                if progress:
                    progress("加载浏览器组件")
                from .browser_session import BrowserSession
                extension = runtime.extension()
                browser = BrowserSession(cfg.browser, expose_cdp=args.backend!="opencli",
                    extension_dir=extension if args.backend!="browser-use" else None)
                # Keep Playwright on the service loop. Join startup before closing its stack,
                # even when graph creation fails or the task ends before the first fetch.
                async with asyncio.TaskGroup() as startup:
                    ready = startup.create_task(sessions.enter_async_context(browser))
                    if progress:
                        # Web: keep the startup watchdog armed through browser initialization.
                        # Let Playwright initialize before importing the agent stack in a thread.
                        progress("启动 Chromium · "+args.backend)
                        await ready
                        progress(f"浏览器就绪 · {browser.proxy_status}，加载 Agent 框架")
                        service = await asyncio.to_thread(_build_service,args,task,cfg,calls,progress)
                        progress("启动工作流")
                    else:
                        service = await asyncio.to_thread(_build_service,args,task,cfg,calls)
                    service.browser, service.browser_ready = browser, ready
                    await _run_service(args,pipe,service,cfg,None,partial(browser_pages,args))
            else:
                factory = getattr(args,"source_factory",None)
                source = None if factory else feed(args.feed)
                if progress:
                    progress("加载 Agent 框架")
                service = _build_service(args,task,cfg,calls,progress) if progress else _build_service(args,task,cfg,calls)
                if progress:
                    progress("启动工作流")
                await _run_service(args,pipe,service,cfg,source,factory)
    finally:
        if args.dev or isinstance(pipe,WebStream):
            pipe.send(dict(kind="usage",calls=[dict(id=str(c.run_id),role=c.role,
                           duration_ms=round(c.duration_ms,2),total_tokens=c.total_tokens,
                           input_tokens=c.input_tokens,output_tokens=c.output_tokens) for c in calls]))


async def _run_service(args,pipe,service,cfg,source,factory):
    from .html_report import export, publish
    task, trace = service.task, service.trace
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
            if quota.exhausted.is_set():
                state = service.query()
                if state["running"] and not state["terminating"]:
                    service.terminate()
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
                if line.strip()=="resume" and hasattr(service,"browser"):
                    if not service.query()["waiting"] or await service.browser.resume():
                        raise RuntimeError("仍需人工验证")
                    reply = command(service,line)
                elif line.strip()=="export":
                    target = task.directory/f"stage-{seq}.html"
                    reply = {"path":str(await asyncio.to_thread(export,task,target))}
                else:
                    reply = command(service,line)
                send(dict(kind="reply",command=seq,received_ns=received,data=reply))
            except (TypeError,ValueError,KeyError,RuntimeError) as exc:
                send(dict(kind="invalid",command=seq,received_ns=received,error=type(exc).__name__))

    if hasattr(pipe,"progress"):
        pipe.progress("初始化追踪上下文" if trace else "准备事件流")
    with trace.task() if trace else nullcontext():
        if hasattr(pipe,"progress"):
            pipe.progress("接入任务源与事件流")
        pages = factory(service, cfg) if factory else nullcontext(source)
        async with pages as source, asyncio.TaskGroup() as group:
            group.create_task(send_events())
            run = group.create_task(service.run(source,platforms=args.platform))
            group.create_task(publish(task))
            group.create_task(controls(run))


def service_loop():
    if sys.platform == "win32":
        # Playwright, Node and the isolated driver require overlapped pipe I/O.
        return asyncio.ProactorEventLoop()
    # Bound the wait for control and event updates even after missed executor wakeups.
    class Selector(selectors.DefaultSelector):
        def select(self, timeout=None):
            return super().select(POLL if timeout is None else min(POLL,timeout))
    return asyncio.SelectorEventLoop(Selector())


class WebStream:
    """The web server already isolates this process. No nested spawn or named pipe."""
    def __init__(self):
        self.commands = queue.SimpleQueue()
        self.stage = "启动任务进程"
        self.current = None

    def read_commands(self):
        # A separate descriptor avoids blocking Python shutdown on stdin's buffer.
        try:
            with open(os.dup(sys.stdin.fileno()), "r", encoding="utf-8") as stream:
                for seq, line in enumerate(stream, 1):
                    self.commands.put((seq, line))
        finally:
            self.commands.put(None)

    def poll(self, timeout):
        try:
            self.current = self.commands.get(timeout=timeout)
            return True
        except queue.Empty:
            return False

    def recv(self):
        if self.current is None:
            raise EOFError
        return self.current

    def send(self, row):
        if row["kind"] == "activity" and row["data"]["action"] not in ("waiting","stopped","draining"):
            self.stage = row["data"]["role"] + " · " + row["data"]["action"]
        if row["kind"] == "started":
            self.stage = "工作流运行"
            faulthandler.cancel_dump_traceback_later()
        print(json.dumps(row, ensure_ascii=True), flush=True)

    def progress(self, stage):
        self.stage = stage
        self.send(dict(kind="startup", stage=stage))


def run_web_worker(args, *, setup=None):
    stream = WebStream()
    try:
        stream.progress("初始化事件循环")
        if sys.stderr is not None:
            faulthandler.dump_traceback_later(45, file=sys.stderr)
        threading.Thread(target=stream.read_commands, daemon=True).start()
        # Windows creates the loop's wakeup socket pair before the network guard.
        with asyncio.Runner(loop_factory=service_loop) as runner:
            runner.run(serve(args, stream, setup, progress=stream.progress))
        return 0
    except Exception as exc:
        from .diagnostics import error_detail
        detail = error_detail(exc)
        if not detail["error_stage"]:
            detail["error_stage"] = stream.stage
        stream.send(dict(kind="error", **detail))
        return 1
    finally:
        faulthandler.cancel_dump_traceback_later()


def worker(args,pipe,setup):
    if sys.platform == "win32":
        # Parent owns console interrupts and relays a normal stop command.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
    try:
        with asyncio.Runner(loop_factory=service_loop) as loop:
            loop.run(serve(args,pipe,setup))
    except Exception as exc:
        from .diagnostics import error_detail
        pipe.send(dict(kind="error",**error_detail(exc)))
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


def main(argv=None, *, worker_setup=None, source_factory=None, packaged=False, local_worker=None):
    """A trusted pilot launcher may supply a picklable async context manager factory."""
    parser = argparse.ArgumentParser(description="已授权浏览器或 JSON 信息流任务。运行中可输入 status、budget、revise、resume、export、stop")
    parser.add_argument("requirement")
    parser.add_argument("--limit",type=int,required=True)
    if source_factory is None:
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--feed",type=Path,help="已授权 JSON 页面数组")
        source.add_argument("--browser-url",help="授权的作品列表页地址")
    parser.add_argument("--hybrid-first",choices=("opencli","browser-use"),default="opencli")
    parser.add_argument("--login-cookie",help="混用交接核对的登录 Cookie 名，不传值")
    parser.add_argument("--platform",action="append",default=[])
    parser.add_argument("--backend",choices=("browser-use","opencli","hybrid"),default="browser-use")
    parser.add_argument("--root",type=Path,default=runtime.tasks() if packaged else Path("tasks"))
    parser.add_argument("--dev",action="store_true")
    parser.add_argument("--json",action="store_true")
    args = parser.parse_args(argv)
    args.source_factory = source_factory
    if getattr(args,"browser_url",None) is not None:
        p = urlsplit(args.browser_url)
        if p.scheme not in ("https","http") or not p.hostname or p.username is not None:
            parser.error("需要无凭据的 HTTP(S) 列表 URL")
        if not args.platform:
            args.platform = [p.hostname]
        if len(args.platform)!=1:
            parser.error("浏览器入口每次只处理一个平台")
    elif args.backend=="hybrid":
        parser.error("混用需要 --browser-url")
    if args.limit<0 or (source_factory is None and args.feed and not args.feed.is_file()):
        parser.error("请指定非负浏览额度和有效的模拟信息流文件")
    if packaged:
        from .launcher import preflight
        print(preflight(args.backend if args.browser_url else None),file=sys.stderr)
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    if local_worker is not None:
        return local_worker(args)
    if sys.platform == "win32":
        mp.freeze_support()
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    ctx = mp.get_context("spawn")
    client,server = ctx.Pipe()
    proc = ctx.Process(target=worker,args=(args,server,worker_setup))
    inputs = queue.SimpleQueue()
    def read():
        with open(os.dup(sys.stdin.fileno()),encoding="utf-8") as stream:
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
            try:
                client.send((seq+1,"stop"))
            except (BrokenPipeError, OSError):
                pass
    finally:
        proc.join(15 if sys.platform=="win32" else 5)
        if proc.is_alive():
            proc.terminate()
            proc.join(2)
        if proc.is_alive():
            proc.kill()
            proc.join()
        client.close()
    return proc.exitcode

if __name__=="__main__":
    if sys.argv[1:2] == ["--web-worker"]:
        sys.exit(main(sys.argv[2:], local_worker=run_web_worker))
    sys.exit(main())
