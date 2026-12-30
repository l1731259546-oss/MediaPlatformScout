"""Offline by default. Explicit Pinterest modes are manual browser-only checks."""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE/"src"))
from dev_platformsearcher.browser_proxy import BrowserProxy
from dev_platformsearcher.browser_session import (
    AccessRestricted, BrowserSession, NavigationTimeout, PROXY_USER_AGENT, WaitingForUser,
)
from dev_platformsearcher.config import BrowserConfig

TEST_PROXY = "http://sample%40name:demo%3Apass%2B@upstream.invalid:3128"
AUTH = b"Proxy-Authorization: Basic "+base64.b64encode(b"sample@name:demo:pass+")


class Writer:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.changed = asyncio.Event()

    def write(self, chunk):
        self.data.extend(chunk)
        self.changed.set()

    async def drain(self):
        pass

    def close(self):
        self.closed = True


async def exchange(proxy, first, payload):
    client, remote = asyncio.StreamReader(), asyncio.StreamReader()
    downstream, upstream = Writer(), Writer()
    connect = AsyncMock(return_value=(remote,upstream))
    with patch("asyncio.open_connection",connect):
        client.feed_data(first+b"\r\nHost: example.invalid\r\npRoXy-AuThOrIzAtIoN: stale\r\n\r\n"+payload)
        job = asyncio.create_task(proxy._forward(client,downstream))
        async with asyncio.timeout(3):
            await upstream.changed.wait()
            remote.feed_data(b"HTTP/1.1 200 OK\r\n\r\nreply")
            await downstream.changed.wait()
            remote.feed_eof()
            await job
    connect.assert_awaited_once_with("upstream.invalid",3128,ssl=None)
    header, body = upstream.data.split(b"\r\n\r\n",1)
    assert header.count(AUTH)==1 and b"stale" not in header and header.startswith(first)
    assert body==payload and downstream.data==b"HTTP/1.1 200 OK\r\n\r\nreply"
    assert upstream.closed and downstream.closed


async def navigation(folder):
    from playwright.async_api import TimeoutError as PlaywrightTimeout
    session = BrowserSession(BrowserConfig(folder,2))
    session._context = Mock()
    page = Mock()
    page.is_closed.return_value = False
    page.title = AsyncMock(return_value="fixture")
    page.locator.return_value.count = AsyncMock(return_value=0)
    page.goto = AsyncMock(return_value=SimpleNamespace(status=200))
    page.wait_for_function = AsyncMock()
    session._pages["feed"] = page
    url = "https://example.invalid/search"
    assert await session.navigate("test","feed",url)==200
    page.goto.assert_awaited_once_with(url,wait_until="domcontentloaded")
    page.wait_for_function.assert_not_awaited()
    session._proxy = Mock()
    assert await session.navigate("test","feed",url)==200
    page.goto.assert_awaited_with(url,wait_until="commit",timeout=45000)
    assert "document.readyState" in page.wait_for_function.await_args.args[0]
    for method,phase in [(page.goto,"document_commit"),(page.wait_for_function,"dom_or_content")]:
        method.side_effect = PlaywrightTimeout("synthetic")
        try:
            await session.navigate("test","feed",url)
        except NavigationTimeout as exc:
            assert str(exc)==phase
        else:
            raise AssertionError("timeout ignored")
        method.side_effect = None
    page.wait_for_function.reset_mock()
    page.goto.return_value.status = 401
    assert isinstance(await session.navigate("test","feed",url),WaitingForUser)
    assert await session.resume() is None
    page.goto.return_value.status = 403
    try:
        await session.navigate("test","feed",url)
    except AccessRestricted:
        pass
    else:
        raise AssertionError("restriction ignored")
    page.wait_for_function.assert_not_awaited()
    print("PASS direct DOM, proxy commit/content, phase timeouts, login and restriction")


