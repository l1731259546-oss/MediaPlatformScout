"""C03 persistence integration. Only --live and --readback contact LangSmith."""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from uuid import UUID

HERE = Path(__file__).resolve()
TEMP = HERE.parents[2] / ".scratch" / "tmp" / "c03"
sys.path[:0] = [str(HERE.parent), str(HERE.parents[1] / "src")]
import c01
from c01 import require
from dev_platformsearcher.deduplication import deduplicate
from dev_platformsearcher.task_state import BudgetExhausted, TaskState, WorkKey
from dev_platformsearcher.work_store import MediaInput, WorkStore

A, B, C, D, E, F = (WorkKey("Pinterest", i) for i in "ABCDEF")
FILES = {A: (1, 2), C: (2, 1), D: (1, 3), E: (4, 5), F: (6, 7)}


def save(store, key, numbers):
    # Synthetic binary fixtures exercise complete and partial album matches.
    return store.save(key, "https://example.invalid/" + key.work_id,
                      metadata={"title": key.work_id},
                      media=[MediaInput("image", "image/png", bytes([n]) * 512) for n in numbers])


def groups(store, version_id):
    result = deduplicate(store, version=version_id)
    return {
        "groups": [[m.key.work_id for m in g.members] for g in result.groups],
        "hints": [[h.left.work_id, h.right.work_id, h.reason] for h in result.hints],
        "sources": [s for g in result.groups for m in g.members for s in m.sources],
    }


def write(root, primary, secondary, trace_id):
    task = TaskState.open(root, primary)
    other = TaskState.open(root, secondary)
    store, isolated = WorkStore(task), WorkStore(other)
    require(task.progress().used == 0, "initial")
    counts = [task.enter_detail(k).used for k in (A, B, A, C)]
    require(counts == [1, 2, 2, 3], "unique_visits")
    # B was identified as a promotion after entry. Never refund that visit.
    for k in (D, E, F):
        task.enter_detail(k)
    for i in range(74):
        task.enter_detail(WorkKey("Pinterest", f"skip-{i}"))
    caps = {k: save(store, k, numbers) for k, numbers in FILES.items()}
    store.save(A, "https://example.invalid/alias")
    require(task.progress().used == 80 and not store.captures(B), "promotion")
    other.enter_detail(A)
    second_a = save(isolated, A, (8, 9))
    isolated.record_review(A, 1, capture_id=second_a.id, decision="不通过", reason="另一任务")

    def record(k, v, **fields):
        return store.record_review(k, v, capture_id=caps[k].id, trace_id=trace_id, **fields)

    record(A, 1, decision="不通过", reason="缺蓝色")
    record(C, 1, decision="通过", reason="蓝色")
    remaining = [task.progress().remaining, task.revise("只要茶具").remaining,
                 task.change_budget(delta=50).remaining]
    require(remaining == [20, 20, 70], "budget_inheritance")
    record(A, 2, error="timeout")
    record(A, 2, decision="通过", reason="是茶具", evidence_note="评论缺失")
    for k in (C, D):
        record(k, 2, decision="通过", reason="是茶具")
    record(E, 2, decision="不通过", reason="不是茶具")
    for _ in range(3):
        record(F, 2, error="unavailable")
    return {"counts": counts, "remaining": remaining, "v2": groups(store, 2),
            "refs": [c.media[0].ref for c in caps.values()]}


