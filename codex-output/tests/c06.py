"""End-to-end CLI control through stdin, actual spawned worker and HTML."""
import argparse
import asyncio
from contextlib import ExitStack
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import c05
from c05 import c01

TMP = c05.TMP.parent/"c06"
V1 = "在 Pinterest 找标题含蓝色茶杯的图片，按标题判断，不需要目视复核。"
V2 = "在 Pinterest 找标题含红色茶杯的图片，按标题判断，不需要目视复核。附评论 comments，缺少评论时仅提示。"
PATCHES = ExitStack()


class Endpoint:
    def __init__(self,live,cap):
        self.live,self.cap,self.sent = live,cap,0

    def record(self,req):
        if self.live and req.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
            return None
        c01.require(self.sent<self.cap and str(req.url)==os.environ["OPENAI_BASE_URL"]+"/chat/completions",
                    "unexpected_dispatch")
        self.sent += 1
        part = json.loads(req.content)["messages"][-1]["content"]
        text = part if isinstance(part,str) else part[0]["text"]
        assert (V1 in text)!=(V2 in text)
        red = V2 in text
        if "材料：" in text:
            title = json.loads(text.split("材料：",1)[1])["title"]
            assert not red or "未取得 comments" in text
            data = dict(decision="通过" if ("红色" in title)==red else "不通过",
                        reason="根据标题："+title,evidence_note="")
        elif "仅规划本次采集" in text:
            data = dict(platforms=["Pinterest"],queries=["红色茶杯" if red else "蓝色茶杯"],
                        exclude=[],fields=["comments"] if red else [],media=["image"],full_video=False,skill=None)
        else:
            previews = json.loads(text.splitlines()[-1])
            data = dict(indices=list(map(int,previews)))
        if not self.live:
            return c05.response(req,data,len(text))


def setup(live,cap):
    if not live:
        c05.offline_env()
    c05.intercept(PATCHES,Endpoint(live,cap))


def child():
    from dev_platformsearcher.cli import main
    live,cap = bool(int(sys.argv[2])),int(sys.argv[3])
    return main(sys.argv[4:],worker_setup=partial(setup,live,cap))