async def guest_cases(folder):
    for case in ("close","late","escape","outside","stuck","empty","challenge","required","401","429","public"):
        session = BrowserSession(BrowserConfig(folder,2))
        page = Mock(url="https://www.pinterest.com/search/pins/?q=red%20castle")
        page.title = AsyncMock(return_value="Pinterest")
        button = Mock()
        handle = Mock(dispose=AsyncMock())
        handle.as_element.return_value = button
        page.evaluate_handle = AsyncMock(return_value=handle)
        page.locator.return_value.count = AsyncMock(return_value=1 if case!="public" else 0)
        page.is_closed.return_value = False
        session._register("feed",page)
        actions = []
        def act(name):
            async def record(*args,**kwargs):
                actions.append(name)
            return AsyncMock(side_effect=record)
        button.click = act("close")
        page.keyboard.press = act("escape")
        page.mouse.click = act("outside")
        observations = []
        def view(script):
            observations.append(case)
            if case=="late":
                return {"kind":"public"} if actions else {"kind":"dialog","closeCount":int(len(observations)>4)}
            if case in ("challenge","required","public"):
                return {"kind":case}
            if case=="empty" and actions:
                return {"kind":"empty"}
            if case in actions:
                return {"kind":"public"}
            return {"kind":"dialog","outside":[12,350],"closeCount":1}
        page.evaluate = AsyncMock(side_effect=view)
        with patch("asyncio.sleep",new=AsyncMock()):
            try:
                notice = await session._inspect("pinterest","feed",int(case) if case.isdigit() else 200)
            except AccessRestricted:
                assert case=="429" and not actions
                continue
            assert case!="429"
            expected = {"close":["close"],"late":["close"],"escape":["close","escape"],
                        "outside":["close","escape","outside"],"empty":["close"],
                        "stuck":["close","escape","outside"]}.get(case,[])
            assert actions==expected,(case,actions)
            assert isinstance(notice,WaitingForUser)==(case in ("401","challenge","required","empty","stuck"))
            if case in ("stuck","empty"):
                assert isinstance(await session.resume(),WaitingForUser) and actions==expected
                page.evaluate.side_effect = lambda script: {"kind":"public"}
                page.locator.return_value.count.return_value = 0
                assert await session.resume() is None
    print("PASS Pinterest guest close/Escape/backdrop, public, stuck, empty, resume, challenge, mandatory, 401/429")


async def pin_ready(session):
    from dev_platformsearcher.browser_session import _PIN_VIEW
    stable = 0
    for _ in range(40):
        async def inspect(page):
            return await page.evaluate(_PIN_VIEW)
        result = await session.perform("Pinterest","feed",inspect)
        if isinstance(result,WaitingForUser):
            return False
        stable = stable+1 if result["kind"]=="public" and not session._waiting else 0
        if stable >= 3:
            print("pin_via",result["via"],"stable_checks",stable)
            return True
        await asyncio.sleep(.3)
    return False


async def detail_cases(folder):
    from dev_platformsearcher.task_state import TaskState
    from contextlib import redirect_stdout
    import io
    search="https://www.pinterest.com/search/pins/?q=red%20castle"
    for case in ("pass","wall","restricted","missing_image","other","no_card","detail_wall"):
        task=TaskState.create(folder/"probe","test",1)
        page=Mock(url=search)
        element=Mock(evaluate=AsyncMock(return_value=True))
        async def click(**kwargs):
            page.url="https://www.pinterest.com/" if case=="other" else "https://www.pinterest.com/pin/123/"
        element.click=AsyncMock(side_effect=click)
        handle=Mock(dispose=AsyncMock())
        handle.as_element.return_value=None if case=="no_card" else element
        page.evaluate_handle=AsyncMock(return_value=handle)
        page.evaluate=AsyncMock(return_value=case!="missing_image")
        async def perform(platform,tab,operation):
            if case=="restricted":
                raise AccessRestricted("test")
            if case=="wall" or (case=="detail_wall" and page.url!=search):
                return WaitingForUser("test")
            return await operation(page)
        driver=Mock(_step=AsyncMock(return_value={"url":"https://www.pinterest.com/pin/123/"}))
        with redirect_stdout(io.StringIO()),patch("asyncio.sleep",new=AsyncMock()):
            try:
                rc=await open_public_pin(SimpleNamespace(perform=perform),driver,task,search)
                assert (rc==0)==(case=="pass") and case!="restricted"
            except AccessRestricted:
                assert case=="restricted"
        assert element.click.await_count==int(case not in ("no_card","wall","restricted"))
        assert driver._step.await_count==int(case=="pass")
        assert task.progress().used==int(case in ("pass","missing_image"))
    print("PASS public detail probe: single click, budget, image, wrong destination, wall, restriction, no candidate")


