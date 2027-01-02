"""Offline reference/stop contract and synthetic DOM probe, with no browser or network."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from dev_platformsearcher.browser_collection import BrowserFeed, permitted, ref
from dev_platformsearcher.browser_operations import OBSERVE, CapabilityError, button, observation
from dev_platformsearcher.browser_session import WaitingForUser
from dev_platformsearcher.browser_use_executor import _command, BrowserUseError, BrowserUseExecutor
from dev_platformsearcher.task_planning import ResponseError

URL="https://example.invalid/list"


def dom():
    # Evaluate the actual shared observation with synthetic DOM primitives in Node.
    result=subprocess.run(["node"],input="""
const scan=()=>"""+OBSERVE+""";
const location=new URL('https://example.invalid/list');
const scrollY=0,innerWidth=800,innerHeight=600,getComputedStyle=()=>({visibility:'visible',opacity:1});
let covered=false, login=false, publicContent=true;
function element(text,tag,top){
 return {innerText:text,tagName:tag,disabled:false,closest:()=>null,contains:x=>x===this,
 getAttribute:()=>null,querySelector:()=>null,getBoundingClientRect:()=>({left:10,top,right:200,bottom:top+60})};
}
const a=Object.assign(element('Visible','A',0),{href:'https://example.invalid/view?key=1',
 protocol:'https:',relList:{contains:()=>false},hasAttribute:()=>false});
const b=element('Load more','BUTTON',100);
const password=element('','INPUT',300);
const img=Object.assign(element('','IMG',200),{complete:true,naturalWidth:200});
for(const e of [a,b,img,password]) e.contains=x=>x===e;
const document={title:'List',readyState:'complete',documentElement:{scrollHeight:600},
 elementFromPoint:(x,y)=>covered?null:y<100?a:y<200?b:y<300?img:password,
 querySelectorAll:s=>s.startsWith('input')?(login?[password]:[]):
 s==='a[href], img, video, canvas'?(publicContent?[a,img]:[]):s==='a[href]'?[a]:s.startsWith('button,')?[b]:s.startsWith('img,')?[img]:[]};