def scenario(root,live,basic,stop=False):
    started = time.monotonic()
    def item(n,color):
        return dict(id=n,title=color+"茶杯",source=f"https://example.invalid/{n}",
                    platform="Pinterest",type="image",promoted=False)
    blue,red = item(1,"蓝色"),item(2,"红色")
    feed = root/"feed.json"
    pages = [[blue],{"wait":"人工验证"},[blue,red]]
    feed.write_text(json.dumps(pages,ensure_ascii=False))
    cap = 3 if basic or stop else 7
    args = [sys.executable,"-B",str(Path(__file__).resolve()),"--child",str(int(live)),str(cap),
            V1,"--limit","2","--feed",str(feed),"--root",str(root),"--json","--dev"]
    commands,events,replies = [],[],{}
    waiting,reviewed = set(),set()
    rows = []
    report = {}
    with subprocess.Popen(args,text=True,encoding="utf-8",stdin=subprocess.PIPE,stdout=subprocess.PIPE) as proc:
        def send(line):
            commands.append((time.time_ns(),line.partition(" ")[0]))
            print(line,file=proc.stdin,flush=True)
        try:
            for line in proc.stdout:
                row = json.loads(line)
                kind = row["kind"]
                data = row.get("data",{})
                if "sequence" in row:
                    events.append(row)
                if kind=="started":
                    directory = Path(data["directory"])
                    report.update(task_id=row["task_id"],trace_id=data.get("trace_id"))
                elif kind=="accepted":
                    replies[row["command"]] = [row["display_ns"]]
                elif kind=="reply":
                    replies[row["command"]].extend([row["received_ns"],row["display_ns"]])
                    if "used" in data:
                        assert data["used"]==1 and data["saved"]==1
                    if data.get("kind")=="budget_changed":
                        assert data["data"]["remaining"]==(2 if row["command"]==2 else 1)
                    if "path" in data:
                        stage = Path(data["path"]).read_text()
                        assert "蓝色茶杯" not in stage and "refresh" not in stage
                        send("resume")
                elif kind=="activity" and data["action"]=="WAITING_FOR_USER":
                    waiting.add(data["version"])
                elif kind=="review":
                    rows.append(row)
                    reviewed.add(data["version"])
                elif kind=="usage":
                    report["calls"]=row["calls"]
                elif kind in ("invalid","error"):
                    raise AssertionError(row)
                if not commands and 1 in waiting and 1 in reviewed:
                    send("status")
                    if basic or stop:
                        send("stop")
                    else:
                        send("budget +1")
                        send("budget 2")
                        send("revise "+json.dumps(dict(requirement=V2,history=[["Pinterest","1"]],
                                                       fields=["comments"]),ensure_ascii=False))
                if len(commands)==4 and 2 in waiting and 2 in reviewed:
                    send("export")
            report["cli_exit_code"] = proc.wait(timeout=10)
            assert report["cli_exit_code"]==0
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
    assert len(report["calls"])==cap and len(commands)==len(replies)
    roles = {e["data"]["role"] for e in events if e["kind"]=="activity"}
    assert roles=={"orchestrator","collector","reviewer"}
    assert bool(report["trace_id"]) == live
    report.update(roles=sorted(roles), events=len(events), live=live,
                  process_wall_ms=round((time.monotonic()-started)*1000,2))
    assert [e["sequence"] for e in events]==list(range(1,len(events)+1))
    report["peak_refresh_ms"]=max(r["refresh_ms"] for r in events)
    report["refresh_by_event"]=[(r["sequence"],r["kind"],r["refresh_ms"]) for r in events]
    assert not any(r["late"] for r in events),report["refresh_by_event"]
    delays = []
    for i,(start,name) in enumerate(commands,1):
        echo,received,reply = replies[i]
        delays.append(dict(name=name,echo_ms=(echo-start)/1e6,processing_ms=(received-start)/1e6,
                           reply_ms=(reply-start)/1e6))
        assert start<=echo<=received<=reply and reply-start<=3_000_000_000,delays
    report["commands"]=delays
    final = (directory/"final.html").read_text()
    assert final==(directory/"live.html").read_text()
    assert events[-1]["kind"]=="finished"
    end = events[-1]
    report.update(end_reason=end["data"]["reason"],used=end["data"]["used"],
                  saved=end["saved"],reviewed=end["data"]["reviewed"],
                  passed=end["data"]["passed"],html_matches=True,
                  reviews=[dict(version=r["data"]["review_version"],capture=r["data"]["capture_id"],
                                decision=r["data"]["decision"],
                                missing_comments="comments" in r["data"]["evidence_note"]) for r in rows])
    if basic or stop:
        assert events[-1]["data"]["reason"]=="terminated" and events[-1]["data"]["used"]==1
        assert "蓝色茶杯" in final
    else:
        change, = [e for e in events if e["kind"]=="requirement_changed"]
        assert change["data"]["remaining"]==1 and change["data"]["used"]==1
        assert [(r["data"]["review_version"],r["data"]["decision"]) for r in rows]==[
            (1,"通过"),(2,"不通过"),(2,"通过")]
        assert rows[0]["data"]["capture_id"]==rows[1]["data"]["capture_id"]
        assert "comments" in rows[1]["data"]["evidence_note"]
        assert events[-1]["data"]["used"]==2 and events[-1]["saved"]==2
        assert "蓝色茶杯" not in final and "红色茶杯" in final and "comments" in final
        origin = commands[3][0]
        assert [c[1] for c in commands]==["status","budget","budget","revise","export","resume"]
        assert change["data"]["request"]==next(e["sequence"] for e in events if e["kind"]=="change_requested")
        report.update(remaining_at_change=change["data"]["remaining"],stage_excludes_old=True,
                      effective_ms=(change["time_ns"]-origin)/1e6,
                      first_new_result_ms=(rows[1]["display_ns"]-origin)/1e6,
                      first_new_capture_ms=(rows[2]["display_ns"]-origin)/1e6)
        assert 0<=report["effective_ms"]<=report["first_new_result_ms"]<=report["first_new_capture_ms"]
    return report


def main():
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline",action="store_true")
    mode.add_argument("--live",action="store_true")
    mode.add_argument("--readback",type=Path)
    parser.add_argument("--basic",action="store_true",help="B16 only")
    args=parser.parse_args()
    if not __debug__:
        raise RuntimeError("assertions required")
    TMP.mkdir(exist_ok=True,parents=True)
    if args.offline:
        c05.offline_env()
    else:
        c01.setup(args)
    if args.readback:
        path=args.readback.resolve()
        assert path.parent==TMP and path.match("live-*.json")
        report=json.loads(path.read_text())
    else:
        with tempfile.TemporaryDirectory(dir=TMP) as temp:
            report=scenario(Path(temp),args.live,args.basic)
            if args.offline and not args.basic:
                report["stop_case"]=scenario(Path(temp),False,False,True)
    report["result"]="NOT_VERIFIED"
    dest=TMP/(("offline-" if args.offline else "live-")+report["task_id"]+".json")
    dest.write_text(json.dumps(report))
    if args.offline:
        assert not c01.BLOCKED and not report["trace_id"]
        report["result"]="PASS"
    elif asyncio.run(c05.verify(report)):
        report["result"]="PASS"
    dest.write_text(json.dumps(report,indent=2))
    print(json.dumps({k:v for k,v in report.items() if k!="calls"}))
    return 0 if report["result"]=="PASS" else 1

if __name__=="__main__":
    sys.exit(child() if sys.argv[1:2]==["--child"] else main())