async def offline(folder):
    import c01
    sys.addaudithook(c01.guard)
    with patch.dict(os.environ,{"MPS_PROXY_CA_FILE":"test-ca.pem"},clear=True), patch(
            "ssl.create_default_context") as factory:
        BrowserProxy("proxy.invalid",80,False,b"")
        factory.assert_not_called()
        BrowserProxy("proxy.invalid",443,True,b"")
        factory.return_value.load_verify_locations.assert_called_once_with(cafile="test-ca.pem")
        print("PASS custom CA only for TLS upstream")
    with patch.dict(os.environ,{"https_proxy":TEST_PROXY},clear=True):
        proxy = BrowserProxy.from_env()
        await exchange(proxy,b"CONNECT example.invalid:443 HTTP/1.1",b"\x16\x03opaque-tunnel")
        await exchange(proxy,b"POST http://example.invalid/ HTTP/1.1\r\nContent-Length: 4",b"body")
        print("PASS CONNECT and HTTP Basic replacement, percent decoding, bidirectional relay")
    with patch.dict(os.environ,{"HTTPS_PROXY":"http://sample:synthetic@proxy.invalid:bad"},clear=True):
        try:
            BrowserProxy.from_env()
        except ValueError as exc:
            assert "synthetic" not in str(exc)
        else:
            raise AssertionError("malformed proxy accepted")
    for env,enabled,fail in [
        ({},False,False), ({"https_proxy":"http://proxy.invalid:8080"},False,False),
        ({"HTTPS_PROXY":TEST_PROXY},True,False), ({"https_proxy":TEST_PROXY},True,True),
    ]:
        server = Mock(sockets=[Mock(getsockname=lambda:("127.0.0.1",45678))],wait_closed=AsyncMock())
        listen = AsyncMock(return_value=server)
        context = Mock(pages=[Mock()],close=AsyncMock())
        launch = AsyncMock(return_value=context,side_effect=RuntimeError("launch") if fail else None)
        driver = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch),stop=AsyncMock())
        playwright = SimpleNamespace(start=AsyncMock(return_value=driver))
        api = SimpleNamespace(async_playwright=lambda:playwright)
        with (patch.dict(os.environ,env,clear=True), patch("asyncio.start_server",listen),
              patch.dict(sys.modules,{"playwright.async_api":api})):
            session = BrowserSession(BrowserConfig(folder,2))
            try:
                async with session:
                    assert not fail
                    if enabled:
                        accept,host,port = listen.await_args.args
                        assert (host,port)==("127.0.0.1",0)
                        writers = [Writer(),Writer()]
                        accept(asyncio.StreamReader(),writers[0])
                        await asyncio.sleep(0)
                        accept(asyncio.StreamReader(),writers[1])
                    else:
                        assert session._proxy is None
            except RuntimeError as exc:
                assert fail and str(exc)=="launch"
            opts = launch.await_args.kwargs
            assert not {"https_proxy","HTTPS_PROXY"} & opts["env"].keys()
            assert "demo" not in str(opts) and "upstream.invalid" not in str(opts)
            if enabled:
                assert opts["proxy"]["server"]=="http://127.0.0.1:45678"
                assert set(opts["proxy"]["bypass"].split(","))=={"127.0.0.1","localhost","[::1]"}
                assert opts["user_agent"]==PROXY_USER_AGENT and not opts.get("ignore_https_errors",False)
                server.close.assert_called_once()
                server.wait_closed.assert_awaited_once()
                if not fail:
                    assert all(w.closed for w in writers)
            else:
                assert not {"proxy","user_agent","ignore_https_errors"} & opts.keys()
                listen.assert_not_called()
            assert session._proxy is None
            driver.stop.assert_awaited_once()
    await navigation(folder)
    await guest_cases(folder)
    await detail_cases(folder)
    assert not c01.BLOCKED
    print("PASS no proxy, unauthenticated, upper/lower env, UA, TLS, redaction, shutdown, launch failure")
    print("OFFLINE PASS model=0 langsmith=0")


