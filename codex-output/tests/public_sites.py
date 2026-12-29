"""Anonymous OpenCLI qualification, one site and one public work per invocation.

No model, no .env, no LangSmith. --offline runs synthetic checks only.
"""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE / "src"))
from dev_platformsearcher.browser_session import BrowserSession, BrowserConfig, NavigationTimeout, WaitingForUser
from dev_platformsearcher.cli import _PUBLIC_VIEW as VIEW
from dev_platformsearcher.opencli_executor import OpenCLIExecutor, OpenCLIError
from dev_platformsearcher.task_state import TaskState, WorkKey
from dev_platformsearcher.work_store import WorkStore, MediaInput

ROOT = CODE.parent / ".scratch/tmp/public-sites"
SITES = {
    "unsplash": ("https://unsplash.com/s/photos/red-castle", "/", r"/photos/[\w-]+/?"),
    "openverse": ("https://openverse.org/search/image?q=red%20castle", "/", r"/image/[0-9a-fA-F-]{36}/?"),
    "commons": ("https://commons.wikimedia.org/wiki/Special:MediaSearch?type=image&search=red%20castle",
                "/wiki/Main_Page", r"/wiki/File:[^?#]+\.(?i:jpe?g|png|webp)"),
}


class Stop(Exception):
    pass


def valid(site, url):
    u = urlsplit(url)
    return (u.scheme == "https" and u.netloc == urlsplit(SITES[site][0]).netloc
            and not u.fragment and not u.query and bool(re.fullmatch(SITES[site][2],u.path)))


async def visible(session,site,tab,url,out,report):
    detail = tab=="detail"
    params=dict(site=site,detail=detail,scroll=detail)
    async def check(page):
        if page.url!=url:
            raise Stop("navigation_changed")
        data=await page.evaluate(VIEW,params)
        if detail and site=="unsplash" and "stats" in data:
            report["image_checks"]=data["stats"]
            if data["stats"]["scrolled"]:
                params["scroll"]=False
                report["scrolled"]=True
        if data.get("stop"):
            raise Stop(data["stop"])
        cards=[c for c in data["candidates"] if valid(site,c["url"])]
        report[tab+"_images"]=data["images"]
        report[tab+"_visible"]=len({c["url"] for c in cards})
        if not cards:
            return None
        card=cards[0]
        pixels=await page.screenshot(clip=card["rect"],timeout=4000)
        # Reject a dialog arriving between geometry inspection and the screenshot.
        after=await page.evaluate(VIEW,dict(params,scroll=False,capture=True))
        if after.get("stop"):
            raise Stop(after["stop"])
        if page.url!=url or card not in after["candidates"] or (detail and card!=after["candidates"][0]):
            return None
        if detail:
            report["canvas_readable"]=bool(after.get("png"))
            if after.get("png"):
                pixels=base64.b64decode(after["png"],validate=True)
        return card,pixels
    for _ in range(40 if detail else 20):
        result=await session.perform(site,tab,check)
        if isinstance(result,WaitingForUser):
            raise Stop("WAITING_FOR_USER")
        if result:
            card,pixels=result
            if not pixels.startswith(b"\x89PNG\r\n\x1a\n"):
                raise Stop("invalid_png")
            (out/(tab+".png")).write_bytes(pixels)
            return result
        await asyncio.sleep(.4)
    raise Stop("no_visible_"+tab)


