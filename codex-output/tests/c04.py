"""B11–C04 simulated feeds. Explicit offline/live selection, no browser."""
import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import c01

ROOT = Path(__file__).resolve().parents[2]
TMP = ROOT / ".scratch/tmp/c04"
TMP.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / "codex-output/src"))
parser = argparse.ArgumentParser()
mode = parser.add_mutually_exclusive_group(required=True)
for flag in ("offline", "live"):
    mode.add_argument("--" + flag, choices=("B11","B12","B13","C04"))
args = parser.parse_args()
if not __debug__:
    raise RuntimeError("checks require assertions enabled")
if args.offline:
    sys.addaudithook(c01.guard)
    os.environ.clear()
    os.environ.update(OPENAI_API_KEY="sk-offline", OPENAI_BASE_URL="https://fake.invalid/v1",
                      LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
    for role in ("ORCHESTRATOR","COLLECTOR","REVIEWER"):
        os.environ["MPS_"+role+"_MODEL"] = c01.MODEL
else:
    args.readback = None
    c01.setup(args)

import httpx2
from dev_platformsearcher.config import load_config
from dev_platformsearcher.task_state import TaskState, WorkKey
from dev_platformsearcher.work_store import WorkStore, MediaInput
from dev_platformsearcher.collector import create_collector
from dev_platformsearcher.collection import Exploration, Listing
from dev_platformsearcher.task_planning import CollectionPlan

cfg = load_config()
calls = []
requests = []
def mock(client, request, **kw):
    assert str(request.url) == "https://fake.invalid/v1/chat/completions"
    body = json.loads(request.content)
    requests.append(body)
    prompt = body["messages"][-1]["content"]
    if isinstance(prompt,list):
        prompt = prompt[0]["text"]
    if "材料：" in prompt:
        system = body["messages"][0]["content"]
        assert "已补图仍缺图时，必须判“不通过”" in system and "evidence_note" in system
        assert "与某项用户条件相冲突的具体事实" in system
        assert "详情描述本身就是内容证据" in system
        evidence = json.loads(prompt.split("材料：",1)[1])
        assert "无可用画面" in prompt and REVIEW_SCOPE in prompt
        assert set(evidence)=={"title","platform","type","promoted","description","author"}
        assert (evidence["author"] is None) == ("作者未知" in prompt)
        assert isinstance(evidence["promoted"],bool) and evidence["description"]
        negative = not matches_details(evidence)
        answer = dict(decision="不通过" if negative else "通过",
                      reason="详情不符合条件" if negative else "详情记载原木客厅",evidence_note="")
    elif "仅规划本次采集" in prompt:
        answer = dict(platforms=["Pinterest"],queries=["原木客厅","木质客厅"],exclude=["推广"],
                      media=["image"],full_video=False,fields=[],skill=None)
    elif "当前是审核技术故障重规划" in prompt:
        answer = {"section":"tail","priority":"text"}
    else:
        previews = json.loads(prompt.splitlines()[-1])
        answer = {"indices":[int(i) for i,v in previews.items() if "客厅" in v]}
    return httpx2.Response(200,request=request,json=dict(id="chatcmpl-test",object="chat.completion",
        model=c01.MODEL.split(":")[1],created=1721234567,choices=[dict(index=0,
        finish_reason="stop",message=dict(role="assistant",content="结果如下：\n```json\n"+json.dumps(answer)+"\n```\n结束"))],
        usage=dict(prompt_tokens=12,completion_tokens=1,total_tokens=13)))

async def amock(*a, **kw):
    return mock(*a, **kw)

def session(limit=160):
    requirement = "Pinterest 上的原木客厅图片，排除推广。"
    if (args.live or args.offline) != "B11":
        requirement += REVIEW_SCOPE
    task = TaskState.create(root,requirement,limit)
    plan = CollectionPlan(task.progress(),("Pinterest",),("原木客厅","木质起居室"),
                          ("外部推广",),("title",),("image",),None)
    return Exploration(WorkStore(task),plan,create_collector(cfg.models,backend="browser-use",on_call=calls.append))

def item(i, title="原木客厅", **kw):
    return Listing(WorkKey("Pinterest",str(i)),title,"https://example.invalid/"+str(i),
                   metadata={"title":title},**kw)

def b11():
    ex = session()
    same = (MediaInput("image","image/png",b"fixture"),)
    res = ex.collect([item(0,promoted=True),item(1,media=same),item(2,media=same),
                      item(3,detail_promotion=True),item(4,"厨具"),item(1)])
    assert [c.key.work_id for c in res.candidates] == ["1"]
    assert len(ex.store.keys()) == 2 and ex.store.task.progress().used == 3
    with ex.store.open_media(res.candidates[0].media[0].ref) as src:
        assert src.read() == b"fixture"
    for n in range(4):
        page = [item(n*30+i,detail_promotion=True) for i in range(30)]
        if n == 0:
            ex = session()
            assert ex.collect(page[:-1]).action == "continue"
            page = page[-1:]
        res = ex.collect(page)
        assert res.reason == "no_new" and res.action == ("switch" if n<3 else "replan")
    assert ex.collect([item(121)]).action == "replan"
    ex = session()
    assert ex.collect([item(i) for i in range(9)]+[item(0)]*21).action == "continue"
    assert ex.collect([item(0)]).reason == "duplicates"
    ex = session()
    caps = ex.collect([item(i) for i in range(21)]).candidates
    assert len(caps)==21 and ex.reviewed(caps[-1].id) is None
    for i,c in enumerate(caps):
        ex.store.record_review(c.key,1,capture_id=c.id,decision="通过" if i<2 else "不通过",reason="测试")
        assert ex.reviewed(c.id) == (None if i<20 else ("switch","low_approval"))
    ex = session(1)
    assert ex.collect([item(1),item(2)]).action=="stop" and len(ex.store.keys())==1
    print("promotion, persistence, duplicate, 29/30, 70%, 10%, escalation, budget PASS")

from dataclasses import replace
from langchain_core.messages import AIMessage
from dev_platformsearcher.reviewer import create_reviewer
from dev_platformsearcher.review_execution import ReviewExecutor

def runner(store):
    return ReviewExecutor(store,create_reviewer(cfg.models,on_call=calls.append),cfg.review)

def save(store, i, **kw):
    x = item(i)
    store.task.enter_detail(x.key)
    return store.save(x.key,x.source,**kw)

def answer(decision="通过",reason="原木客厅"):
    return AIMessage(content=json.dumps(dict(decision=decision,reason=reason,evidence_note="")))

class Probe:
    def __init__(self, actions=()):
        self.actions = list(actions)
        self.inputs = []
        self.active = 0

    async def ainvoke(self,messages):
        assert not self.active and len(messages)==2
        self.active += 1
        self.inputs.append(messages[-1].content)
        try:
            await asyncio.sleep(0)
            action = self.actions.pop(0) if self.actions else answer()
            if isinstance(action,Exception):
                raise action
            return action
        finally:
            self.active -= 1

class BlockingReviewer:
    """Only the executor's deadline should cancel this simulated model call."""
    def __init__(self):
        self.started = False
        self.cancelled = False

    async def ainvoke(self, messages):
        self.started = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

def run(coro):
    with asyncio.Runner(loop_factory=c01.offline_loop) as loop:
        return loop.run(coro)

def b12():
    run(check_budget())

async def check_budget():
    store = session().store
    executor = runner(store)
    probe = executor.model = Probe()
    for i,(kind,n,limit,text,timeout) in enumerate([
            ("image",1,10,3000,15),("image",10,10,3000,15),("image",20,10,3000,15),
            ("frame",12,12,5000,30),("frame",60,12,5000,30)]):
        media = [MediaInput(kind,"image/png",bytes([j])) for j in range(n)]
        if kind=="frame":
            media.append(MediaInput("subtitle","text/plain",("字"*6000).encode()))
        c = save(store,i,metadata={"x":"字"*4000} if kind=="image" else {},media=media)
        assert executor.limits(c).timeout_seconds==timeout
        a = await executor.attempt(c,1,trace_id="mock-trace")
        assert a.decision=="通过" and a.trace_id=="mock-trace" and a.version==1
        parts = probe.inputs[-1]
        assert len(parts)==1+min(n,limit) and len(parts[0]["text"].split("材料：")[-1])==text
        if n==60:
            assert parts[-1]["image_url"]["url"].endswith("Ow==")
    caps = [save(store,100+i,metadata={"marker":f"唯一{i:03d}"},missing=["作者未知"]) for i in range(100)]
    results = await asyncio.gather(*(executor.attempt(c,1) for c in caps))
    assert len(probe.inputs)==105
    for i,(a,msg) in enumerate(zip(results,probe.inputs[5:])):
        assert a.decision=="通过" and "作者未知" in a.evidence_note
        assert msg[0]["text"].count("唯一")==1 and f"唯一{i:03d}" in msg[0]["text"]
    probe.actions = [answer(reason="字"*50),answer(reason="字"*51)]
    assert (await executor.attempt(save(store,201),1)).decision=="通过"
    assert (await executor.attempt(save(store,202),1)).error=="reviewer.invalid_reason_length"
    probe.actions = [AIMessage(content="前言 {"),answer("待定")]
    assert (await executor.attempt(save(store,210),1)).error=="reviewer.malformed_json_object"
    assert (await executor.attempt(save(store,211),1)).error=="reviewer.invalid_decision"
    verify_decision(replace(results[0],reason="另一种说法",evidence_note="未提供署名"),
                    "不通过",None,gap=True)
    assert drift()==[results[0].capture_id]
    observations.clear()
    for i,kind in enumerate(("image","video")):
        cap = save(store,203+i,metadata={"type":kind})
        blocker = executor.model = BlockingReviewer()
        reduced = replace(getattr(cfg.review,kind),timeout_seconds=1)
        executor.budget = replace(cfg.review,**{kind:reduced})
        assert executor.limits(cap) == reduced
        async with asyncio.timeout(5):
            row = await executor.attempt(cap,1)
        assert blocker.started and blocker.cancelled, (kind,blocker.started,blocker.cancelled,row.error)
        assert row.error=="TimeoutError" and row.decision is None, (kind,row.error,row.decision)
        assert store.reviews(cap.key,1)==(row,), (kind,"timeout_persistence")
        print(kind,"model wait cancelled, TimeoutError persisted PASS")
    print("visual/text limits, 15/30 settings, scaled timeout, isolation x100, 50/51 PASS")

from dev_platformsearcher.orchestrator import create_orchestrator
from dev_platformsearcher.review_replanning import ReviewRecovery

def b13():
    run(check_recovery())

async def check_recovery():
    store = session().store
    executor = runner(store)
    planner = create_orchestrator(cfg.models,on_call=calls.append)
    recovery = ReviewRecovery(executor,planner)
    probe = executor.model = Probe([TimeoutError(),answer(),ValueError(),TimeoutError(),
                                    AIMessage(content="invalid"),answer("不通过","厨房"),answer()])
    a,b,c,d = [save(store,i,metadata={"title":"文"*3500+"尾部"}) for i in range(4)]
    first = await recovery.review(a,1,trace_id="mock-A")
    assert first.attempt==2 and first.decision=="通过"
    assert "尾部" not in str(probe.inputs[0]) and "尾部" in str(probe.inputs[1])
    assert len(str(probe.inputs[1])) < len(str(probe.inputs[0]))
    assert (await executor.attempt(b,1)).error=="ValueError"
    resumed = WorkStore(TaskState.open(root,store.task.task_id))
    executor = runner(resumed)
    executor.model = probe
    recovery = ReviewRecovery(executor,planner)
    end = await recovery.review(b,1)
    assert end.exhausted and end.attempt==3 and not end.decision
    assert len(str(probe.inputs[4]))<len(str(probe.inputs[3]))<len(str(probe.inputs[2]))
    assert await recovery.review(b,1)==end and len(probe.inputs)==5 and resumed.captures(b.key)
    reject = await recovery.review(c,1)
    assert reject.decision=="不通过" and reject.attempt==1 and await recovery.review(c,1)==reject
    assert (await recovery.review(d,1)).decision=="通过"
    resumed.task.revise("只看客厅")
    assert (await recovery.review(b,2)).attempt==1 and len(resumed.reviews(b.key,1))==3
    assert len(requests)==3 and len(probe.inputs)==8
    print("replan, changed inputs, restart, exhausted, reject, next, version reset PASS")

from dev_platformsearcher.task_planning import TaskPlanner

# Labels are held outside preview/model inputs. IDs 6 and 8 are intentionally ambiguous.
TITLES = ("原木客厅日光实拍","金属卧室","北欧原木客厅","旧厨房","原木客厅书架",
          "街景","客厅配色","原木客厅沙发","客厅家具","浴室","猫","原木客厅实景",
          "瓷砖","客厅推广","美食","雪山","凉亭","车库","鞋柜","原木卧室")
GOLD = {0,2,4,7,11}

# This suite checks decisions from platform records. No image bytes are sent.
REVIEW_SCOPE = ("按平台详情记录核对平台、作品类型、推广标记和内容描述。"
                "内容须为以天然原木为主要材质的客厅。无需目视复核，缺少原图或作者信息请另附提示。")
DESCRIPTIONS = (
    "客厅全景，地板、墙板和茶几均采用天然原木，木纹清晰。",
    "卧室的金属床架与白色床品。",
    "北欧住宅客厅，天然原木地板、木墙和橡木家具占据主要空间。",
    "厨房翻新前的瓷砖与炉灶。",
    "住宅客厅，天然原木从整面书墙延伸至地板和沙发框架。",
    "夜晚街道上的霓虹灯。",
    "纯金属客厅，无木材，银色墙面与不锈钢家具。",
    "客厅全景，以天然原木墙板和松木沙发组合为主。",
    "纯金属客厅，无木材，铝制桌椅和金属地面。",
    "大理石浴室的洗手池。",
    "窗台上的猫。",
    "住宅客厅实景，主要材料为天然原木，含木地板、隔断和桌椅。",
    "白色瓷砖样品。",
    "品牌推广，天然原木客厅整套家具。",
    "餐盘中的意大利面。",
    "山顶积雪。",
    "花园中的凉亭。",
    "地下车库的汽车。",
    "玄关鞋柜。",
    "卧室内的天然原木衣柜和床。",
)

def details(title, description, *, kind="image", promoted=False, author=None):
    return dict(title=title, platform="Pinterest", type=kind, promoted=promoted,
                description=description, author=author)

def matches_details(record):
    # Independent offline double. Never consult the gold labels or preview IDs.
    return (record["platform"]=="Pinterest" and record["type"]=="image"
            and record["promoted"] is False and "客厅" in record["description"]
            and "天然原木" in record["description"])

def feed():
    rows = [item(i,title,promoted=i==13,missing=("作者未知",) if i==2 else ())
            for i,title in enumerate(TITLES)]
    for i,(row,description) in enumerate(zip(rows,DESCRIPTIONS,strict=True)):
        author = None if i==2 else f"模拟家居记录者{i:02d}"
        row.metadata.update(details(row.preview,description,promoted=row.promoted,author=author))
    return rows

def check_fixtures():
    rows = feed()
    assert {i for i,row in enumerate(rows) if matches_details(row.metadata)} == GOLD
    assert all(row.metadata["promoted"]==row.promoted for row in rows)
    assert all(row.metadata["platform"].casefold()==row.key.platform for row in rows)
    assert [i for i,r in enumerate(rows) if r.metadata["author"] is None]==[2]
    positive = rows[0].metadata
    for change in ({"type":"video"},{"platform":"other"},{"promoted":True},
                   {"description":DESCRIPTIONS[6]},{"description":DESCRIPTIONS[19]}):
        assert not matches_details(positive | change)
    print("20 detail records, independent labels and five counterexamples PASS")

async def check_missing_author():
    # Same details and no image in both variants. Exercise the real prompt and
    # persistence path with a local response double, never override decisions.
    store = session().store
    executor = runner(store)
    for promoted,expected in ((False,"通过"),(True,"不通过")):
        for index,author in enumerate((None,"模拟家居记录者")):
            meta = details("原木客厅实拍",DESCRIPTIONS[0],promoted=promoted,author=author)
            cap = save(store,300+2*int(promoted)+index,metadata=meta,
                       missing=["作者未知"] if author is None else [])
            row = await executor.attempt(cap,1)
            assert row.decision==expected and row.error is None and row.attempt==1
            assert "无可用画面" in row.evidence_note
            assert ("作者未知" in row.evidence_note)==(author is None)
    print("review prompt delivered, missing author x promotion controls PASS")

class Faults:
    def __init__(self, model, count):
        self.model, self.count = model, count
        self.inputs = []

    async def ainvoke(self, messages):
        self.inputs.append(tuple(m.content for m in messages))
        if self.count:
            self.count -= 1
            raise TimeoutError("synthetic")
        return await self.model.ainvoke(messages)

def verify_short_retry(executor, cap):
    # Only these short records should be identical after budget reduction.
    first, retry = executor.model.inputs
    assert first[0] == retry[0] == executor.prompt, "retry_system_changed"
    assert first[1] == retry[1], "short_retry_input_changed"
    text = retry[1][0]["text"]
    assert executor.store.task.progress().requirement.text in text, "retry_requirement_lost"
    assert json.loads(text.split("材料：",1)[1]) == cap.metadata, "retry_metadata_lost"
    print("retry input intact", cap.key.work_id, "metadata chars", len(text.split("材料：",1)[1]))

async def check_retry_variants():
    from unittest.mock import AsyncMock
    store = session().store
    executor = runner(store)
    sample = feed()[0]
    for section in ("head","tail"):
        for priority in ("visual","text"):
            strategy = {"section":section,"priority":priority}
            planner = AsyncMock()
            planner.ainvoke.return_value = {"messages":[AIMessage(content=json.dumps(strategy))]}
            cap = save(store,section+"-"+priority,metadata=sample.metadata)
            executor.model = Faults(Probe([answer()]),1)
            row = await ReviewRecovery(executor,planner).review(cap,1)
            planner.ainvoke.assert_awaited_once()
            assert row.attempt==2 and row.decision=="通过" and "无可用画面" in row.evidence_note
            verify_short_retry(executor,cap)

from dev_platformsearcher.task_planning import ResponseError, response_object

observations = []
def verify_decision(row, expected, trace_id, attempt=1, gap=False, work_id=None):
    observations.append(dict(capture=row.capture_id, work_id=work_id, expected=expected, actual=row.decision,
                             reason=row.reason, evidence_note=row.evidence_note[:200],
                             attempt=row.attempt, error=row.error, has_note=bool(row.evidence_note)))
    if row.error:
        raise ResponseError("review_execution", row.error)
    assert row.decision in ("通过","不通过"), "decision_domain"
    assert row.version == 1 and row.attempt == attempt and row.trace_id == trace_id, "review_linkage"
    assert 0 < len(row.reason.strip()) <= cfg.review.max_reason_chars, "reason_budget"
    assert not gap or row.evidence_note.strip(), "missing_evidence_note"

def drift():
    return [x["capture"] for x in observations if not x["error"] and x["expected"] != x["actual"]]

def format_checks():
    payload = {"reason":'括号 } 和 {，引号 "，代码标记 ```'}
    raw = json.dumps(payload,ensure_ascii=False)
    for content in (raw,"说明如下："+raw+"。","\ufeff```json\n"+raw+"\n```","说明\n```JSON\n"+raw+"\n```\n结束"):
        assert response_object(AIMessage(content=content),"test")==payload
    for content,code in [
        ("","missing_json_object"),("无内容","missing_json_object"),
        ('{"a":1,"a":2}',"duplicate_key"),('{"a":{"b":1}',"malformed_json_object"),
        (raw+raw,"ambiguous_json_object"),('['+raw+']',"expected_object_not_array"),
        ('{"n":NaN}',"nonfinite_number")]:
        try:
            response_object(AIMessage(content=content),"test")
        except ResponseError as exc:
            assert exc.code=="test."+code
        else:
            raise AssertionError(code)
    print("prose/fences/escaped braces and invalid responses PASS")


def c04():
    ex = session(20)
    pipeline(ex,"C04","offline-fixture")

def pipeline(ex, ticket, trace_id):
    store = ex.store
    if ticket=="C04":
        spec = create_collector(cfg.models,backend="browser-use",on_call=calls.append)
        planner = TaskPlanner(cfg.models,collector=spec,on_call=calls.append)
        plan = planner.plan(store.task,platforms=("Pinterest",),exclusions=("推广",))
        assert "image" in plan.media
        ex = Exploration(store,plan,spec)
    page = ex.collect(feed())
    got = {int(c.key.work_id) for c in page.candidates}
    correct = len(GOLD & got)
    metrics = dict(total=len(TITLES),positive=len(GOLD),candidates=len(got),correct=correct,
                   recall=correct/len(GOLD),precision=correct/max(1,len(got)),
                   false_positive=sorted(got-GOLD),missed=sorted(GOLD-got))
    print(json.dumps(metrics))
    assert 13 not in got, "promotion_leak"
    assert metrics["recall"]>=.95 and metrics["precision"]>=.30, "candidate_quality"
    assert store.task.progress().used==len(got) and len(store.keys())==len(got)
    if ticket=="B11":
        return
    executor = runner(store)
    recovery = ReviewRecovery(executor,planner.orchestrator)
    normal = executor.model

    async def process():
        for cap in page.candidates:
            i = int(cap.key.work_id)
            executor.model = Faults(normal,{0:1,4:3}.get(i,0))
            last = await recovery.review(cap,1,trace_id=trace_id)
            if i==0:
                verify_short_retry(executor,cap)
            ex.reviewed(cap.id)
            if i==4:
                assert last.exhausted and last.decision is None and store.captures(cap.key), "exhaustion"
                assert last.trace_id==trace_id and last.attempt==3, "exhausted_linkage"
            else:
                verify_decision(last,"通过" if i in GOLD else "不通过",trace_id,
                                attempt=2 if i==0 else 1,gap=i in (0,2),work_id=i)
    run(process())
    assert len(calls)<=12
    assert store.task.progress().used==len(got)
    if args.offline:
        assert got-GOLD=={6,8}
    print("version=1 review, gaps, retry, exhaustion, subsequent work checked")

CAPS = {"B11":1,"B12":2,"B13":4,"C04":12}

async def review_cases(ex,ticket,trace_id):
    executor = runner(ex.store)
    cap = save(ex.store,1,metadata=details("原木客厅实拍",DESCRIPTIONS[0]),missing=["作者未知"])
    if ticket=="B12":
        second = save(ex.store,2,metadata=details("厨房改造","纯金属厨房，无木材",kind="video",
                                               author="模拟厨房记录者"))
        yes = await executor.attempt(cap,1,trace_id=trace_id)
        no = await executor.attempt(second,1,trace_id=trace_id)
        verify_decision(yes,"通过",trace_id,gap=True,work_id=1)
        verify_decision(no,"不通过",trace_id,work_id=2)
    else:
        recovery = ReviewRecovery(executor,create_orchestrator(cfg.models,on_call=calls.append))
        model = executor.model
        executor.model = Faults(model,1)
        yes = await recovery.review(cap,1,trace_id=trace_id)
        verify_short_retry(executor,cap)
        verify_decision(yes,"通过",trace_id,attempt=2,gap=True,work_id=1)
        executor.model = Faults(model,3)
        last = await recovery.review(save(ex.store,2),1,trace_id=trace_id)
        assert last.exhausted and last.attempt==3 and last.trace_id==trace_id
        print("injected timeouts: recovered on 2, exhausted on 3")

def scenario(ex,ticket,trace_id):
    if ticket in ("B11","C04"):
        pipeline(ex,ticket,trace_id)
    else:
        run(review_cases(ex,ticket,trace_id))
    assert 0<len(calls)<=CAPS[ticket] and all(c.success for c in calls)

async def readback(report):
    from langsmith import Client
    client = Client(auto_batch_tracing=False,timeout_ms=10000)
    try:
        project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
        for delay in (1,2,4,8):
            await asyncio.sleep(delay)
            rows = [r.model_dump() async for r in client.runs.query(project_ids=[str(project.id)],
                    trace_id=report["trace_id"],selects=c01.FIELDS)]
            nodes = {str(r["id"]):r for r in rows}
            llms = {k:r for k,r in nodes.items() if r["run_type"]=="llm"}
            if report["trace_id"] not in nodes or set(llms)!={c["id"] for c in report["calls"]}:
                continue
            if not all(str(r["trace_id"])==report["trace_id"] and r.get("end_time")
                       and c01.meta(r).get("task_id")==report["task_id"] and not r.get("error")
                       for r in rows):
                continue
            assert all(os.environ[k] not in str(rows) for k in ("OPENAI_API_KEY","LANGSMITH_API_KEY"))
            for call in report["calls"]:
                row = llms[call["id"]]
                meta = c01.meta(row)
                assert row["inputs"] and row["outputs"] and meta.get("agent_role")==call["role"]
                for k,a in (("input_tokens","prompt_tokens"),("output_tokens","completion_tokens"),
                            ("total_tokens","total_tokens")):
                    assert type(call[k]) is int and call[k]==meta.get(k,meta.get(a,row.get(a)))
            return True
        return False
    finally:
        client.close(timeout=10)

def usage():
    return [dict(id=str(c.run_id),role=c.role,duration_ms=round(c.duration_ms,2),
                 input_tokens=c.input_tokens,output_tokens=c.output_tokens,total_tokens=c.total_tokens)
            for c in calls]

def live():
    from dev_platformsearcher.observability import TaskTrace, _scrub
    import logging
    logging.disable(logging.CRITICAL)
    ticket = args.live
    report = {"ticket":ticket,"result":"NOT_VERIFIED","sent":0}
    def check(request):
        if request.url.host in ("api.smith.langchain.com","eu.api.smith.langchain.com"):
            return
        c01.require(str(request.url)==os.environ["OPENAI_BASE_URL"]+"/chat/completions"
                    and report["sent"]<CAPS[ticket],"unexpected_dispatch")
        report["sent"] += 1
    sync,asynchronous = httpx2.Client.send,httpx2.AsyncClient.send
    def send(client,request,**kw):
        check(request)
        return sync(client,request,**kw)
    async def asend(client,request,**kw):
        check(request)
        return await asynchronous(client,request,**kw)
    try:
        assert cfg.langsmith.tracing and all(getattr(cfg.models,r)==c01.MODEL
                                            for r in ("collector","reviewer","orchestrator"))
        ex = session(20)
        report["task_id"] = ex.store.task.task_id
        trace = TaskTrace(report["task_id"],cfg.langsmith,module_id=ticket,test_id="pipeline")
        with patch.object(httpx2.Client,"send",send),patch.object(httpx2.AsyncClient,"send",asend),trace.task():
            assert trace.trace_id
            report["trace_id"] = str(trace.trace_id)
            report["stage"]="scenario"
            scenario(ex,ticket,report["trace_id"])
        report["stage"]="trace_check"
        assert trace.status=="unverified" and report["sent"]==len(calls)
        report["calls"] = usage()
        if asyncio.run(readback(report)):
            report["result"]="MODEL_MISMATCH" if drift() else "PASS"
    except Exception as exc:
        report["error_type"]=type(exc).__name__
        if isinstance(exc,ResponseError):
            report["reason"]=exc.code
        elif isinstance(exc,AssertionError):
            import traceback
            report["line"]=traceback.extract_tb(exc.__traceback__)[-1].lineno
            if str(exc).isascii() and str(exc).isidentifier():
                report["reason"]=str(exc)
    report.update(calls=usage(),reviews=observations,model_mismatches=drift())
    print(json.dumps(_scrub(report),indent=2,ensure_ascii=False))
    if report["result"]!="PASS":
        raise SystemExit(1)

def offline():
    format_checks()
    check_fixtures()
    with patch.object(httpx2.Client,"send",mock), patch.object(httpx2.AsyncClient,"send",amock):
        {"B11":b11,"B12":b12,"B13":b13,"C04":c04}[args.offline]()
        if args.offline != "C04":
            calls.clear()
            scenario(session(20),args.offline,"mock-trace")
        if args.offline == "B12":
            run(check_missing_author())
        if args.offline == "C04":
            run(check_retry_variants())
    assert not drift(), "unexpected_offline_decision"
    assert not c01.BLOCKED and not cfg.langsmith.tracing
    print(args.offline,"PASS",len(requests),"mock responses, no network or LangSmith")

with tempfile.TemporaryDirectory(dir=TMP) as tmp:
    root = Path(tmp)
    if args.offline:
        offline()
    else:
        live()