async def pinterest(folder):
    if BrowserProxy.from_env() is None:
        raise RuntimeError("missing authenticated proxy")
    async with BrowserSession(BrowserConfig(folder,2,headed=False)) as session:
        for name,path in (("home","/"),("search","/search/pins/?q=red%20castle")):
            try:
                result = await session.navigate("Pinterest","feed","https://www.pinterest.com"+path)
            except NavigationTimeout as exc:
                status = session._statuses.get("feed") if str(exc)=="dom_or_content" else None
                print(name,"NOT_VERIFIED",str(exc),"status",status)
                return 1
            except AccessRestricted:
                print(name,session._statuses.get("feed"),"RESTRICTED")
                return 1
            if isinstance(result,WaitingForUser):
                print(name,session._statuses.get("feed"),"WAITING_FOR_USER")
                return 1
            print(name,result)
            if result!=200:
                return 1
            if name=="search":
                page=session._pages["feed"]
                links = page.locator('a[href*="/pin/"]')
                from playwright.async_api import TimeoutError as PlaywrightTimeout
                try:
                    await links.first.wait_for(state="attached",timeout=8000)
                except PlaywrightTimeout:
                    print("pin_content NOT_VERIFIED")
                print("pin_links",await links.count())
    print("HTTP PASS model=0 langsmith=0")
    return 0


