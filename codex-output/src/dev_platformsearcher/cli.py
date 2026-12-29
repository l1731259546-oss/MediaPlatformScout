"""CLI client for an owned local task service. Authorized browser or JSON feed."""
import argparse
import asyncio
from contextlib import nullcontext, asynccontextmanager, AsyncExitStack
from functools import partial
from urllib.parse import urlsplit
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


# Browser source contract: same-origin work links in <main> or marked
# data-work-id, with optional rel=next. The executor owns all navigation.
_LINKS = """() => ({
  links: Array.from(document.querySelectorAll('main a[href], a[data-work-id][href]'))
    .filter(a => !a.relList.contains('next'))
    .map(a => [a.href, a.dataset.workId || '', a.innerText.trim(),
               a.dataset.promoted === 'true']),
  next: document.querySelector('a[rel~=next]')?.href
})"""

_MEDIA = """async () => {
  const media = [], missing = [];
  const main = document.querySelector('main') || document.body;
  const capture = (kind, element) => {
    const c = document.createElement('canvas');
    c.width = element.videoWidth || element.naturalWidth;
    c.height = element.videoHeight || element.naturalHeight;
    if (!c.width || !c.height || c.width*c.height > 16777216) throw Error();
    c.getContext('2d').drawImage(element,0,0);
    media.push([kind, 'image/png', c.toDataURL().split(',')[1]]);
  };
  const image = async (kind, img) => {
    try {await img.decode(); capture(kind,img)} catch {missing.push(kind)}
  };
  for (const img of main.querySelectorAll('img')) await image('image',img);
  const v = main.querySelector('video');
  if (v) {
    if (v.poster) { const img = new Image(); img.src=v.poster; await image('cover',img) }
    else missing.push('cover');
    try {
      const wait = ev => new Promise((ok,fail) => {
        v.addEventListener(ev,ok,{once:true}); setTimeout(fail,4000)
      });
      if (!v.readyState) {const ready=wait('loadedmetadata'); v.preload='auto'; await ready}
      for (const part of [.15,.5,.85]) {
        const ready = wait('seeked'); v.currentTime = v.duration*part;
        await ready; capture('frame',v)
      }
    } catch {missing.push('frame')}
    const t = v.querySelector('track[kind=captions],track[kind=subtitles]');
    try {
      if (!t || new URL(t.src).origin !== location.origin) throw Error();
      const res = await fetch(t.src,{mode:'same-origin',redirect:'error'});
      if (!res.ok) throw Error();
      const text = await res.text();
      if (!text.trim() || text.length>100000) throw Error();
      media.push(['subtitle','text/vtt',text])
    } catch {missing.push('subtitle')}
  }
  if (!media.length) missing.push('media');
  return {media,missing,video:!!v,title:document.title}
}"""


class _CaptureMedia:
    """Extract rendered materials while the detail target is still owned."""
    async def _step(self, tab, *args):
        from .workflow import WaitingForUser
        result = await super()._step(tab, *args)
        if tab == "detail" and isinstance(result, dict) and "snapshot" in result:
            async def read(page):
                if page.url != self.detail_url:
                    raise RuntimeError("detail_target_changed")
                async with asyncio.timeout(25):
                    return await page.evaluate(_MEDIA)
            data = await self.session.perform(self.platform, tab, read)
            if isinstance(data, WaitingForUser):
                return data
            result["materials"] = data
        return result


def _package(key, view, full_video=False):
    from base64 import b64decode
    from .work_store import MediaInput
    data = view["materials"]
    media = [MediaInput(kind, mime, value.encode() if kind=="subtitle" else b64decode(value,validate=True))
             for kind,mime,value in data["media"]]
    missing = tuple(data["missing"])
    if full_video and data["video"] and "video" not in missing and not any(m.kind=="video" for m in media):
        missing += ("video",)
    return dict(metadata=dict(work_id=key.work_id, title=data["title"], description=view["snapshot"],
                              type="video" if data["video"] else "image"),
                media=media, missing=missing)


