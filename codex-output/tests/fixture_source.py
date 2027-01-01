"""Frozen C11-C13 fixture transport, injected only by those benchmarks."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from functools import partial
import json
from urllib.parse import urlsplit
from dev_platformsearcher import runtime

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

class _CaptureMedia:
    """Extract rendered materials while the detail target is still owned."""
    async def _step(self, tab, *args):
        from dev_platformsearcher.workflow import WaitingForUser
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
    from dev_platformsearcher.work_store import MediaInput
    data = view["materials"]
    media = [MediaInput(kind, mime, value.encode() if kind=="subtitle" else b64decode(value,validate=True))
             for kind,mime,value in data["media"]]
    missing = tuple(data["missing"])
    if full_video and data["video"] and "video" not in missing and not any(m.kind=="video" for m in media):
        missing += ("video",)
    return dict(metadata=dict(work_id=key.work_id, title=data["title"], description=view["snapshot"],
                              type="video" if data["video"] else "image"),
                media=media, missing=missing)


@asynccontextmanager
async def browser_pages(args, service, cfg):
    from dev_platformsearcher.collection import Listing
    from dev_platformsearcher.task_state import WorkKey
    from dev_platformsearcher.workflow import WaitingForUser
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
            from dev_platformsearcher.opencli_executor import OpenCLIExecutor
            class OpenDriver(_CaptureMedia, OpenCLIExecutor):
                pass
            drivers["opencli"] = OpenDriver(session,service.store,**options,
                                             executable=runtime.opencli())
        if args.backend != "opencli":
            from dev_platformsearcher.browser_use_executor import BrowserUseExecutor
            class UseDriver(_CaptureMedia, BrowserUseExecutor):
                pass
            drivers["browser-use"] = UseDriver(session,service.store,**options)
        if hybrid:
            from dev_platformsearcher.hybrid_executor import HybridExecutor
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
