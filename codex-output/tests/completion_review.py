"""Offline completion decisions, review limits, and hard stops."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage
from dev_platformsearcher.intervention import Intervention
from dev_platformsearcher.quota import exhausted
from dev_platformsearcher.task_state import TaskState, WorkKey
from dev_platformsearcher.work_store import WorkStore


async def scenario(root, stops, decisions, expected, audited, used=6, hard=None):
    task = TaskState.create(root,"测试通用采集",15)
    for number in range(used):
        task.enter_detail(WorkKey("fixture",str(number)))
    invoke = AsyncMock(side_effect=[
        {"messages":[AIMessage(content=json.dumps(order))]} for order in decisions
    ])
    service = Intervention(WorkStore(task),SimpleNamespace(orchestrator=SimpleNamespace(ainvoke=invoke)),
                           None,None)
    service._reviewed = service._passed = used
    orders = []
    reasons = iter(stops)

    async def phase(source):
        service._phase_error = None
        orders.append(service._completion_order)
        service._completion_order = None
        service._activity("orchestrator","draining")
        service._activity("reviewer","stopped")
        service.completion_evidence = dict(bottom=True,busy=False,probe_rounds=2)
        stop = next(reasons)
        if isinstance(stop,Exception):
            service._phase_error = stop
            return "failed"
        return stop

    service._phase = phase
    async def source(direction):
        raise AssertionError("unexpected real source")
    restarts = []
    source.restart = lambda: restarts.append(True)
    source.recover_failure = AsyncMock(return_value=True)
    if hard=="user":
        service._terminated = True
    if hard=="model":
        exhausted.set()
    try:
        outcome = await service.run(source)
    finally:
        exhausted.clear()
    events = service.events.read()
    assert outcome.kind=="finished" and outcome.data["reason"]==expected
    assert events[-1]==outcome and sum(e.kind=="finished" for e in events)==1
    reviews = [i for i,e in enumerate(events) if e.kind=="completion_review"]
    assert [events[i].data["decision"] for i in reviews]==audited
    assert all(any(e.data.get("action")=="draining" for e in events[:i]) for i in reviews)
    assert invoke.await_count==len(decisions)
    assert len(restarts)==audited.count("replan")
    if decisions:
        assert '"used": '+str(used) in invoke.await_args_list[0].args[0]["messages"][0][1]
    return events,orders


async def main(root):
    again = dict(decision="continue",reason="还可观察",instruction="继续滚动",direction="原方向")
    replan = dict(decision="replan",reason="换角度",instruction="观察其他可见分组",direction="其他分组")
    finish = dict(decision="finish",reason="确认耗尽")
    events,orders = await scenario(root,["source_exhausted"]*3,[again,replan,finish],
                                   "source_exhausted",["continue","replan","finish"])
    assert orders==[None,again,replan]
    events,_ = await scenario(root,["source_exhausted"]*4,[again]*3,
                              "source_exhausted",["continue"]*3+["finish"])
    assert events[-2].data["reason"]=="review_round_limit"
    await scenario(root,["budget"],[],"budget",[],used=15)
    await scenario(root,["access_restricted"],[],"access_restricted",[])
    await scenario(root,["source_exhausted"],[],"terminated",[],hard="user")
    await scenario(root,["source_exhausted"],[],"model_limit",[],hard="model")
    await scenario(root,["navigation_blocked"],[{"decision":"other"}],"navigation_blocked",["finish"])
    from dev_platformsearcher.browser_use_executor import BrowserUseError
    events, orders = await scenario(root,[BrowserUseError("driver_command_timeout"),"source_exhausted"],
                                   [finish,finish],"source_exhausted",["continue","finish"])
    assert orders[1]["decision"]=="continue"
    assert any(e.data.get("reason")=="recoverable_failure_continue" for e in events)
    print("PASS completion review after drain, continue/replan, three-round bound, hard stops")


if __name__=="__main__":
    scratch = Path(__file__).resolve().parents[2]/".scratch"/"tmp"
    scratch.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=scratch) as temp:
        asyncio.run(main(Path(temp)))