class SearchProbe(BrowserSession):
    """Keep only geometry and safe control labels, never form values or raw HTML."""
    async def capture(self, page, phase):
        from dev_platformsearcher.browser_session import _PIN_VIEW
        view = await page.evaluate(_PIN_VIEW)
        entry = dict(phase=phase, view=view, actions=list(self.pin_actions))
        if view["kind"] not in ("restricted","challenge","required"):
            entry["dom"] = await page.evaluate(r"""() => {
              const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible';
              const rect=e=>{
                const r=e.getBoundingClientRect();
                return [r.x,r.y,r.width,r.height].map(Math.round);
              };
              const modal='[role=dialog],dialog,[aria-modal=true]';
              const pwd=[...document.querySelectorAll('input[type=password]')].find(visible);
              const parents=[];
              for(let e=pwd?.parentElement;e && e!==document.body && parents.length<14;e=e.parentElement)
                parents.push([e.tagName,e.matches(modal),getComputedStyle(e).position,rect(e)]);
              const dialog=pwd?.closest(modal);
              let panel=null;
              for(let e=pwd?.parentElement;e && e!==dialog && e!==document.body;e=e.parentElement){
                const [x,y,w,h]=rect(e);
                if(x>=0 && y>=0 && w>=240 && w<innerWidth*.9 && h>=250) panel=e;
              }
              const describe=b=>{
                const safe=v=>!v?null:/^(?:close|dismiss|login|log in|sign up|not now|cancel|clear|continue|maybe later|modal.close|[×✕✖x]|关闭|暂不|取消|登录|注册)(?:[ -](?:the|sign|up|log|in|search|button|dialog|modal|icon|login|popup|window|as|guest|signup))*$/i.test(v)?v:'other';
                const refs=(b.getAttribute('aria-labelledby')||'').split(/\s+/);
                const [x,y,w,h]=rect(b);
                const hit=document.elementFromPoint(x+w/2,y+h/2);
                return {rect:[x,y,w,h],in_dialog:!!b.closest(modal),tag:b.tagName,
                  hit:!!hit && b.contains(hit),disabled:!!b.disabled,submit:!!b.form && b.type==='submit',
                  labelled:safe(refs.map(id=>document.getElementById(id)?.textContent).join(' ').trim()),
                  svg_title:safe(b.querySelector('svg title')?.textContent?.trim()),
                  images:b.querySelectorAll('img').length,
                  loaded:!!b.querySelector('img')?.naturalWidth,
                  tile:!!b.closest('[data-grid-item],[data-pin-id],[data-test-id="pin"],[data-test-id="pinWrapper"]'),
                  aria:safe(b.getAttribute('aria-label')),
                  title:safe(b.getAttribute('title')),icon:safe(b.querySelector('svg')?.getAttribute('aria-label')),
                  test:safe(b.getAttribute('data-test-id')),text:safe(b.innerText?.trim())};
              };
              const controls=[...document.querySelectorAll('button,[role=button],a[href],[tabindex],[aria-label],[data-test-id],svg')].filter(visible);
              const inside=controls.filter(b=>b.closest(modal));
              const outside=controls.filter(b=>!b.closest(modal) && b.matches('button,[role=button]'));
              const buttons=[...inside,...outside.slice(0,40)].map(describe);
              const pins=[...document.querySelectorAll('a[href*="/pin/"]')];
              return {parents,buttons,dialog_controls:inside.length,panel:panel?rect(panel):null,dialogs:[...document.querySelectorAll(modal)].filter(visible).length,
                      pin_nodes:pins.length,pin_boxes:pins.filter(visible).length};
            }""")
            if phase != "poll":
                try:
                    await page.screenshot(path=self.evidence/(phase+".png"),timeout=3000,
                        mask=[page.locator("input,textarea,iframe,video,canvas,[contenteditable=true],img")])
                    panel = entry["dom"]["panel"]
                    if panel and view["kind"]=="dialog":
                        x,y,w,h=panel
                        # Capture only the blank-profile dialog header, without masks
                        # from unrelated images painted behind the modal.
                        await page.screenshot(path=self.evidence/(phase+"-header.png"),timeout=3000,
                            clip=dict(x=x,y=y,width=w,height=min(96,h)),
                            mask=[page.locator("input,textarea,iframe,video,canvas,[contenteditable=true]"),
                                  page.locator('[role=dialog] img,dialog img,[aria-modal=true] img')])
                except Exception as exc:
                    entry["screenshot_error"] = type(exc).__name__
        with (self.evidence/"observations.jsonl").open("a",encoding="utf8") as dest:
            dest.write(json.dumps(entry,ensure_ascii=False)+"\n")
        print("guest_view",phase,view["kind"],view.get("reason",view.get("via","")),"close",view.get("closeCount",0),
              "dialog_controls",entry.get("dom",{}).get("dialog_controls"),
              "pins",entry.get("dom",{}).get("pin_nodes"),flush=True)

    async def _pin_access(self, slot, page):
        from dev_platformsearcher.browser_session import _PIN_VIEW
        view = await page.evaluate(_PIN_VIEW)
        if view["kind"]=="dialog" and not self.recorded:
            self.recorded=True
            await self.capture(page,"before")
        result = await super()._pin_access(slot,page)
        if self.recorded and not self.after:
            self.after=True
            await self.capture(page,"after")
        return result