def _opencli_path(tools: Path, platform: str) -> Path:
    return tools/"node_modules/.bin"/("opencli.cmd" if platform=="win32" else "opencli")


@asynccontextmanager
async def browser_pages(args, service, cfg):
    from .collection import Listing
    from .task_state import WorkKey
    from .workflow import WaitingForUser
    tools = Path(__file__).resolve().parents[2]/"tools"
    origin = urlsplit(args.browser_url)
    landing = origin._replace(path="/", query="", fragment="").geturl()
    platform, = args.platform
    loop = asyncio.get_running_loop()
    hybrid = args.backend == "hybrid"
    options = dict(platform=platform, landing=landing, trace=service.trace)
    async with AsyncExitStack() as stack:
        session = service.browser
        drivers = {}
        if args.backend != "browser-use":
            from .opencli_executor import OpenCLIExecutor
            class OpenDriver(_CaptureMedia, OpenCLIExecutor):
                pass
            drivers["opencli"] = OpenDriver(session,service.store,**options,
                                             executable=_opencli_path(tools,sys.platform))
        if args.backend != "opencli":
            from .browser_use_executor import BrowserUseExecutor
            class UseDriver(_CaptureMedia, BrowserUseExecutor):
                pass
            drivers["browser-use"] = UseDriver(session,service.store,**options)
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

        def same_site(url):
            p = urlsplit(url)
            return (p.scheme,p.netloc)==(origin.scheme,origin.netloc)

        async def resolve(key,url,full_video):
            for driver in drivers.values():
                driver.detail_url = url
            while True:
                result = await executor.detail(key,url,lambda view:_package(key,view,full_video))
                if not isinstance(result,WaitingForUser):
                    return result
                service._blocked = result
                service._resume.clear()
                service._activity("collector","WAITING_FOR_USER",reason=result.reason)
                await service._resume.wait()
                if service.stopping:
                    raise InterruptedError("detail_stopped")
                # A delayed challenge may have appeared after the debit.
                # Read the restored target without another detail entry.
                if key in service.task.visited():
                    driver = drivers[executor.owner if hybrid else args.backend]
                    view = (await driver._step("detail",url,"snapshot") if driver is drivers.get("opencli")
                            else await driver._step("detail","snapshot",url))
                    if isinstance(view,WaitingForUser):
                        raise RuntimeError("detail_not_restored")
                    return service.store.save(key,url,**_package(key,view,full_video))

        def load(key,url,instruction):
            scope = json.loads(instruction.rsplit("\n",1)[-1])
            return asyncio.run_coroutine_threadsafe(resolve(key,url,"video" in scope["media"]),loop).result()

        cursor, seen = args.browser_url, set()
        initialized = False
        async def fetch(direction):
            nonlocal cursor, initialized
            if not initialized:
                # A revision can cancel a fetch, but must not cancel shared startup.
                await asyncio.shield(service.browser_ready)
                if hybrid or args.backend=="browser-use":
                    await stack.enter_async_context(executor)
                initialized = True
            if not cursor or cursor in seen:
                return None
            if hybrid and executor.owner == args.hybrid_first and service.store.keys():
                target = "browser-use" if executor.owner=="opencli" else "opencli"
                try:
                    notice = await executor.handoff(target)
                finally:
                    service._emit("handoff",**asdict(executor.transfers[-1]))
                if isinstance(notice,WaitingForUser):
                    return notice
            view = await executor.feed(cursor)
            if isinstance(view,WaitingForUser):
                return view
            async def links(page):
                if page.url != cursor:
                    raise RuntimeError("feed_target_changed")
                return await page.evaluate(_LINKS)
            data = await session.perform(platform,"feed",links)
            if isinstance(data,WaitingForUser):
                return data
            page = []
            for url,identifier,text,promoted in data["links"]:
                if not same_site(url):
                    continue
                key = WorkKey(platform,identifier or url.split("#")[0])
                page.append(Listing(key,text,url,promoted=promoted or "外部推广" in text,
                                    load_detail=partial(load,key,url)))
            seen.add(cursor)
            cursor = data.get("next")
            if cursor and not same_site(cursor):
                cursor = None
            return page
        try:
            yield fetch
        finally:
            if args.dev:
                evidence = {name:[asdict(o) for o in driver.operations] for name,driver in drivers.items()}
                (service.task.directory/"operations.json").write_text(json.dumps(evidence))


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


