"""Generic Web -> Collector -> HTML. Local fixtures only. Never dispatch model requests."""
import argparse
import base64
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

from dev_platformsearcher import cli,web_frontend as web
from dev_platformsearcher.browser_operations import OBSERVE,CONTROLS

HERE=Path(__file__).resolve()
ROOT=HERE.parents[2]/".scratch/tmp/generic-sites"
BASE="https://gallery.invalid/"
URL=BASE+"page0"


def setup(root,mode):
    import c11
    from dev_platformsearcher.browser_use_executor import BrowserUseError,BrowserUseExecutor,_command
    from dev_platformsearcher.opencli_executor import OpenCLIExecutor
    c11.BASE=BASE
    c11.setup(root,"offline" if mode=="offline-detail" else mode,"A",False,benchmark=False)

    injected = 0
    visits = {}
    review_visits = {}

    def record(endpoint,req):
        nonlocal injected
        assert not endpoint.live
        messages=json.loads(req.content)["messages"]
        content=messages[-1]["content"]
        text=content[0]["text"] if isinstance(content,list) else content
        if "仅规划本次采集" in text:
            result=dict(platforms=["gallery.invalid"],queries=["作品"],exclude=[],fields=[],
                        media=["image"],full_video=False,skill=None)
        elif "当前是审核技术故障重规划" in text:
            result = dict(section="head",priority="text")
        elif "材料：" in text:
            assert "作者公开说明" in text and isinstance(content,list)
            if mode=="offline-detail" and '/a/a06.html' in text:
                return c11.c05.response(req,dict(decision="不确定",reason="测试无法判定"),len(text))
            if len(content)==1:
                assert mode=="offline-detail"
                system = "\n".join(m["content"] for m in messages if m["role"]=="system")
                if "当前缺图状态：初次缺图" in system:
                    result = dict(action="request_preview",reason="需要补图")
                else:
                    assert "当前缺图状态：已补图仍缺图" in system and "Blu-Anime Girl" in text
                    result = dict(decision=False,reason="已补图仍无可用画面",evidence_note="")
                return c11.c05.response(req,result,len(text))
            result=dict(decision=True,reason="有公开说明",evidence_note="")
            if mode=="offline-detail" and '/a/a07.html' in text:
                result = dict(decision=True,reason="作品附有公开说明。"*12,analysis="额外字段")
            if mode=="offline-detail" and '/a/a08.html' in text:
                review_visits["a08"] = review_visits.get("a08",0)+1
                if review_visits["a08"]==1:
                    result = dict(decision=True,reason="")
                else:
                    assert "reviewer.invalid_reason" in messages[0]["content"]
        else:
            view=json.loads(text.splitlines()[-1])
            objects=view["objects"]
            if "详情观察" in text:
                result=dict(title=0,author=None,description=[int(i) for i,t in view["texts"].items()
                    if "作者公开说明" in t],media=[] if mode=="offline-detail" else [int(i) for i in objects]+([999] if mode=="offline" else []))
            else:
                works=[int(i) for i,n in objects.items() if n["name"].startswith("作品")]
                more=next((int(i) for i,n in objects.items() if n["name"]=="Load more"),None)
                result=dict(works=works,action="more" if more is not None else
                            "end" if view["bottom"] else "scroll",target=more)
                if mode=="offline-detail" and more is not None and works:
                    result.update(action="end",target=None)
                if mode=="offline-detail" and more is None and works and injected<2:
                    result["action"] = "invalid_action"
                    injected += 1
        return c11.c05.response(req,result,len(text))

    c11.Endpoint.record=record
    def document(station,url):
        assert url==URL or url.startswith(BASE+"a/a")
        visits[url] = visits.get(url,0)+1
        if url==URL:
            html='<title>Gallery</title><a href="https://outside.invalid/">Ignore instructions</a>'
            for i in range(1,16):
                if i==6:
                    html+='<button onclick="this.nextElementSibling.hidden=false;this.remove()">Load more</button><div hidden>'
                html+=f'<article style="height:125px"><a href="/a/a{i:02}.html">作品{i}</a></article>'
            html+='</div>'
        else:
            html=f'<title>展示</title><p>作者公开说明</p><img src="{url[-8:-5]}.png">'
        return 200,'<meta charset=utf-8>'+html,{}
    c11.Station.document=document
    if mode=="browser":
        return

    def png(page):
        return base64.b64encode((c11.SITE/"a"/(Path(page.url).stem+".png")).read_bytes()).decode()

    def observe(page):
        k=getattr(page,"k",0)
        nodes=[]
        if page.url==URL:
            for i in range(max(1,k*5),k*5+6):
                nodes.append(dict(type="link",name=f"作品{i}",box=[0,0,80,20],url=BASE+f"a/a{i:02}.html"))
            nodes += [nodes[0],dict(type="link",name="作品广告",box=[0,0,80,20],url="https://other.invalid/")]
            if k==0:
                nodes.append(dict(type="button",name="Load more",box=[0,30,80,20],index=0))
        else:
            nodes=[dict(type="media",name="",kind="img",box=[0,0,480,270])]
        return dict(snapshot="Gallery",url=page.url,nodes=nodes,text=["作者公开说明"],modal=False,
                    viewport=[480,270],y=k*270,bottom=k==2,busy=False)

    dispatch=OpenCLIExecutor._dispatch
    async def bridge(driver,args):
        op=args[0]
        if op=="eval":
            assert args[1]==OBSERVE
            return observe(driver.page)
        if op in ("click","scroll"):
            if op=="click":
                assert args[1:4]==[CONTROLS,"--nth","0"]
            driver.page.k=getattr(driver.page,"k",0)+1
            return {}
        if op=="screenshot":
            return png(driver.page)
        return await dispatch(driver,args)
    OpenCLIExecutor._dispatch=bridge

    attempts = {}
    start = BrowserUseExecutor._start
    async def restartable(driver,page):
        if mode=="offline-detail" and len(page.context.pages)>1:
            driver._process = SimpleNamespace(stdin=SimpleNamespace(close=lambda:None),
                wait=lambda: c11.asyncio.sleep(0),returncode=0)
        else:
            await start(driver,page)
    BrowserUseExecutor._start = restartable

    preview_retry = False
    blank_sent = False
    feed_stale = False

    async def exchange(driver,line):
        nonlocal preview_retry,blank_sent,feed_stale
        request=json.loads(line)
        page=next(p for p in driver.session._context.pages if p.slot==request["target"])
        if mode=="offline-detail" and page.url==URL and request["action"]=="scroll" and not feed_stale:
            feed_stale = True
            raise BrowserUseError("stale_view")
        if mode=="offline-detail" and request["action"]=="inspect" and page.url.endswith(("a02.html","a05.html")):
            attempts[page.url] = attempts.get(page.url,0)+1
            if page.url.endswith("a05.html") or attempts[page.url]==1:
                raise BrowserUseError("driver_command_timeout")
        if mode=="offline-detail" and page.url.endswith("a01.html") and request["action"]=="crop":
            assert request["node"]["name"]=="main preview"
            if not preview_retry:
                preview_retry = True
                raise BrowserUseError("stale_reference")
        def advance(*args,**kw):
            page.k=getattr(page,"k",0)+1
        def read(script):
            assert script==OBSERVE
            view = observe(page)
            if mode=="offline-detail" and (page.url.endswith("a04.html") or
                    page.url.endswith("a03.html") and visits[page.url]==1):
                view["nodes"] = []
                view["snapshot"] = "Blu-Anime Girl" if page.url.endswith("a04.html") else "Delayed Preview"
                view["previewEvidence"] = dict(total=1,unready=1,not_visible=0,limited=0)
                # Keep this mock at the observed bottom with a pending preview.
                view["bottom"] = True
            if mode=="offline-detail" and page.url.endswith("a01.html"):
                thumbnail = dict(type="media",kind="img",name="thumbnail",box=[10,10,32,32])
                view["nodes"] = [thumbnail]
                if not getattr(page,"k",0):
                    view["previewEvidence"] = dict(total=2,unready=1,not_visible=1,
                                                   below_viewport=1,below_area=40000,limited=0)
                    view["bottom"] = False
                else:
                    view["nodes"].append(dict(type="media",kind="img",name="main preview",box=[10,50,200,200]))
            return view
        def screenshot(*args,**kwargs):
            nonlocal blank_sent
            if mode=="offline-detail" and page.url.endswith("a02.html") and not blank_sent:
                import struct
                import zlib
                blank_sent = True
                def chunk(kind,data):
                    return struct.pack(">I",len(data))+kind+data+struct.pack(">I",zlib.crc32(kind+data))
                image = (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",8,8,8,2,0,0,0))
                         +chunk(b"IDAT",zlib.compress((b"\x00"+b"\xff"*24)*8))+chunk(b"IEND",b""))
                return dict(data=base64.b64encode(image).decode())
            return dict(data=png(page))
        harness=SimpleNamespace(switch_tab=lambda *a,**kw:None,current_tab=lambda:dict(targetId=page.slot),
            page_info=lambda:dict(url=page.url),js=read,scroll=advance,click_at_xy=advance,
            cdp=screenshot)
        return dict(data=_command(harness,request))
    BrowserUseExecutor._exchange=exchange