def reopen(root, primary, secondary, trace_id):
    task, other = (TaskState.open(root, uid) for uid in (primary, secondary))
    store, isolated = WorkStore(task), WorkStore(other)
    state = task.progress()
    require((state.limit, state.used, state.remaining) == (150, 80, 70), "restart_budget")
    require([r.text for r in task.requirements()] == ["蓝色茶具", "只要茶具"], "history")
    require([r.text for r in other.requirements()] == ["另一需求"] and
            other.progress().remaining == 0 and other.visited() == (A,), "separate_task")
    require(len(task.visited()) == len(set(task.visited())) == 80 and B in task.visited(),
            "unique_after_restart")
    require(task.enter_detail(A) == state and task.enter_detail(C) == state, "revisit")
    try:
        other.enter_detail(C)
    except BudgetExhausted:
        pass
    else:
        raise AssertionError("secondary_cap")

    require(store.keys() == tuple(FILES) and isolated.keys() == (A,), "work_isolation")
    require(isolated.reviews(A)[0].reason == "另一任务" and not isolated.reviews(A, 2),
            "review_isolation")
    require(not deduplicate(isolated, version=1).groups, "no_rejected_delivery")
    refs = []
    for k, numbers in FILES.items():
        capture = store.captures(k)[0]
        refs.append(capture.media[0].ref)
        for m, n in zip(capture.media, numbers, strict=True):
            require(not Path(m.ref).is_absolute(), "relative_media")
            with store.open_media(m.ref) as stream:
                require(stream.read() == bytes([n]) * 512, "original_bytes")
    for target, ref in ((isolated, refs[0]), (store, isolated.captures(A)[0].media[0].ref)):
        try:
            target.open_media(ref)
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("cross_task_media")

    history = store.reviews(A)
    require([(r.version, r.attempt, r.decision, r.error) for r in history] ==
            [(1, 1, "不通过", None), (2, 1, None, "timeout"), (2, 2, "通过", None)], "attempts")
    require(history[0].reason == "缺蓝色" and history[-1].evidence_note == "评论缺失"
            and all(r.trace_id == trace_id and r.capture_id == store.captures(A)[0].id
                    for r in history), "review_links")
    rejected, failures = store.reviews(E, 2), store.reviews(F, 2)
    require(len(rejected) == 1 and rejected[0].decision == "不通过", "rejected")
    require(len(failures) == 3 and failures[-1].exhausted and
            all(r.error == "unavailable" and r.decision is None for r in failures), "exhausted")
    require(groups(store, 1)["groups"] == [["C"]], "old_version")
    current = groups(store, 2)
    require(current["groups"] == [["A", "C"], ["D"]], "delivery")
    require(len(current["hints"]) == 1 and current["hints"][0][:2] == ["A", "D"]
            and current["hints"][0][2], "partial_album_hint")
    require(current["sources"] == ["https://example.invalid/" + i for i in ("A", "alias", "C", "D")],
            "provenance")
    require(task.progress() == state and len(store.keys()) == 5, "no_refund_or_delete")
    return {"refs": refs, "v2": current}


def child(mode, root, ids, trace_id):
    # Never pass credentials to persistence processes. No shared Python state.
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HERE), mode, str(root), *ids, trace_id],
        env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    if proc.returncode:
        print(proc.stderr, file=sys.stderr)
        raise AssertionError(mode)
    return json.loads(proc.stdout)


def integrate(report):
    from dev_platformsearcher.observability import TaskTrace
    with tempfile.TemporaryDirectory(dir=TEMP) as folder:
        root = Path(folder) / "initial"
        moved = Path(folder) / "relocated"
        ids = [TaskState.create(root, "蓝色茶具", 100).task_id,
               TaskState.create(root, "另一需求", 1).task_id]
        require(ids[0] != ids[1], "different_tasks")
        report.update(task_id=ids[0], events={})
        trace = TaskTrace(ids[0], module_id="C03", test_id="persistence")
        with trace.task():
            require(trace.trace_id, "missing_trace")
            report["trace_id"] = str(trace.trace_id)
            with trace.event("C03.write") as event:
                report["events"]["C03.write"] = str(event)
                saved = child("--write", root, ids, report["trace_id"])
            with trace.event("C03.reopen") as event:
                report["events"]["C03.reopen"] = str(event)
                root.rename(moved)
                restored = child("--reopen", moved, ids, report["trace_id"])
            with trace.event("C03.compare") as event:
                report["events"]["C03.compare"] = str(event)
                require(saved["refs"] == restored["refs"], "stable_refs")
                require(saved["v2"] == restored["v2"], "reconstructed_delivery")
                report.update(counts=saved["counts"], remaining=saved["remaining"],
                              delivery=restored["v2"]["groups"], hints=restored["v2"]["hints"],
                              persistence_verified=True)
        require(trace.status == "unverified", "trace_delivery")


