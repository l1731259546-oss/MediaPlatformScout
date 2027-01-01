"""Offline Web browser-mode startup using C11 fixtures. --stall tests real 45/120 s timers."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4
from unittest.mock import patch
from zipfile import ZipFile

from dev_platformsearcher import web_frontend as web


def child(mode, argv):
    from dev_platformsearcher import cli
    from functools import partial

    def offline():
        import c11
        root = Path(argv[argv.index("--root")+1])
        c11.setup(root,"offline","A",False)
        if mode == "error":
            from playwright.async_api import Error
            async def broken_navigation(page,url,**kw):
                raise Error("Page.goto: net::ERR_CONNECTION_REFUSED at https://demo:fakePass@scout.invalid/?key=privateQuery "
                            "API_KEY=syntheticSecret Authorization: Bearer fakeToken")
            c11.FakePage.goto = broken_navigation
        if mode in ("readiness-202","restricted-403"):
            from playwright.async_api import TimeoutError
            original_goto = c11.FakePage.goto
            async def status_navigation(page,url,**kw):
                response = await original_goto(page,url,**kw)
                if url.startswith(c11.BASE+"#scout-"):
                    response.status = 202 if mode=="readiness-202" else 403
                return response
            original_wait = c11.FakePage.wait_for_function
            async def wait_for_content(page,*args,**kwargs):
                if not page.url.startswith(c11.BASE+"#scout-"):
                    return await original_wait(page,*args,**kwargs)
                assert mode=="readiness-202","restricted page waited for content"
                raise TimeoutError("synthetic readiness timeout")
            c11.FakePage.goto = status_navigation
            c11.FakePage.wait_for_function = wait_for_content
        if mode == "capability":
            from dev_platformsearcher.browser_operations import CapabilityError
            original_evaluate = c11.FakePage.evaluate
            async def unreadable_list(page,script):
                if script == c11.fixture_source._LINKS:
                    raise CapabilityError("no_readable_work_links")
                return await original_evaluate(page,script)
            c11.FakePage.evaluate = unreadable_list
        if mode == "stall":
            async def stalled_browser(session):
                await asyncio.sleep(300)
            c11.BrowserSession.__aenter__ = stalled_browser

    assert argv[0]=="--web-worker"
    return cli.main(argv[1:],local_worker=partial(cli.run_web_worker, setup=offline))


def test(stall,fail,block=None):
    import c11
    root = c11.CODE.parent/".scratch/tmp/web-startup"/uuid4().hex/"opencli"
    root.mkdir(parents=True)
    os.environ.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false")
    app = web.Console(root,["--browser-url","https://wrong.invalid/","--platform","fixture"])
    assert app.startup_timeout==120 and app.prefix[-1]=="--web-worker"
    app.prefix = (*app.prefix[:-3],str(Path(__file__).resolve()),"--child",
                  block or ("stall" if stall else "error" if fail else "normal"),app.prefix[-1])
    start = time.monotonic()
    if fail or block:
        app.result_inbox = root/"inbox"
    screenshot = patch("dev_platformsearcher.result_bundle.report_screenshot",return_value=None)
    screenshot.start()
    try:
        app.submit(dict(action="start", requirement=c11.REQUEST,limit=3,browser_url=c11.BASE+"page0"))
        proc = app.proc
        while time.monotonic()-start < 145:
            state = json.loads(app.snapshot())
            if not state["busy"]:
                break
            time.sleep(.1)
        elapsed = time.monotonic()-start
        assert not state["busy"] and proc.poll() is not None
        stages = [line.split(" · ",1)[1] for line in state["startup_log"]]
        assert "启动 Chromium · opencli" in stages, stages
        if fail:
            assert proc.returncode and state["phase"]=="failed" and state["used"]==0
            assert all(v in state["diagnostic"] for v in ("页面导航","Error","ERR_CONNECTION_REFUSED","broken_navigation"))
            assert all(v not in str(state) for v in ("privateQuery","fakePass","syntheticSecret","fakeToken"))
            assert "接入任务源与事件流 · Error" not in state["message"]
            ready, = app.result_inbox.glob("*/ready.json")
            with ZipFile(ready.with_name("result.zip")) as bundle:
                failure = json.loads(bundle.read("logs/diagnostics.json"))["failure"]
                assert failure["type"]=="Error" and failure["stage"]=="Collector · 页面导航"
                assert any("broken_navigation" in frame for frame in failure["stack"])
                summary = bundle.read("summary.md").decode()
                assert "broken_navigation" in summary and "ERR_CONNECTION_REFUSED" in summary
                for name in bundle.namelist():
                    payload = bundle.read(name)
                    assert all(v.encode() not in payload for v in ("privateQuery","fakePass","syntheticSecret","fakeToken"))
        elif block:
            expected = {
                "readiness-202": ("navigation_blocked","NavigationTimeout","document_readiness",202),
                "restricted-403": ("access_restricted","AccessRestricted","http_403",403),
                "capability": ("navigation_blocked","CapabilityError","no_readable_work_links",None),
            }[block]
            reason, kind, code, status = expected
            assert state["used"]==0 and state["message"]==reason, state
            ready, = app.result_inbox.glob("*/ready.json")
            with ZipFile(ready.with_name("result.zip")) as bundle:
                diagnostic = json.loads(bundle.read("logs/diagnostics.json"))
                failure = diagnostic["failure"]
                assert (failure["type"],failure["code"],failure.get("http_status"))==(kind,code,status)
                assert failure["stack"] and code in diagnostic["codes"]
                assert code in bundle.read("summary.md").decode()
            network = c11.read(root/"network.jsonl")
            assert sum(row["path"]=="" for row in network)==1
        elif stall:
            assert 119 <= elapsed < 140 and state["phase"]=="failed", state
            assert "启动超时" in state["message"] and "Chromium" in state["message"]
        else:
            assert proc.returncode==0 and state["phase"]=="finished",state
            assert "初始化三角色" in stages and "工作流已启动" in stages
            assert state["used"]==3 and state["reviews"] and "final.html" in state["reports"],state
        report = dict(stages=stages,seconds=round(elapsed,2),result="PASS",stall=stall,
                      phase=state["phase"],used=state["used"],reviews=len(state["reviews"]),
                      model=0,langsmith=0)
        (root/"startup.json").write_text(json.dumps(report,ensure_ascii=False),encoding="utf-8")
        print(root,report,flush=True)
    finally:
        app.close()
        screenshot.stop()


if __name__=="__main__":
    if sys.argv[1:2]==["--child"]:
        sys.exit(child(sys.argv[2],sys.argv[3:]))
    if "--blocked" in sys.argv:
        for mode in ("readiness-202","restricted-403","capability"):
            test(False,False,mode)
    else:
        test("--stall" in sys.argv,"--error" in sys.argv)