async def probe(site,out,report):
    search,landing,_=SITES[site]
    root=urlsplit(search)
    tools=CODE/"tools"
    task=TaskState.create(out/"tasks","浏览作品，要求红色城堡",1)
    store=WorkStore(task)
    report.update(task_id=task.task_id,search=search,stage="launch",navigation="BrowserSession + OpenCLI snapshot")
    with tempfile.TemporaryDirectory(dir=out) as folder:
        async with BrowserSession(BrowserConfig(Path(folder),2,headed=True),
                                  extension_dir=tools/"opencli-extension") as session:
            driver=OpenCLIExecutor(session,store,platform=site,session_navigation=True,
                landing=root._replace(path=landing,query="").geturl(),
                executable=tools/"node_modules/.bin/opencli")
            try:
                report["stage"]="search"
                if isinstance(await driver.feed(search),WaitingForUser):
                    raise Stop("WAITING_FOR_USER")
                report["stage"]="cards"
                card,_=await visible(session,site,"feed",search,out,report)
                url=card["url"]
                report.update(stage="detail",work=urlsplit(url).path)
                key=WorkKey(site,urlsplit(url).path)
                # Same target binding, opening, debit and snapshot as executor.detail.
                snapshot=await driver._read("detail",url,key)
                if isinstance(snapshot,WaitingForUser):
                    raise Stop("WAITING_FOR_USER")
                report["stage"]="image"
                _,pixels=await visible(session,site,"detail",url,out,report)
                report.update(image_bytes=len(pixels))
                capture=store.save(key,url,metadata={"type":"image"},
                                   media=[MediaInput("image","image/png",pixels)])
                with store.open_media(capture.media[0].ref) as stream:
                    if stream.read()!=pixels or task.progress().used!=1:
                        raise Stop("storage_or_budget")
                if [o.command for o in driver.operations if not o.error] != ["bind","state","snapshot","unbind"]*2:
                    raise Stop("bridge_sequence")
                report.update(stage="complete",result="PASS",image_mode="canvas" if report["canvas_readable"] else "visible_crop",
                              manual_check="compare feed.png and detail.png before selection")
            finally:
                report["used"]=task.progress().used
                report["timings_ms"]=[round(op.elapsed_ms) for op in driver.operations]
                report["search_target_exact"]=session._pages["feed"].url==search
                report["operations"]=[(op.command,op.error) for op in driver.operations]
                report["http"]=dict(session._statuses)


async def replay(site,path,blocked=False):
    from unittest.mock import patch
    from types import SimpleNamespace
    from contextlib import asynccontextmanager

    search=SITES[site][0]
    detail="https://"+urlsplit(search).netloc+path
    pixels=(CODE/"fixtures/browser-pilot/site/a/a01.png").read_bytes()
    class Page:
        async def evaluate(self,script,args):
            if blocked:
                return {"stop":"blocking_dialog"}
            return {"images":1,"candidates":[{"url":detail,"rect":{}}],
                    "png":base64.b64encode(pixels).decode() if site=="commons" else None}
        async def screenshot(self,**kwargs):
            return pixels

    pages={"feed":Page(),"detail":Page()}
    for name,page in pages.items():
        page.url="about:blank"
        page.is_closed=lambda:False
    async def perform(platform,tab,check):
        return await check(pages[tab])
    async def navigate(platform,tab,url):
        assert url==(detail if tab=="detail" else search)
        assert pages[tab].url=="about:blank"
        pages[tab].url=url
        return 200
    @asynccontextmanager
    async def session(*args,**kwargs):
        yield SimpleNamespace(perform=perform,navigate=navigate,_statuses={},_pages=pages)
    async def dispatch(driver,args):
        assert args[0] in ("bind","state","snapshot","unbind")
        if args[0]=="bind":
            driver.bound=args[2]
        if args[0]=="state":
            return {"url":pages[driver.bound].url}
        return {"snapshot":"synthetic"}
    async def target(page):
        return "feed" if page is pages["feed"] else "detail"

    report={}
    with tempfile.TemporaryDirectory(dir=ROOT) as folder, patch.object(
        sys.modules[__name__],"BrowserSession",session), patch.object(OpenCLIExecutor,"_dispatch",dispatch), patch(
        "dev_platformsearcher.opencli_executor._target",target):
        try:
            await probe(site,Path(folder),report)
        except Stop as exc:
            assert blocked and str(exc)=="blocking_dialog" and report["used"]==0
        else:
            assert not blocked and report["result"]=="PASS" and report["used"]==1
            assert report["canvas_readable"]==(site=="commons")
            assert (Path(folder)/"detail.png").read_bytes()==pixels


