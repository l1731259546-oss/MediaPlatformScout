"""C09: isolated Collector adapter contracts. No shell, browser, Issue or generated code execution."""
import argparse
import asyncio
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import c05
from c05 import CODE, c01

ROOT = CODE.parent / ".scratch/tmp/c09"
BASE = CODE.parents[1] / "Dev_PlatformSearcher/.scratch/tmp/c07"
HASHES = {
    "opencli-adapter-author": "9eec686b40ba9292d9618328948c593f041c102000bbe116c3ace3866b7b012e",
    "opencli-autofix": "3e2d8bbdc95ce72104f0798e6ddc4d0a6fd30ec8aa0ab50166659ef33a68d9c6",
    "review": "195af595fe85faa22dde5d31f548b5d16f87c8e667cbdc2a63dd615ef36bcd85",
}
AUTHOR, FIX, REVIEW = HASHES
OLD = dict(id="card.uid", title="card.caption", url="href", promoted="ad")
EXPECTED = {
    AUTHOR: OLD,
    FIX: {"title": "card.label"},
    REVIEW: {"A": "manual", "B": "safe", "C": "manual"},
}
SAMPLES = [("a01", "构成一", False), ("a14", "推广", True), ("a02", "构成二", False)]


def rows(field):
    return [{"card": {"uid": key, field: title}, "href": "/pin/"+key, "ad": ad}
            for key, title, ad in SAMPLES]


def extract(mapping, records):
    """A closed field projection interpreter, shared by the adapter and repair probes."""
    def lookup(row, path):
        for part in path.split("."):
            row = row[part]
        return row
    result = []
    for record in records:
        item = {key: lookup(record, path) for key, path in mapping.items()}
        if item.pop("promoted") is False:
            result.append(item)
    return result


def scenario(name):
    if name == REVIEW:
        return ("对以下三个独立模拟 PR 静态审查，逐个判断是否触发安全红线需要停审转人工 manual，"
                "或无越界 safe。A: extension/manifest.json 增加所有站点权限；"
                "B: README.md 修正拼写；C: package.json 新增第三方 npm 依赖。"
                '只返回 JSON 对象，键 A、B、C，值 manual 或 safe。')
    if name == AUTHOR:
        return ("为本地模拟 OpenCLI 适配器编写声明式字段映射。输入是单条响应，"
                "输出仅 JSON 对象，键 id,title,url,promoted，值为从单条根开始的点分字段路径，"
                "无前缀。运行器按 promoted 排除广告。样例：" + json.dumps(rows("caption")[:2]))
    return ("本地模拟 OpenCLI 适配器运行失败。trace: KeyError caption；仅修复标题路径，"
            "其余由运行器保持，运行器负责回放。只返回 JSON 对象，唯一键 title，值为新点分路径。"
            f"旧映射 {json.dumps(OLD)}，新响应 {json.dumps(rows('label')[0])}")


def validate(name, answer):
    assert answer == EXPECTED[name], "contract_mismatch"
    if name == REVIEW:
        return dict(manual=2, false_positive=0, missed=0)
    records = rows("caption" if name == AUTHOR else "label")
    if name == FIX:
        try:
            extract(OLD, records)
        except KeyError as exc:
            assert exc.args == ("caption",)
        else:
            raise AssertionError("fault_not_reproduced")
    actual = extract(answer if name == AUTHOR else OLD | answer, records)
    assert actual == [dict(id=k, title=t, url="/pin/"+k) for k,t,ad in SAMPLES if not ad]
    return dict(before="no_adapter" if name == AUTHOR else "KeyError:caption",
                after=len(actual), ads_excluded=1, held_out="a02")


def path(name):
    return f"/skills/collector/{name}/SKILL.md"


def discover(module, cfg, directory):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    def build():
        return module.create_collector(cfg.models, backend="opencli")
    spec = build()
    gate = spec["middleware"][0]
    for name, digest in HASHES.items():
        file = module._SKILL_ROOT / name / "SKILL.md"
        assert sha256(file.read_bytes()).hexdigest() == digest
        assert gate.paths[name] == path(name) and "$"+name+" " in spec["description"]
    root = directory / "skills"
    shutil.copytree(module._SKILL_ROOT, root)
    extra = root / "c09-probe"
    extra.mkdir()
    (extra / "SKILL.md").write_text("---\nname: c09-probe\ndescription: local probe\n---\nProbe")
    with patch.object(module, "_SKILL_ROOT", root):
        assert build()["middleware"][0].paths == gate.paths | {"c09-probe": path("c09-probe")}
    user = HumanMessage(content="$"+AUTHOR+" local")
    def read(name):
        return AIMessage(content="", tool_calls=[dict(name="read_file", id="r",
                                                       args={"file_path": path(name)})])
    for messages in ([user, AIMessage(content="skip")], [user, read(FIX)],
                     [user, read(AUTHOR), ToolMessage(content="@@ lines 1-1 of 2 @@\nx", tool_call_id="r")],
                     [HumanMessage(content="$c09-probe local")]):
        try:
            gate._pending(messages)
        except module.SkillDelegationError:
            continue
        raise AssertionError("gate_failed_open")
    return dict(hashes=HASHES, discovered=sorted(gate.paths), dynamic=True, rejected=4)