def _build_service(args, task, cfg, calls):
    # This import loads the agent framework. Browser workers do it off the service loop.
    from .intervention import Intervention
    from .observability import TaskTrace
    if getattr(args,"browser_url",None):
        from .browser_session import AccessRestricted
        class BrowserService(Intervention):
            async def _collect(self,*a,**kw):
                try:
                    return await super()._collect(*a,**kw)
                except AccessRestricted:
                    self._activity("collector","restricted",platform=args.platform[0])
                    return "access_restricted"
                except InterruptedError:
                    if not self.stopping:
                        raise
                    return "terminated"
        Intervention = BrowserService
    trace = TaskTrace(task.task_id,cfg.langsmith,module_id="B16") if cfg.langsmith.tracing else None
    return Intervention.create(task,cfg,backend="opencli" if args.backend=="hybrid" else args.backend,
                               trace=trace, on_call=calls.append if args.dev else None)


async def serve(args, pipe, setup):
    if setup:
        setup()
    from .config import load_config
    from .task_state import TaskState
    cfg = load_config()
    task = TaskState.create(args.root,args.requirement,args.limit)
    calls = []
    async with AsyncExitStack() as sessions:
        if getattr(args,"browser_url",None):
            from .browser_session import BrowserSession
            extension = Path(__file__).resolve().parents[2]/"tools/opencli-extension"
            browser = BrowserSession(cfg.browser, expose_cdp=args.backend!="opencli",
                extension_dir=extension if args.backend!="browser-use" else None)
            # Keep Playwright on the service loop. Join startup before closing its stack,
            # even when graph creation fails or the task ends before the first fetch.
            async with asyncio.TaskGroup() as startup:
                ready = startup.create_task(sessions.enter_async_context(browser))
                service = await asyncio.to_thread(_build_service,args,task,cfg,calls)
                service.browser, service.browser_ready = browser, ready
                await _run_service(args,pipe,service,cfg,None,partial(browser_pages,args))
        else:
            factory = getattr(args,"source_factory",None)
            source = None if factory else feed(args.feed)
            service = _build_service(args,task,cfg,calls)
            await _run_service(args,pipe,service,cfg,source,factory)
    if args.dev:
        pipe.send(dict(kind="usage",calls=[dict(id=str(c.run_id),role=c.role,
                       duration_ms=round(c.duration_ms,2),total_tokens=c.total_tokens) for c in calls]))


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

    with trace.task() if trace else nullcontext():
        pages = factory(service, cfg) if factory else nullcontext(source)
        async with pages as source, asyncio.TaskGroup() as group:
            group.create_task(send_events())
            run = group.create_task(service.run(source,platforms=args.platform))
            group.create_task(publish(task))
            group.create_task(controls(run))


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
    parser = argparse.ArgumentParser(description="已授权浏览器或 JSON 信息流任务。运行中可输入 status、budget、revise、resume、export、stop")
    parser.add_argument("requirement")
    parser.add_argument("--limit",type=int,required=True)
    if source_factory is None:
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--feed",type=Path,help="已授权 JSON 页面数组")
        source.add_argument("--browser-url",help="授权列表页，支持 main 下的作品链接和 rel=next")
    parser.add_argument("--hybrid-first",choices=("opencli","browser-use"),default="opencli")
    parser.add_argument("--login-cookie",help="混用交接核对的登录 Cookie 名，不传值")
    parser.add_argument("--platform",action="append",default=[])
    parser.add_argument("--backend",choices=("browser-use","opencli","hybrid"),default="browser-use")
    parser.add_argument("--root",type=Path,default=Path("tasks"))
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