let data=scan();
login=true;
if(scan().loginOnly)throw Error('inline login blocked public content');
publicContent=false;
if(!scan().loginOnly)throw Error('login-only page allowed');
covered=true;
if(scan().nodes.length)throw Error('occlusion');
console.log(JSON.stringify(data));
""",text=True,stdout=subprocess.PIPE,check=True)
    data=observation(json.loads(result.stdout),URL)
    assert [n["type"] for n in data["nodes"]]==["link","button","media"]
    return data


async def run():
    from dev_platformsearcher.task_state import WorkKey
    from dev_platformsearcher.opencli_executor import OpenCLIError, OpenCLIExecutor
    bridge = OpenCLIExecutor(None,None,platform="fixture",landing=URL)
    envs = []
    async def subprocess_stub(*args, **kwargs):
        envs.append(kwargs["env"])
        if len(envs)==1:
            # The extension's longest reconnect backoff exceeds the old 15 s budget.
            assert int(kwargs["env"]["OPENCLI_BROWSER_CONNECT_TIMEOUT"])>30
            body = dict(ok=True,data={"target":"fixture"})
            status = 0
        else:
            body = dict(ok=False,error=dict(code="BROWSER_CONNECT",
                message="Browser Bridge extension not connected"))
            status = 1
        return SimpleNamespace(returncode=status,
            communicate=AsyncMock(return_value=(json.dumps(body).encode(),b"")))
    with patch("asyncio.create_subprocess_exec",side_effect=subprocess_stub):
        assert await bridge._call("feed","fixture","bind")=={"target":"fixture"}
        try:
            await bridge._call("feed","fixture","bind")
        except OpenCLIError as exc:
            assert str(exc)=="BROWSER_CONNECT"
            assert bridge.operations[-1].connection_stage=="extension_registration"
        else:
            raise AssertionError("expected connection failure")
    bridge.session = SimpleNamespace(_extension=Path("bridge"))
    worker = SimpleNamespace(url="chrome-extension://fixture/dist/background.js",
                             evaluate=AsyncMock(return_value="fixture2"))
    await bridge._select_bridge_profile(SimpleNamespace(context=SimpleNamespace(service_workers=[worker])))
    assert bridge.profile=="fixture2"
    requested = "https://example.invalid/works/one?id=9&utm_source=fixture"
    key = WorkKey("example.invalid","one")
    executor = object.__new__(BrowserUseExecutor)
    executor._lock = asyncio.Lock()
    executor._stopped = False
    executor.platform = "example.invalid"
    executor.origin = ("https","example.invalid",None)
    executor.session_navigation = True
    page = SimpleNamespace(url="https://example.invalid/works/one?id=9")
    async def perform(platform,tab,operation):
        return await operation(page)
    executor.session = SimpleNamespace(cdp_endpoint=True,navigate=AsyncMock(return_value=200),perform=perform)
    executor.store = SimpleNamespace(task=SimpleNamespace(visited=lambda:[],enter_detail=Mock(),
        progress=lambda:SimpleNamespace(remaining=15)),captures=lambda key:[],save=Mock())
    executor.observe = AsyncMock(return_value={"url":page.url})
    await executor.detail(key,requested,lambda view:dict(metadata=view))
    executor.observe.assert_awaited_once_with("detail",page.url)
    executor.store.task.enter_detail.assert_called_once_with(key)
    executor.store.task.enter_detail.reset_mock()
    executor.observe.reset_mock()
    service = SimpleNamespace(_activity=Mock(),task=executor.store.task)
    feed = BrowserFeed(service,executor,lambda:executor,"example.invalid",URL)
    async def read_detail(key,url,instruction):
        return await executor.detail(key,url,lambda view:dict(metadata=view))
    feed._resolve = read_detail
    for changed,code in (
            ("https://example.invalid/works/one?id=10","detail_redirect_identity_changed"),
            ("https://other.invalid/works/one?id=9","detail_redirect_outside_origin")):
        page.url = changed
        assert await feed.resolve(key,requested,"") is None
        service._activity.assert_called_with("collector","detail_skipped",reason=code,
                                             diagnostic_code=code,source=requested,actual_url=changed)
    executor.observe.assert_not_awaited()
    executor.store.task.enter_detail.assert_not_called()

    from dev_platformsearcher.browser_session import AccessRestricted, DetailFailure, NavigationAborted
    opencli = OpenCLIExecutor(executor.session,executor.store,platform="example.invalid",
                              landing=URL,session_navigation=True)
    opencli.observe = AsyncMock()
    matching = "https://example.invalid/works/one/?id=9"
    page.url = matching
    aborted = NavigationAborted("about:blank")
    executor.session.navigate.side_effect = [aborted,200]
    await opencli.detail(key,requested,lambda view:dict(metadata={}))
    opencli.observe.assert_awaited_once_with("detail",matching)
    assert [op.error for op in opencli.operations if op.command=="navigate"]==["ERR_ABORTED",None]
    executor.store.task.enter_detail.reset_mock()
    executor.session.navigate.side_effect = [aborted,aborted,200]
    for expected in ("ERR_ABORTED","detail_redirect_identity_changed"):
        page.url = "https://example.invalid/works/other/?id=9"
        try:
            await opencli.detail(key,requested,lambda view:dict(metadata={}))
        except DetailFailure as exc:
            assert str(exc)==expected
        else:
            raise AssertionError("bad detail continued")
    executor.store.task.enter_detail.assert_not_called()
    executor.session.navigate.reset_mock()
    executor.session.navigate.side_effect = AccessRestricted("restricted",code="http_429",http_status=429)
    try:
        await opencli.detail(key,requested,lambda view:dict(metadata={}))
    except AccessRestricted:
        executor.session.navigate.assert_awaited_once()
    else:
        raise AssertionError("access restriction swallowed")


    from dev_platformsearcher import browser_use_executor
    from dev_platformsearcher.browser_use_executor import DetailCommunicationError
    from dev_platformsearcher.task_state import WorkKey
    store = SimpleNamespace(captures=lambda key:[],save=Mock(return_value="saved"),
        task=SimpleNamespace(visited=lambda:[],progress=lambda:SimpleNamespace(remaining=15)))
    executor = BrowserUseExecutor(SimpleNamespace(),store,platform="example.invalid",landing=URL)
    executor._read = AsyncMock(side_effect=[BrowserUseError("navigation_http_503"),{"snapshot":"ok"}])
    try:
        await executor.detail(WorkKey("example.invalid","1"),URL,lambda _: {})
    except DetailCommunicationError as exc:
        assert str(exc)=="navigation_http_503"
    else:
        raise AssertionError("item failure was not classified")
    store.save.assert_not_called()
    assert await executor.detail(WorkKey("example.invalid","2"),URL,lambda _: {})=="saved"
    executor._tmp = SimpleNamespace(cleanup=Mock(side_effect=PermissionError("synthetic Windows lock")))
    with patch.object(browser_use_executor.sys,"platform","win32"),patch("asyncio.sleep",AsyncMock()),patch(
            "dev_platformsearcher.browser_use_executor.logging.getLogger") as log:
        await executor.__aexit__(None,None,None)
    assert executor._tmp.cleanup.call_count==3
    log.return_value.warning.assert_called_once_with("browser_use_temp_cleanup_permission_denied")
    from langchain_core.messages import AIMessage
    from tempfile import TemporaryDirectory
    from dev_platformsearcher.config import MediaBudget, ReviewBudget
    from dev_platformsearcher.review_execution import PreviewDirective, ReviewExecutor
    from dev_platformsearcher.reviewer import _PROMPT
    from dev_platformsearcher.task_state import TaskState
    from dev_platformsearcher.work_store import WorkStore
    scratch = Path(__file__).resolve().parents[2]/".scratch"/"tmp"
    scratch.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=scratch) as tmp:
        job = TaskState.create(Path(tmp),"寻找二次元角色",1)
        key = WorkKey("fixture","anime")
        job.enter_detail(key)
        works = WorkStore(job)
        capture = works.save(key,URL,metadata={"title":"Blu-Anime Girl"},missing=("无可确认的作品预览",))
        model = SimpleNamespace(ainvoke=AsyncMock(side_effect=[
            AIMessage(content=json.dumps(dict(decision=False,reason="无可确认的作品预览无可用画面",evidence_note=""))),
            AIMessage(content=json.dumps(dict(decision=True,reason="据标题是二次元角色",evidence_note="未目视复核"))),
        ]))
        reviewer = ReviewExecutor(works,{"model":model,"system_prompt":_PROMPT},ReviewBudget(MediaBudget(4,4000,4),MediaBudget(4,4000,4),50))
        async def inline(function,*args):
            return function(*args)
        with patch("asyncio.to_thread",side_effect=inline):
            outcomes = []
            def report(*args):
                outcomes.append(args)
            first = await reviewer.attempt(capture,1,preview_state="first_missing",preview_report=report)
            assert isinstance(first,PreviewDirective) and not works.reviews(key,1)
            second = await reviewer.attempt(capture,1,preview_state="still_missing",preview_report=report)
            assert second.decision=="不通过" and "已补图" in second.reason
            assert model.ainvoke.await_count==2
            assert "当前缺图状态：初次缺图" in model.ainvoke.call_args_list[0].args[0][0].content
            assert "当前缺图状态：已补图仍缺图" in model.ainvoke.call_args_list[1].args[0][0].content
            assert outcomes==[("不通过","request_preview",True),("通过","不通过",True)]
            assert "Blu-Anime Girl" in model.ainvoke.call_args.args[0][-1].content[0]["text"]
    data=dom()
    assert permitted(URL,("https","example.invalid"))
    for url in ["https://outside.invalid","javascript:alert(1)","https://a:b@example.invalid"]:
        assert not permitted(url,("https","example.invalid"))
    for bad in [True,-1,4,"1.5","return document.cookie"]:
        try:
            ref(bad,{0,1,2})
        except ResponseError:
            continue
        raise AssertionError(bad)
    for text in ("Delete","Buy","Sign in","Download"):
        try:
            button(dict(type="button",name=text),False)
        except CapabilityError:
            continue
        raise AssertionError(text)
    stale=deepcopy(data)
    stale["nodes"][1]["name"]="Buy"
    h=SimpleNamespace(current_tab=lambda:dict(targetId="1"),switch_tab=lambda *a,**k:None,
                      page_info=lambda:dict(url=URL),js=lambda _:stale)
    try:
        _command(h,dict(target="1",expected=URL,action="click",node=data["nodes"][1],
                        viewport=data["viewport"],y=0,modal=False))
    except BrowserUseError as exc:
        assert str(exc)=="stale_reference"
    else:
        raise AssertionError("stale click")
    task=SimpleNamespace(visited=lambda:[],progress=lambda:SimpleNamespace(requirement=SimpleNamespace(version=1)))
    owner=SimpleNamespace(plan=SimpleNamespace(collector_instruction=lambda _: "read"))
    service=SimpleNamespace(task=task,exploration=owner,stopping=False,_activity=Mock(),browser=SimpleNamespace(config=SimpleNamespace(max_tabs=2)))
    driver=SimpleNamespace(feed=AsyncMock(return_value=data),observe=AsyncMock(return_value=data),
                           operate=AsyncMock(return_value=data))
    feed=BrowserFeed(service,driver,lambda:driver,"example.invalid",URL)
    with patch("asyncio.sleep",AsyncMock()),patch("dev_platformsearcher.browser_collection.ask",
              AsyncMock(return_value=dict(works=[0,0],action="end",target=None))):
        short=deepcopy(data)
        short["nodes"].pop(1)
        driver.feed.return_value=driver.observe.return_value=short
        assert len(await feed.fetch("x"))==1
        assert await feed.fetch("x") is None and driver.observe.await_count==2
        driver.observe.return_value=WaitingForUser("login")
        assert isinstance(await feed.fetch("x"),WaitingForUser)
        with patch.object(driver,"observe",AsyncMock(side_effect=CapabilityError("missing"))):
            try:
                await feed.fetch("x")
            except CapabilityError as exc:
                assert str(exc)=="missing"
            else:
                raise AssertionError("silent fallback")
        assert driver.operate.await_count==2
        driver.operate.reset_mock()
    search_url = "https://example.invalid/search?q=red+castle"
    landing = dict(data,searches=[dict(action="https://example.invalid/search",field="q")])
    irrelevant = dict(data,url=search_url,searches=[])
    search_driver = SimpleNamespace(feed=AsyncMock(side_effect=[landing,irrelevant]),
                                    operate=AsyncMock(),observe=AsyncMock())
    search_feed = BrowserFeed(service,search_driver,lambda:search_driver,"example.invalid",URL)
    decide = AsyncMock(return_value=dict(works=[],action="low_relevance",target=None))
    with patch("dev_platformsearcher.browser_collection.ask",decide):
        assert await search_feed.fetch("red castle") is None
    assert [c.args[0] for c in search_driver.feed.await_args_list]==[URL,search_url]
    decide.assert_awaited_once()
    search_driver.operate.assert_not_awaited()
    assert service.completion_evidence=={"low_relevance":True}

    feed.version = 1
    fresh = dict(data,y=data["y"]+20)
    with patch("asyncio.sleep",AsyncMock()):
        with patch.object(driver,"operate",AsyncMock(side_effect=[BrowserUseError("stale_view"),{}])) as op:
            with patch.object(driver,"observe",AsyncMock(return_value=fresh)):
                assert await feed.advance("scroll",None,dict(data,bottom=False)) is fresh
            assert op.await_count==2 and op.await_args.args[1] is fresh

        shifted = dict(fresh,nodes=list(reversed(data["nodes"])))
        old_button = next(i for i,node in enumerate(data["nodes"]) if node["type"]=="button")
        new_button = next(i for i,node in enumerate(shifted["nodes"]) if node["type"]=="button")
        with patch.object(driver,"operate",AsyncMock(side_effect=[BrowserUseError("stale_reference"),{}])) as op:
            with patch.object(driver,"observe",AsyncMock(return_value=shifted)):
                assert await feed.advance("more",old_button,data) is shifted
            assert op.await_args.args==("feed",shifted,"click",new_button)

        with patch.object(driver,"operate",AsyncMock(side_effect=BrowserUseError("stale_view"))) as op:
            with patch.object(driver,"observe",AsyncMock(return_value=fresh)):
                assert isinstance(await feed.advance("scroll",None,dict(data,bottom=False)),WaitingForUser)
            assert op.await_count==3
            service._activity.assert_called_with("collector","stale_view_exhausted",diagnostic_code="stale_view")
    modal = dict(data,modal=True,loginOnly=True,nodes=[
        dict(type="button",name="Sign in"),dict(type="button",name="",dismissLabel="Close dialog"),
        dict(type="button",name="×")])
    driver.observe.return_value = data
    with patch("asyncio.sleep",AsyncMock()):
        assert await feed.unobstructed("feed",modal) is data
        driver.operate.assert_awaited_once_with("feed",modal,"click",1)
        driver.observe.return_value = modal
        driver.operate.reset_mock()
        assert isinstance(await feed.unobstructed("feed",modal),WaitingForUser)
        assert driver.operate.await_count==2
        with patch.object(driver,"operate",AsyncMock(side_effect=BrowserUseError("click_failed"))):
            assert isinstance(await feed.unobstructed("feed",modal),WaitingForUser)
        assert isinstance(await feed.unobstructed("feed",dict(data,loginOnly=True)),WaitingForUser)
    button(dict(type="button",name="",dismissIcon=True),True)
    try:
        button(dict(type="button",name="Sign in",dismissIcon=True),True)
    except CapabilityError:
        pass
    else:
        raise AssertionError("login submit treated as dismiss")
    from contextlib import nullcontext
    from dev_platformsearcher.workflow import Workflow
    state = SimpleNamespace(_resume=asyncio.Event(),user_wait_seconds=.01,
                            _activity=Mock(),_span=lambda name:nullcontext())
    notice = WaitingForUser("login")
    assert not await Workflow.wait_for_user(state,notice)
    assert [c.args[1] for c in state._activity.call_args_list]==["WAITING_FOR_USER","user_wait_timeout"]
    asyncio.get_running_loop().call_soon(state._resume.set)
    assert await Workflow.wait_for_user(state,notice)
    driver.operate.reset_mock()
    for corrected in (True, False):
        invalid = dict(works=[99],action="scroll",target=None)
        retry = AsyncMock(side_effect=[invalid,dict(works=["0"],action="end",target=None)
                                       if corrected else dict(works=[99,0],action="next",target=99)])
        sparse = deepcopy(short)
        sparse["nodes"].insert(0,deepcopy(sparse["nodes"][-1]))
        driver.feed.return_value = sparse
        retry_feed = BrowserFeed(service,driver,lambda:driver,"example.invalid",URL)
        with patch("dev_platformsearcher.browser_collection.ask",retry):
            try:
                batch = await retry_feed.fetch("x")
                assert len(batch)==1 and batch[0].source==short["nodes"][0]["url"]
                if not corrected:
                    assert retry_feed.pending[:2]==("scroll",None)
            finally:
                driver.operate.assert_not_called()
        assert retry.await_count==2
        assert "上次引用无效" in retry.await_args.args[2]
        assert list(retry.await_args.args[3]["objects"]) == [0]
        assert retry.await_args.args[3]["allowed_refs"] == dict(works=[0],next=[0],more=[])
        driver.operate.assert_not_called()
    parse_error = ResponseError("collector","malformed_json_object")
    broken = AsyncMock(side_effect=[parse_error,parse_error,dict(works=[0],action="end",target=None)])
    recovering = BrowserFeed(service,driver,lambda:driver,"example.invalid",URL)
    driver.observe.return_value = sparse
    with patch("asyncio.sleep",AsyncMock()),patch("dev_platformsearcher.browser_collection.ask",broken):
        assert len(await recovering.fetch("x"))==1
    assert broken.await_count==3
    service._activity.assert_any_call("collector","validation_recovery",
                                      diagnostic_code="collector.malformed_json_object")
    driver.operate.assert_awaited_once()
    driver.operate.reset_mock()
    rejected = AsyncMock(return_value=dict(works=[99],action="next",target=99))
    driver.observe.return_value = sparse
    retry_feed = BrowserFeed(service,driver,lambda:driver,"example.invalid",URL)
    with patch("asyncio.sleep",AsyncMock()),patch("dev_platformsearcher.browser_collection.ask",rejected):
        try:
            await retry_feed.fetch("x")
        except CapabilityError as exc:
            assert str(exc)=="collector_no_valid_work_references"
        else:
            raise AssertionError("invalid references must stop after bounded recovery")
    assert rejected.await_count==6 and not retry_feed.seen
    assert driver.operate.await_count==2
    driver.operate.reset_mock()
    next_url = URL+"?page=2"
    next_only = dict(data,nodes=[dict(data["nodes"][0],url=next_url,rel="next")])
    next_view = dict(data,url=next_url)
    pager = SimpleNamespace(feed=AsyncMock(side_effect=[next_only,next_view]),
                            operate=AsyncMock())
    paging = BrowserFeed(service,pager,lambda:pager,"example.invalid",URL)
    with patch("dev_platformsearcher.browser_collection.ask",AsyncMock(side_effect=[
            dict(works=[],action="end",target=None),dict(works=[0],action="end",target=None)])):
        assert len(await paging.fetch("x"))==1
        assert paging.url==next_url and pager.feed.await_count==2
        pager.operate.assert_not_called()
    delayed_view = deepcopy(short)
    delayed_view["nodes"][0]["url"] = "https://example.invalid/delayed"
    delayed = SimpleNamespace(feed=AsyncMock(return_value=short),
                              observe=AsyncMock(side_effect=[short,delayed_view]),operate=AsyncMock())
    delayed_feed = BrowserFeed(service,delayed,lambda:delayed,"example.invalid",URL)
    with patch("asyncio.sleep",AsyncMock()),patch("dev_platformsearcher.browser_collection.ask",
              AsyncMock(return_value=dict(works=[0],action="end",target=None))):
        assert (await delayed_feed.fetch("x"))[0].source==short["nodes"][0]["url"]
        assert (await delayed_feed.fetch("x"))[0].source==delayed_view["nodes"][0]["url"]
    assert delayed.operate.await_count==2
    # Browser rendering and virtualized lists often remain identical for a few
    # observations after a scroll. They should keep waiting until a real timeout.
    stall_driver=SimpleNamespace(feed=AsyncMock(return_value=data),observe=AsyncMock(return_value=data),
                                 operate=AsyncMock(return_value=None))
    stall_feed=BrowserFeed(service,stall_driver,lambda:stall_driver,"example.invalid",URL)
    wait_ticks=[]
    async def ticking(_):
        wait_ticks.append(1)
    with patch("asyncio.sleep",side_effect=ticking),patch(
            "dev_platformsearcher.browser_collection.ask",
            AsyncMock(return_value=dict(works=[],action="scroll",target=None))):
        try:
            await stall_feed.fetch("x")
        except CapabilityError as exc:
            assert str(exc)=="feed_stalled"
        else:
            raise AssertionError("unchanged page was mistaken for new content")
    assert len(wait_ticks)>=12
    print("PASS DOM visibility, safe actions, stale ref, dedup, end, delayed feed, bounded stall, wait, no fallback")


if __name__=="__main__":
    asyncio.run(run())