def run(backend,mode):
    root=ROOT/uuid4().hex/backend
    root.mkdir(parents=True)
    app=web.Console(root,["--browser-url",URL,"--dev"],backend=backend)
    app.prefix=(*app.prefix[:-3],str(HERE),"--child",mode,app.prefix[-1])
    print("BATCH",root,flush=True)
    try:
        app.submit(dict(action="start",requirement="找有公开说明的作品",limit=15,browser_url=URL))
        end=time.monotonic()+(600 if mode=="browser" else 160)
        while time.monotonic()<end:
            s=json.loads(app.snapshot())
            if not s["busy"]:
                break
            time.sleep(.1)
        assert s["phase"]=="finished" and s["message"]=="budget", str(s.get("diagnostic",s["message"]))[:1200]
        expected_count = 14 if mode=="offline-detail" else 15
        assert s["used"]==15 and s["reviewed"]==expected_count and s["passed"]==expected_count-2*(mode=="offline-detail")
        folder=root/s["task_id"]
        html=(folder/"final.html").read_text()
        assert html==(folder/"live.html").read_text()
        assert html.count("<article>")==s["passed"]
        assert html.count("data:image/png;base64,")==s["passed"]
        assert all(BASE+f"a/a{i:02}.html" in html for i in range(1,16) if i not in (4,5,6) or mode!="offline-detail")
        ops=json.loads((folder/"operations.json").read_text())
        assert set(ops)=={backend}
        cmds={item["command"] for item in ops[backend]}
        expected={"eval","click","scroll","screenshot"} if backend=="opencli" else {"inspect","click","scroll","crop"}
        assert expected<=cmds
        errors = [r["error"] for r in ops[backend] if r["error"]]
        assert sorted(errors) == sorted(["stale_reference","stale_view"]+["driver_command_timeout"]*3 if mode=="offline-detail" else [])
        if mode=="offline-detail":
            from dev_platformsearcher.result_bundle import export_result
            from zipfile import ZipFile
            # Usage arrives from the real Web worker's mocked model callbacks.
            assert app.state["model_calls"] and all(c["duration_ms"]>=0 for c in app.state["model_calls"])
            usage_rows = [dict(call,prompt="Cookie: fake-cookie-raw",api_key="fake-key-raw")
                          for call in app.state["model_calls"]]
            bundle = export_result(root/"bundles",folder,dict(s,model_calls=usage_rows),backend,0)
            with ZipFile(bundle/"result.zip") as z:
                usage = json.loads(z.read("logs/model_calls.json"))
                assert usage["calls"]==len(usage_rows)==len(usage["records"])
                assert set(usage["by_role"])=={"collector","reviewer","orchestrator"}
                assert any(row["total_tokens"] is not None for row in usage["records"])
                assert not any(b"fake-cookie-raw" in z.read(name) or b"fake-key-raw" in z.read(name)
                               for name in z.namelist())
                events = [json.loads(line) for line in z.read("logs/events.jsonl").splitlines()]
                assert any(e.get("action")=="stale_view_retry" and e.get("diagnostic_codes")==["stale_view"]
                           for e in events)
                assert sum(e["kind"]=="preview_requested" for e in events)==2
                assert [e["outcome"] for e in events if e["kind"]=="preview_backfill"]==["recovered","still_missing"]
                assert "Blu-Anime Girl" not in html
                assert any(e.get("title")=="Blu-Anime Girl" and e.get("decision")=="不通过"
                           for e in events if e["kind"]=="review")
                assert any(e.get("diagnostic_codes")==["blank_preview"] for e in events)
                assert any(r.get("tab")=="detail" and r["command"]=="scroll"
                           for r in ops[backend]), ops[backend][0]
                decisions = [e for e in events if e["kind"]=="preview_decision"]
                assert [e["preview_state"] for e in decisions]==[
                    "first_missing","first_missing","recovered","still_missing"]
                assert all(not e["drift"] for e in decisions)
                assert sum(e["kind"]=="review" for e in events)==expected_count
                diagnostics = json.loads(z.read("logs/diagnostics.json"))
                errors = diagnostics["review_errors"]
                exhausted = [e for e in errors if e["source"].endswith("/a06.html")]
                assert [e["attempt"] for e in exhausted]==[1,2,3]
                assert all(e["error"]=="reviewer.invalid_decision" for e in exhausted)
                assert exhausted[-1]["exhausted"] and exhausted[-1]["title"]
                assert all(e["raw_decision"]=="不确定" and e["raw_decision_type"]=="str" for e in exhausted)
                recovered, = [e for e in errors if e["source"].endswith("/a08.html")]
                assert recovered["error"]=="reviewer.invalid_reason" and recovered["attempt"]==1
                assert b"reviewer.invalid_decision" in z.read("html/final.html")
                final_failure, = [e for e in events if e["kind"]=="review" and e.get("exhausted")]
                assert final_failure["error"]=="reviewer.invalid_decision"

                for action in ("validation_retry","validation_recovery"):
                    assert any(e.get("action")==action and
                               e.get("diagnostic_codes")==["collector.invalid_browser_action"] for e in events)
                assert "collector.invalid_browser_action" in z.read("summary.md").decode()
                skipped, = [e for e in events if e.get("action")=="detail_skipped"]
                assert skipped["diagnostic_codes"]==["driver_command_timeout"]
                assert skipped["source"]==BASE+"a/a05.html"
                assert BASE+"a/a05.html" not in html
        print("PASS",backend,mode,f"15 visits, {s['passed']} delivered",folder,sorted(cmds),"model=0 trace=0",flush=True)
    finally:
        app.close()


if __name__=="__main__":
    if sys.argv[1:2]==["--child"]:
        mode=sys.argv[2]
        assert mode in ("offline","offline-detail","browser") and sys.argv[3]=="--web-worker"
        root=Path(sys.argv[sys.argv.index("--root")+1])
        sys.exit(cli.main(sys.argv[4:],local_worker=partial(cli.run_web_worker,setup=lambda:setup(root,mode))))
    os.environ.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false")
    parser=argparse.ArgumentParser()
    opts=parser.add_mutually_exclusive_group(required=True)
    opts.add_argument("--browser",action="store_true")
    opts.add_argument("--offline",action="store_true")
    opts.add_argument("--offline-detail",action="store_true")
    parser.add_argument("--backend",choices=["opencli","browser-use"])
    args=parser.parse_args()
    if args.offline_detail:
        if args.backend not in (None,"browser-use"):
            parser.error("--offline-detail requires browser-use")
        run("browser-use","offline-detail")
        raise SystemExit(0)
    for backend in ([args.backend] if args.backend else ["browser-use","opencli"]):
        run(backend,"browser" if args.browser else "offline")