_DETAIL_IMAGE = r"""() => {
  const images=document.querySelectorAll('[data-test-id="closeup-image"] img, img[data-test-id="closeup-image"], [data-test-id="pin-closeup"] img, img[elementtiming="closeupImage"], [data-test-id="closeup-visual-container"] img');
  return [...images].some(img=>{
    const r=img.getBoundingClientRect(), s=getComputedStyle(img);
    if (!img.complete || !img.naturalWidth || s.visibility!=='visible' || +s.opacity===0 ||
        img.closest('[inert],[aria-hidden=true]')) return false;
    const x=Math.max(0,r.left), y=Math.max(0,r.top);
    const w=Math.min(innerWidth,r.right)-x, h=Math.min(innerHeight,r.bottom)-y;
    if (w<96 || h<96) return false;
    const hit=document.elementFromPoint(x+w/2,y+h/2);
    return hit===img || !!hit?.closest('[data-test-id="closeup-image"],[data-test-id="closeup-visual-container"]')?.contains(img);
  });
}"""


async def open_public_pin(session,driver,task,search):
    """Single ordinary click on a visible search result. No navigation retries."""
    from dev_platformsearcher.browser_session import _PIN_VIEW
    from dev_platformsearcher.task_state import WorkKey
    from playwright.async_api import TimeoutError as PlaywrightTimeout
    import re

    if not task.progress().remaining:
        return 1

    async def choose(page):
        if page.url != search:
            return "unexpected_search_url"
        handle = await page.evaluate_handle(_PIN_VIEW,"pin")
        try:
            element = handle.as_element()
            if element is None:
                return "no_candidate"
            # Do not click advertising, external destinations or new-window controls.
            if not await element.evaluate("""e=>{
                const link=e.closest('a[href]');
                if(link && (link.origin!==location.origin || !link.pathname.startsWith('/pin/') ||
                   (link.target && link.target!=='_self'))) return false;
                return !e.closest('[data-promoted=true],[data-test-id*=promoted i]');
            }"""):
                return "ineligible_target"
            try:
                await element.click(timeout=1500)
            except PlaywrightTimeout:
                return "click_blocked"
            return "clicked"
        finally:
            await handle.dispose()

    for _ in range(50):
        outcome=await session.perform("Pinterest","feed",choose)
        if isinstance(outcome,WaitingForUser):
            print("NOT_VERIFIED WAITING_FOR_USER search")
            return 1
        if outcome!="no_candidate":
            break
        await asyncio.sleep(.2)
    print("public_pin",outcome,flush=True)
    if outcome!="clicked":
        return 1

    entered=None
    async def detail(page):
        nonlocal entered
        if page.url==search:
            return "pending"
        match=re.fullmatch(r"https://www\.pinterest\.com/pin/(?:[^/?#]*--)?([0-9]+)/?(?:[?#].*)?",page.url)
        if not match:
            return "unexpected_destination"
        if entered is None:
            entered=match[1]
            task.enter_detail(WorkKey("pinterest",entered))
        elif entered!=match[1]:
            return "unexpected_destination"
        if not await page.evaluate(_DETAIL_IMAGE):
            return "pending"
        return page.url

    for _ in range(60):
        target=await session.perform("Pinterest","feed",detail)
        if isinstance(target,WaitingForUser):
            print("NOT_VERIFIED WAITING_FOR_USER detail")
            return 1
        if target!="pending":
            break
        await asyncio.sleep(.2)
    if target in ("pending","unexpected_destination"):
        print("NOT_VERIFIED",target,"used",task.progress().used)
        return 1
    state=await driver._step("feed",target,"state")
    if isinstance(state,WaitingForUser):
        print("NOT_VERIFIED WAITING_FOR_USER bridge")
        return 1
    if (not isinstance(state,dict) or state.get("url")!=target
            or await session.perform("Pinterest","feed",detail)!=target):
        print("NOT_VERIFIED detail_not_confirmed")
        return 1
    print("DETAIL PASS visible_image=true same_target=true used=1 model=0 langsmith=0")
    return 0