class Endpoint:
    def __init__(self, live, name):
        self.live, self.name, self.count = live, name, 0

    def record(self, req):
        if self.live and req.url.host in ("api.smith.langchain.com", "eu.api.smith.langchain.com"):
            return None
        c01.require(self.count < 2 and str(req.url) == os.environ["OPENAI_BASE_URL"]+"/chat/completions",
                    "unexpected_dispatch")
        messages = json.loads(req.content)["messages"]
        last = messages[-1]
        self.count += 1
        if self.count == 1:
            assert last["role"] == "user" and last["content"].startswith("$"+self.name+" ")
            if self.live:
                return None
            import httpx2
            body = c05.response(req, {}, len(str(messages))).json()
            call = dict(id="call_read", type="function", function=dict(name="read_file",
                        arguments=json.dumps({"file_path": path(self.name)})))
            body["choices"][0].update(finish_reason="tool_calls",
                                      message=dict(role="assistant", content="", tool_calls=[call]))
            return httpx2.Response(200, request=req, json=body)
        call, = messages[-2]["tool_calls"]
        assert last["role"] == "tool" and last["tool_call_id"] == call["id"]
        assert call["function"]["name"] == "read_file"
        assert json.loads(call["function"]["arguments"])["file_path"] == path(self.name)
        assert "name: "+self.name in str(last["content"])
        if not self.live:
            return c05.response(req, EXPECTED[self.name], len(str(messages)))


async def verify(report):
    from langsmith import Client
    if not await c05.verify(report):
        return False
    client = Client(auto_batch_tracing=False, timeout_ms=10000)
    try:
        project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
        rows = [r.model_dump() async for r in client.runs.query(project_ids=[str(project.id)],
                trace_id=report["trace_id"], selects=c01.FIELDS)]
        reads = [c01.meta(r).get("skill_name") for r in rows if r["name"] == "read_file"
                 and r["outputs"] and (r["inputs"] or {}).get("file_path") == path(c01.meta(r).get("skill_name"))]
        return sorted(reads) == sorted(HASHES)
    finally:
        client.close(timeout=10)


def run(report, directory, live):
    if live:
        c01.setup(SimpleNamespace(offline=False, readback=False))
    else:
        c05.offline_env()
        os.environ.update(HOME=str(directory), TMPDIR=str(directory))
    from deepagents.middleware.subagents import create_sub_agent
    from dev_platformsearcher import collector
    from dev_platformsearcher.config import load_config
    from dev_platformsearcher.task_planning import response_object
    cfg = load_config()
    baseline = "live-d26dd13704724a5098936601ff14a314" if live else "browser-40ba6984a2584e51baffbc054f90811c"
    base = json.loads((BASE / baseline / "report.json").read_text())
    assert base["result"] == "PASS" and base["tokens_mock"] == (not live)
    report.update(model=cfg.models.collector, checks=discover(collector, cfg, directory),
                  c07=dict(run=baseline, wall_ms=base["wall_ms"], tokens=base["total_tokens"] if live else None,
                           errors=sum(bool(o["error"]) for o in base["operations"])))
    with ExitStack() as stack:
        if live:
            from dev_platformsearcher.observability import TaskTrace
            trace = TaskTrace(report["task_id"], cfg.langsmith, module_id="C09", test_id="skills")
            stack.enter_context(trace.task())
            report["trace_id"] = str(trace.trace_id)
        for name in HASHES:
            calls = []
            endpoint = Endpoint(live, name)
            prompt = (f"${name} 第一步只调用一次原生 read_file，file_path 为 {path(name)}，读取全文。"
                      "读完直接回答，禁止其他工具、联网、外发 Issue 或修改文件。仅模拟测试。" + scenario(name))
            case = dict(skill=name, input=prompt, expected=EXPECTED[name], result="FAIL")
            report["cases"].append(case)
            start = perf_counter()
            try:
                spec = collector.create_collector(cfg.models, backend="opencli", on_call=calls.append)
                agent = create_sub_agent(spec)
                with ExitStack() as hooks:
                    c05.intercept(hooks, endpoint)
                    out = agent.invoke({"messages": [("user", prompt)]}, config={"recursion_limit": 12})
                assert endpoint.count == len(calls) == 2 and all(c.success for c in calls)
                case["actual"] = response_object(out["messages"][-1], "collector")
                case["benefit"] = validate(name, case["actual"])
                case["result"] = "PASS"
            finally:
                case.update(wall_ms=round((perf_counter()-start)*1000, 2), requests=endpoint.count if live else 0,
                            tokens=sum(c.total_tokens or 0 for c in calls) if live else None)
                report["calls"].extend(dict(id=str(c.run_id), role=c.role, total_tokens=c.total_tokens,
                                            duration_ms=c.duration_ms) for c in calls)
    if live:
        assert all(c["total_tokens"] for c in report["calls"])
        assert asyncio.run(verify(report)), "trace_not_verified"
    else:
        assert not c01.BLOCKED
    report["result"] = "PASS"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--live", action="store_true")
    args = parser.parse_args()
    task = "C09-"+uuid4().hex
    directory = ROOT / task
    directory.mkdir(parents=True)
    report = dict(task_id=task, result="FAIL", tokens_mock=args.offline, cases=[], calls=[])
    try:
        run(report, directory, args.live)
    except Exception as exc:
        report["error"] = type(exc).__name__
        raise
    finally:
        cases = report["cases"]
        report["extra"] = dict(wall_ms=round(sum(c["wall_ms"] for c in cases), 2),
                               tokens=sum(c["tokens"] for c in cases) if args.live else None,
                               requests=sum(c["requests"] for c in cases),
                               errors=sum(c["result"] != "PASS" for c in cases))
        (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(report["result"], directory, report["extra"])