async def lease_cases():
    """Replay the observed open/unknown -> unbind/busy ordering without navigation."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, patch

    seed="https://unsplash.com/#scout-fixture"
    dest=SITES["unsplash"][0]
    for case in ("late_success","no_response","wrong_url","forbidden","busy","both_failed"):
        page=Mock(url=seed)
        page.is_closed.return_value=False
        async def perform(platform,tab,callback):
            return await callback(page)
        page.close=AsyncMock()
        driver=OpenCLIExecutor(SimpleNamespace(perform=perform,_pages={"feed":page}),None,platform="unsplash",landing=seed)
        counts={"open":0,"unbind":0}
        async def dispatch(args):
            cmd=args[0]
            if cmd=="state":
                return {"url":seed}
            if cmd=="open":
                counts["open"]+=1
                page.url=seed if case=="wrong_url" else dest
                if case!="no_response":
                    response=SimpleNamespace(request=Mock(is_navigation_request=lambda:True),
                        frame=page.main_frame,url=dest,status=403 if case=="forbidden" else 200)
                    page.on.call_args.args[1](response)
                if case=="both_failed":
                    raise OpenCLIError("open_error")
                raise OpenCLIError("command_result_unknown")
            if cmd=="unbind":
                counts["unbind"]+=1
                if counts["unbind"]==1 or case in ("busy","both_failed"):
                    raise OpenCLIError("SESSION_BUSY")
        driver._dispatch=dispatch
        with patch("dev_platformsearcher.opencli_executor._target",AsyncMock(return_value="same")), \
             patch("asyncio.sleep",new=AsyncMock()):
            try:
                await driver._step("feed",seed,"open",dest)
            except OpenCLIError as exc:
                assert case!="late_success"
                assert str(exc)=={"busy":"SESSION_BUSY","both_failed":"open_error"}.get(case,"command_result_unknown")
            else:
                assert case=="late_success"
        page.remove_listener.assert_called_once()
        assert page.close.await_count==int(case in ("busy","both_failed"))
        assert counts=={"open":1,"unbind":5 if case in ("busy","both_failed") else 2}
    print("PASS 6 open/lease cases: one navigation, bounded unbind, preserve primary error")


def offline():
    import c01
    sys.addaudithook(c01.guard)
    asyncio.run(lease_cases())
    ROOT.mkdir(parents=True,exist_ok=True)
    for site,path in (("unsplash","/photos/a-red-castle-ABC123"),
                      ("openverse","/image/12345678-abcd-1234-abcd-123456789012/"),
                      ("commons","/wiki/File:Red_castle.JPG")):
        asyncio.run(replay(site,path))
        asyncio.run(replay(site,path,True))
        origin="https://"+urlsplit(SITES[site][0]).netloc
        assert valid(site,origin+path)
        for bad in ("https://external.invalid"+path,origin+"/login",origin+"/photos",
                    origin+path+"?token=no",origin+path+"#other",SITES[site][0]):
            assert not valid(site,bad)
    subprocess.run(["node","--check"],input="const view="+VIEW+";",text=True,check=True)
    assert not c01.BLOCKED
    print("PASS offline 3 sites x (delivery + login stop), routes, scope, JS syntax; no browser, models or LangSmith")


def main():
    parser=argparse.ArgumentParser()
    modes=parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--offline",action="store_true")
    modes.add_argument("--site",choices=SITES)
    args=parser.parse_args()
    os.environ.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false")
    if args.offline:
        offline()
        return 0
    out=ROOT/uuid4().hex
    out.mkdir(mode=0o700,parents=True)
    report=dict(site=args.site,result="NOT_VERIFIED",model_requests=0,langsmith=False)
    print("evidence",out,flush=True)
    try:
        asyncio.run(probe(args.site,out,report))
    except (Stop,OpenCLIError,NavigationTimeout) as exc:
        report.update(result="NOT_VERIFIED",reason=str(exc))
    except Exception as exc:
        report.update(result="NOT_VERIFIED",reason=type(exc).__name__)
        code=re.search(r"net::ERR_[A-Z0-9_]+",str(exc))
        if code:
            report["network_error"]=code.group()
    (out/"report.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report))
    return int(report["result"]!="PASS")


if __name__=="__main__":
    sys.exit(main())