def verify(rows, report):
    nodes = {str(r["id"]): r for r in rows}
    root = report["trace_id"]
    return (len(nodes) == len(rows) == 4 and root in nodes
            and nodes[root]["name"] == "MediaPlatformScout.task"
            and all(str(r["trace_id"]) == root and not r.get("error") and r.get("end_time")
                    and c01.meta(r).get("task_id") == report["task_id"]
                    and not r.get("attachments") and os.environ["LANGSMITH_API_KEY"] not in str(r)
                    for r in rows)
            and all(uid in nodes and nodes[uid]["name"] == name
                    and list(map(str, nodes[uid].get("parent_run_ids") or [])) == [root]
                    for name, uid in report["events"].items()))


async def readback(report):
    from langsmith import Client
    client = Client(auto_batch_tracing=False, timeout_ms=10000)
    try:
        project = client.read_project(project_name=os.environ["LANGSMITH_PROJECT"])
        for delay in (1, 2, 4, 8):
            await asyncio.sleep(delay)
            rows = [r.model_dump() async for r in client.runs.query(
                project_ids=[str(project.id)], trace_id=report["trace_id"], selects=c01.FIELDS)]
            if verify(rows, report):
                return True
        return False
    finally:
        client.close(timeout=10)


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--offline", action="store_true")
    modes.add_argument("--live", action="store_true")
    modes.add_argument("--readback", type=Path)
    args = parser.parse_args()
    TEMP.mkdir(parents=True, exist_ok=True)
    c01.setup(argparse.Namespace(offline=args.offline, readback=not args.offline))
    if args.live:
        os.environ["LANGSMITH_TRACING"] = "true"
    start = perf_counter()
    report = dict(ticket="C03", offline=args.offline, langsmith=version("langsmith"), model_calls=0)
    passed = False
    try:
        if args.readback:
            path = args.readback.resolve()
            require(path.parent == TEMP and path.match("live-*.json"), "invalid_report")
            report = json.loads(path.read_text(encoding="utf-8"))
            require(report["ticket"] == "C03" and not report["offline"]
                    and report["persistence_verified"], "incomplete_report")
            UUID(report["trace_id"])
        elif args.offline:
            with ExitStack() as stack:
                mocks = c01.simulate(stack)
                integrate(report)
                nodes = {}
                for mock in mocks:
                    for call in mock.call_args_list:
                        row = call.args[1]
                        nodes.setdefault(str(row["id"]), {}).update(row)
                for row in nodes.values():
                    parent = row.get("parent_run_id")
                    row["parent_run_ids"] = [str(parent)] if parent else []
                passed = verify(list(nodes.values()), report) and not c01.BLOCKED
                require(not verify(list(nodes.values())[1:], report), "missing_run_accepted")
        else:
            integrate(report)
        if not args.offline:
            passed = asyncio.run(readback(report))
    except Exception as exc:
        if args.offline:
            raise
        report["error_type"] = type(exc).__name__
    report.update(result="PASS" if passed else "NOT_VERIFIED",
                  trace_verified=passed, duration_ms=round((perf_counter()-start)*1000, 2))
    if not args.readback:
        filename = "offline.json" if args.offline else "live-" + report.get("task_id", "failed") + ".json"
        report["report_file"] = filename
        (TEMP/filename).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    if len(sys.argv) == 6 and sys.argv[1] in ("--write", "--reopen"):
        sys.addaudithook(c01.guard)
        root = Path(sys.argv[2]).resolve()
        require(root.parent.parent == TEMP, "unexpected_test_root")
        fn = write if sys.argv[1] == "--write" else reopen
        result = fn(root, *sys.argv[3:])
        require(not c01.BLOCKED, "blocked_operation")
        print(json.dumps(result))
    else:
        sys.exit(main())