async def bridge_search(folder, *, detail=False):
    """One headed search navigation, then verify OpenCLI on that same target."""
    from dev_platformsearcher.opencli_executor import OpenCLIExecutor, OpenCLIError
    from dev_platformsearcher.task_state import TaskState
    from dev_platformsearcher.work_store import WorkStore

    if BrowserProxy.from_env() is None:
        print("NOT_VERIFIED authenticated_proxy_missing")
        return 1
    tools = CODE/"tools"
    url = "https://www.pinterest.com/search/pins/?q=red%20castle"
    task = TaskState.create(folder/"tasks","OpenCLI public probe",int(detail))
    async with SearchProbe(BrowserConfig(folder/"profile",2,headed=True),
                              extension_dir=tools/"opencli-extension") as session:
        session.evidence = Path(tempfile.mkdtemp(prefix="search-",dir=folder.parent))
        session.recorded = session.after = False
        print("evidence",session.evidence,flush=True)
        driver = OpenCLIExecutor(session,WorkStore(task),platform="Pinterest",
                                 landing="https://www.pinterest.com/",
                                 executable=tools/"node_modules/.bin/opencli")
        try:
            status = await session.navigate("Pinterest","feed",url)
            if isinstance(status,WaitingForUser):
                print("NOT_VERIFIED WAITING_FOR_USER before bind")
                return 1
            print("search",status,flush=True)
            if status != 200:
                return 1
            if detail:
                return await open_public_pin(session,driver,task,url)
            # _step checks the target ID and URL, binds and unbinds. No detail or snapshot.
            result = await driver._step("feed",url,"state")
            if isinstance(result,WaitingForUser):
                print("NOT_VERIFIED WAITING_FOR_USER")
                return 1
            if not isinstance(result,dict) or result.get("url")!=url:
                print("NOT_VERIFIED state_mismatch")
                return 1
            if not await pin_ready(session):
                print("NOT_VERIFIED waiting_or_no_visible_pin")
                return 1
            print("pin_visible_and_unobstructed=true", "dismissal_observed="+str(bool(session.pin_actions)))
        except AccessRestricted:
            print("RESTRICTED",session._statuses.get("feed"))
            return 1
        except OpenCLIError as exc:
            print("NOT_VERIFIED",str(exc))
            return 1
        finally:
            page = session._pages["feed"]
            if session._statuses.get("feed")==200 and not page.is_closed():
                if page.url == url:
                    await session.capture(page,"final")
                elif detail and page.url.startswith("https://www.pinterest.com/pin/"):
                    print("guest_view final detail", "used",task.progress().used)
                else:
                    print("guest_view final redirected", "login_route" if "/login" in page.url else "other")
            print("guest_actions",session.pin_actions)
            print("bridge_workers",sum(w.url.startswith("chrome-extension://")
                                       for w in session._context.service_workers))
            for op in driver.operations:
                print(op.command,op.error or "OK",round(op.elapsed_ms),"ms")
    print("OPENCLI PASS same_target model=0 langsmith=0")
    return 0


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--pinterest",action="store_true")
    mode.add_argument("--opencli-search",action="store_true")
    mode.add_argument("--opencli-detail",action="store_true")
    args=parser.parse_args()
    os.environ.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false")
    root=CODE.parent/".scratch/tmp/browser-proxy"
    root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        if not (args.pinterest or args.opencli_search or args.opencli_detail):
            asyncio.run(offline(Path(tmp)))
        else:
            try:
                check = pinterest(Path(tmp)) if args.pinterest else bridge_search(Path(tmp),detail=args.opencli_detail)
                sys.exit(asyncio.run(check))
            except Exception as exc:
                print("NOT_VERIFIED",type(exc).__name__)
                sys.exit(1)
