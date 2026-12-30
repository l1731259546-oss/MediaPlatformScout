"""Offline Web browser-mode startup using C11 fixtures. --stall tests real 45/120 s timers."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from dev_platformsearcher import web_frontend as web


def child(mode, argv):
    from dev_platformsearcher import cli
    from functools import partial

    def offline():
        import c11
        root = Path(argv[argv.index("--root")+1])
        c11.setup(root,"offline","A",False)
        if mode == "stall":
            async def stalled_browser(session):
                await asyncio.sleep(300)
            c11.BrowserSession.__aenter__ = stalled_browser

    assert argv[0]=="--web-worker"
    return cli.main(argv[1:],local_worker=partial(cli.run_web_worker, setup=offline))


def test(stall):
    import c11
    root = c11.CODE.parent/".scratch/tmp/web-startup"/uuid4().hex/"opencli"
    root.mkdir(parents=True)
    os.environ.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false")
    app = web.Console(root,["--browser-url",c11.BASE+"page0","--platform","fixture"])
    assert app.startup_timeout==120 and app.prefix[-1]=="--web-worker"
    app.prefix = (*app.prefix[:-3],str(Path(__file__).resolve()),"--child",
                  "stall" if stall else "normal",app.prefix[-1])
    start = time.monotonic()
    try:
        app.submit(dict(action="start", requirement=c11.REQUEST,limit=3))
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
        if stall:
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


if __name__=="__main__":
    if sys.argv[1:2]==["--child"]:
        sys.exit(child(sys.argv[2],sys.argv[3:]))
    test("--stall" in sys.argv)
