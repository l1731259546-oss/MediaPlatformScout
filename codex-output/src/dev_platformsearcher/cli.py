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
    .map(a => [a.href, a.dataset.workId || '', (a.innerText || a.textContent || '').trim(),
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


# Use only visible rendered cards, never hidden links under a blocking surface.
_PUBLIC_VIEW = r"""({site, detail, scroll, capture}) => {
  const rect=e=>{
    const r=e.getBoundingClientRect(), s=getComputedStyle(e);
    const x=Math.max(0,Math.ceil(r.left)),y=Math.max(0,Math.ceil(r.top));
    const width=Math.floor(Math.min(innerWidth,r.right))-x;
    const height=Math.floor(Math.min(innerHeight,r.bottom))-y;
    if(width<8 || height<8 || s.visibility!=='visible' || +s.opacity===0 ||
       e.closest('[aria-hidden=true],[inert]')) return null;
    return {x,y,width,height};
  };
  const any=q=>[...document.querySelectorAll(q)].some(rect);
  if (/access denied|too many requests|just a moment|security verification|captcha|访问受限/i.test(document.title)
      || any('iframe[src*="captcha" i],iframe[src*="challenge" i],[id*="captcha" i]'))
    return {stop:'challenge_or_restriction'};
  if (/^\/(login|signin|auth)(\/|$)/i.test(location.pathname) ||
      any('input[type=password],dialog[open],[aria-modal=true]') ||
      [...document.querySelectorAll('[role=dialog]')].some(e=>rect(e)&&/sign in|log in|sign up|登录/i.test(e.innerText)))
    return {stop:'blocking_dialog'};
  const scope=site==='commons' ? '#mw-content-text' : 'main,[role=main]';
  const root=document.querySelector(scope)||document.body;
  const imgs=[...root.querySelectorAll('img')];
  const photo=src=>{
    try {
      const u=new URL(src);
      return u.hostname==='images.unsplash.com' && /^\/photo-/.test(u.pathname) ? u.pathname : '';
    } catch {return ''}
  };
  let lazy=null;
  const stats={matched:0,loading:0,offscreen:0,small:0,covered:0,scrolled:false};
  const candidates=[];
  const sources=new Map();
  for(const img of imgs){
    if(detail && site==='unsplash'){
      const id=photo(img.currentSrc)||photo(img.src);
      if(img.closest('nav,footer,aside,[data-promoted=true],[data-ad]')) continue;
      const link=img.closest('a[href]');
      if(link && link.pathname.startsWith('/photos/') && link.pathname!==location.pathname) continue;
      stats.matched++;
      const box=img.getBoundingClientRect();
      if(box.width<96 || box.height<96){stats.small++;continue}
      if(!lazy || box.width*box.height>lazy.area) lazy={img,area:box.width*box.height};
      if(!img.complete || img.naturalWidth<120){stats.loading++;continue}
      const r=rect(img);
      if(!r){stats.offscreen++;continue}
      if(r.width<96 || r.height<96){stats.small++;continue}
      const host=img.closest('figure,button,[role=button],a') || img.parentElement;
      const frame=img.closest('figure') || host;
      const clear=[[.5,.5],[.25,.35],[.75,.65]].every(([x,y])=>{
        const h=document.elementFromPoint(r.x+r.width*x,r.y+r.height*y);
        return h===img || (h && frame?.contains(h) && !h.closest('form,[role=dialog],[aria-modal=true]') &&
          (h===host || h.contains(img) || h.parentElement===img.parentElement || h.closest('button[aria-label*="zoom" i]')));
      });
      if(!clear){stats.covered++;continue}
      const item={url:location.href,rect:r,photo:id};
      candidates.push(item);sources.set(item,img);
      continue;
    }
    const r=rect(img);
    if(!r || !img.complete || img.naturalWidth<120 || r.width<100 || r.height<80 ||
       img.closest('header,footer,nav,[data-promoted=true],[data-ad],aside')) continue;
    const a=img.closest('a[href]') || img.closest('figure,article')?.querySelector('a[href*="/photos/"],a[href*="/image/"]');
    const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
    if(!hit || !(hit===img || a?.contains(hit) || (img.closest('figure')?.contains(hit) && !hit.closest('button,input,form')))) continue;
    if(!detail){
      if(!a || a.origin!==location.origin || a.relList.contains('sponsored') ||
         img.closest('figure,article')?.querySelector('[aria-label*="Unsplash+" i],[title*="Unsplash+" i]')) continue;
    }else{
      if(r.width<180 || r.height<140) continue;
      if(site==='commons' && !img.closest('#file,.fullImageLink')) continue;
      if(site==='openverse' && a?.pathname?.startsWith('/image/') && a.pathname!==location.pathname) continue;
    }
    const item={url:detail?location.href:a.href,rect:r,title:img.alt||a?.innerText||''};
    candidates.push(item);
    sources.set(item,img);
  }
  if(scroll && !candidates.length && lazy){
    lazy.img.scrollIntoView({block:'center',behavior:'instant'});
    stats.scrolled=true;
  }
  let png=null;
  if(detail && candidates.length){
    candidates.sort((a,b)=>b.rect.width*b.rect.height-a.rect.width*a.rect.height);
    const img=sources.get(candidates[0]);
    if(capture && img.naturalWidth*img.naturalHeight<=16777216){
      try{
        const c=document.createElement('canvas');c.width=img.naturalWidth;c.height=img.naturalHeight;
        c.getContext('2d').drawImage(img,0,0);
        png=c.toDataURL('image/png').split(',')[1];
      }catch{}
    }
  }
  return {images:imgs.length,candidates,png,stats};
}"""


async def _unsplash(page, detail):
    import base64
    import re
    params=dict(site="unsplash",detail=detail,scroll=detail)
    original=page.url
    for _ in range(40 if detail else 20):
        data=await page.evaluate(_PUBLIC_VIEW,params)
        if data.get("stop") or page.url!=original:
            raise RuntimeError(data.get("stop") or "target_changed")
        if data["stats"]["scrolled"]:
            params["scroll"]=False
        cards=data["candidates"]
        if not detail:
            links={c["url"]:c["title"] for c in cards if re.fullmatch(
                r"https://unsplash.com/photos/[\w-]+/?",c["url"])}
            if links:
                return dict(links=[[u,"",t,False] for u,t in links.items()],next=None)
        elif cards:
            card=cards[0]
            crop=await page.screenshot(clip=card["rect"],timeout=4000)
            check=await page.evaluate(_PUBLIC_VIEW,dict(params,scroll=False,capture=True))
            if check.get("stop") or page.url!=original:
                raise RuntimeError(check.get("stop") or "target_changed")
            if check["candidates"][:1]==[card]:
                png=check["png"] or base64.b64encode(crop).decode()
                return dict(media=[["image","image/png",png]],missing=[],
                            video=False,title=await page.title())
        await asyncio.sleep(.4)
    raise RuntimeError("no_visible_detail" if detail else "no_visible_feed")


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
                    if urlsplit(page.url).hostname=="unsplash.com":
                        return await _unsplash(page,True)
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
                                             session_navigation=origin.hostname=="unsplash.com",
                                             executable=runtime.opencli())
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

        async def transfer():
            target = "browser-use" if executor.owner=="opencli" else "opencli"
            try:
                return await executor.handoff(target)
            finally:
                service._emit("handoff",**asdict(executor.transfers[-1]))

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
                notice = await transfer()
                if isinstance(notice,WaitingForUser):
                    return notice
            view = await executor.feed(cursor)
            if isinstance(view,WaitingForUser):
                return view
            async def links(page):
                if page.url != cursor:
                    raise RuntimeError("feed_target_changed")
                if origin.hostname=="unsplash.com":
                    return await _unsplash(page,False)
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
            # Unsplash is single-page. Transfer the verified feed before detail work.
            if hybrid and origin.hostname=="unsplash.com" and page and executor.owner==args.hybrid_first:
                notice = await transfer()
                if isinstance(notice,WaitingForUser):
                    return notice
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


def _build_service(args, task, cfg, calls, progress=None):
    # This import loads the agent framework. Browser workers do it off the service loop.
    from .intervention import Intervention
    from .observability import TaskTrace
    if progress:
        progress("初始化三角色")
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
                    progress("浏览器就绪，加载 Agent 框架")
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
        source.add_argument("--browser-url",help="授权列表页，支持 main 下的作品链接和 rel=next")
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
