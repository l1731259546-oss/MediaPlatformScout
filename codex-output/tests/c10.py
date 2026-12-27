"""C10. Same A06 replay for two controls and both handoffs. No model mode."""
import argparse
import asyncio
import csv
import json
import os
import re
import sys
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import c07
from c07 import BASE, CODE, SITE, BrowserSession, OpenCLIExecutor, TaskState, WorkStore, WorkKey, MediaInput
from dev_platformsearcher.browser_session import Access, AccessRestricted
from dev_platformsearcher.browser_use_executor import BrowserUseExecutor
from dev_platformsearcher.config import BrowserConfig
from dev_platformsearcher.hybrid_executor import HybridExecutor, HandoffError

OPEN, USE = "opencli", "browser-use"
FEED = BASE+"a/index.html"
ROOT = CODE.parent/".scratch/tmp/c10"


class Page:
    url = "about:blank"

    def is_closed(self):
        return False

    @staticmethod
    async def new_cdp_session(page):
        async def send(command):
            return {"targetInfo": {"targetId": page.slot}}
        return SimpleNamespace(send=send, detach=lambda: asyncio.sleep(0))


class Replay:
    state = Access.READY
    cdp_endpoint = "http://127.0.0.1:1234"
    identity = "simulated"
    restricted = False

    def __init__(self, config):
        self.config = config
        self._context = SimpleNamespace(pages=[], new_cdp_session=Page.new_cdp_session)
        self._pages = self.pages = {}
        self.media = {}
        self.page("feed")

    def page(self, tab):
        if tab not in self.pages:
            p = Page()
            p.context, p.slot = self._context, tab
            self._context.pages.append(p)
            self.pages[tab] = p
        return self.pages[tab]

    def _check(self, platform):
        if self.restricted:
            raise AccessRestricted("fixture")

    async def perform(self, platform, tab, operation):
        self._check(platform)
        return await operation(self.page(tab))

    async def navigate(self, platform, tab, url):
        self._check(platform)
        self.page(tab).url = url
        return 200


class ReplayUse(BrowserUseExecutor):
    async def _start(self, page):
        assert page.url.startswith(BASE), "bootstrap_on_blank"
        assert page.context.pages == [page] and not self._process
        self._process = True

    async def __aexit__(self, *exc):
        self._process = None
        await super().__aexit__(*exc)

    async def _exchange(self, line):
        req = json.loads(line)
        p = self.session.pages[req["target"]]
        assert p.url == req["expected"]
        if req["action"] == "open":
            p.url = req["url"]
            return {"data": p.url}
        file = SITE/p.url.removeprefix(BASE)
        if file.stem in c07.SAMPLE:
            self.session.media[file.stem] = file.with_suffix(".png").read_bytes()
        return {"data": dict(url=p.url, snapshot=re.sub("<[^>]*>", " ", file.read_text()))}


@asynccontextmanager
async def browser(config, real):
    if not real:
        session = Replay(config)
        yield session, session.media
        return
    async with BrowserSession(config, extension_dir=CODE/"tools/opencli-extension", expose_cdp=True) as session:
        ctx = session._context
        media = {}
        async def route(r):
            req = r.request
            if req.service_worker and req.method == "GET" and req.url == "http://127.0.0.1:19825/ping":
                return await r.continue_()
            name = req.url.removeprefix(BASE).split("#")[0]
            if not req.url.startswith(BASE) or not re.fullmatch(r"(?:a/)?index\.html|a/a(?:01|02|14)\.(?:png|html)", name):
                return await r.abort()
            if name.endswith(".png"):
                media[Path(name).stem] = (SITE/name).read_bytes()
            return await r.fulfill(path=SITE/name)
        await ctx.route("**/*", route)
        if not ctx.service_workers:
            await ctx.wait_for_event("serviceworker", timeout=12000)
        await ctx.add_cookies([dict(name="c10", value=uuid4().hex, url=BASE)])
        yield session, media


async def login(session):
    if isinstance(session, Replay):
        return session.identity
    return next((c["value"] for c in await session._context.cookies(BASE) if c["name"] == "c10"), None)


def drivers(session, store, real):
    options = dict(platform="fixture", landing=BASE+"index.html")
    first = OpenCLIExecutor if real else c07.ReplayExecutor
    second = BrowserUseExecutor if real else ReplayUse
    return (first(session, store, executable=CODE/"tools/node_modules/.bin/opencli", **options),
            second(session, store, **options))


async def expect_blocked(action):
    try:
        await action
    except (HandoffError, AccessRestricted):
        return
    raise AssertionError("expected_block")


async def arm(root, real, source, target, row):
    task = TaskState.create(root, "A06 左侧黄色单图，排除推广", 2)
    store = WorkStore(task)
    config = BrowserConfig(task.directory/"browser", 2)
    start = monotonic()
    async with browser(config, real) as (session, media):
        first, second = drivers(session, store, real)
        manager = (HybridExecutor(first, second, initial=source, login_probe=login) if target
                   else second if source == USE else nullcontext(first))
        identity = await login(session)
        assert identity
        try:
            async with manager as executor:
                view = await executor.feed(FEED)
                if target:
                    assert second._process and len(session._context.pages) == 1
                assert all(k in view["snapshot"] for k in c07.SAMPLE) and task.progress().used == 0
                def count():
                    return len(first.operations)+len(second.operations)
                for i, work in enumerate(("a01", "a02"), 1):
                    key = WorkKey("fixture", work)
                    url = BASE+"a/"+work+".html"
                    def package(view):
                        body = view["snapshot"]
                        assert work in body and "Studio" in body
                        return dict(metadata=dict(work_id=work, description=body),
                                    media=[MediaInput("image", "image/png", media[work])])
                    cap = await executor.detail(key, url, package)
                    assert cap.source == url and task.progress().used == i
                    assert WorkStore(task).captures(key) == (cap,)
                    with store.open_media(cap.media[0].ref) as f:
                        assert f.read() == (SITE/"a"/(work+".png")).read_bytes()
                    if i == 1 and target:
                        before = await executor._state()
                        await executor.handoff(target)
                        assert executor.owner == target and before == await executor._state()
                        n = count()
                        assert await executor.detail(key, url, package) == cap
                        assert count() == n and task.progress().used == 1
                        await expect_blocked(executor.handoff(source))
                        assert executor.owner == target and count() == n
                    assert await login(session) == identity and len(session._context.pages) == 2
                assert task.progress().remaining == 0
                assert all(o.external_model_cost == "not_applicable" for o in second.operations)
                assert not any(o.error for o in first.operations+second.operations)
        finally:
            events = manager.transfers if target else []
            success = sum(e.outcome == "success" for e in events)
            row.update(transfers=[asdict(e) for e in events], operations=len(first.operations)+len(second.operations),
                       failures=sum(e.outcome == "failed" for e in events), cycles=max(0, success-1),
                       blocked=sum(e.outcome == "blocked" for e in events))
        assert success == int(bool(target)) and row["blocked"] == int(bool(target))
    wall = round((monotonic()-start)*1000, 2)
    with (SITE.parent/"evaluator/labels.csv").open() as f:
        valid = {r["id"] for r in csv.DictReader(f) if r["set"] == "a" and r["eligible"] == "1"}
    hits = sorted(k.work_id for k in task.visited() if k.work_id in valid and store.captures(k))
    row.update(valid=hits, used=task.progress().used, wall_ms=wall,
               ms_per_valid=wall/len(hits) if hits else None,
               ops_per_valid=row["operations"]/len(hits) if hits else None)
    assert hits == ["a01"]


async def negatives(root):
    session = Replay(BrowserConfig(root/"serial", 2))
    store = WorkStore(TaskState.create(root, "串行交接", 2))
    first, second = drivers(session, store, False)
    entered, release = asyncio.Event(), asyncio.Event()
    feed = first.feed
    async def delayed(url):
        entered.set()
        await release.wait()
        return await feed(url)
    first.feed = delayed
    async with HybridExecutor(first, second, initial=OPEN, login_probe=login) as x:
        assert not second._process
        request = asyncio.create_task(x.feed(FEED))
        await asyncio.wait_for(entered.wait(), 2)
        transfer = asyncio.create_task(x.handoff(USE))
        await asyncio.sleep(0)
        assert not transfer.done() and not second.operations
        release.set()
        await asyncio.wait_for(asyncio.gather(request, transfer), 5)
        assert x.owner == USE and len(second.operations) == 1
    for fault in ("identity", "restriction", "waiting"):
        session = Replay(BrowserConfig(root/"mock", 2))
        store = WorkStore(TaskState.create(root, "故障注入", 2))
        first, second = drivers(session, store, False)
        async def probe(s):
            value = s.identity
            s.identity = "changed"
            return value
        async with HybridExecutor(first, second, initial=OPEN,
                                  login_probe=probe if fault == "identity" else login) as x:
            await x.feed(FEED)
            if fault == "restriction":
                session.restricted = True
            if fault == "waiting":
                session.state = Access.WAITING_FOR_USER
            await expect_blocked(x.handoff(USE))
            assert x.owner == OPEN and not store.task.visited()
            if fault == "identity":
                assert x.transfers[-1].outcome == "failed"
            else:
                assert not second.operations
            if fault != "waiting":
                n = len(first.operations)
                await expect_blocked(x.feed(FEED))
                assert len(first.operations) == n


async def run(root, real, report):
    if not real:
        await negatives(root)
        report["injected"] = dict(serial=True, identity_change_failures=1, restricted_blocked=True, waiting_blocked=True)
    for source, target in ((OPEN,None), (USE,None), (OPEN,USE), (USE,OPEN)):
        name = source+"->"+target if target else source
        row = report["arms"][name] = {}
        await arm(root, real, source, target, row)
        if target:
            row["vs"] = {}
            for control in (OPEN, USE):
                base = report["arms"][control]
                row["vs"][control] = dict(new_valid=sorted(set(row["valid"])-set(base["valid"])),
                                         delta_ms_per_valid=round(row["ms_per_valid"]-base["ms_per_valid"], 2),
                                         delta_ops_per_valid=row["ops_per_valid"]-base["ops_per_valid"])
        print(name, row, flush=True)
    report["result"] = "PASS"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--offline", action="store_true")
    group.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("assertions required")
    mode = "browser" if args.browser else "offline"
    cmd, display = c07.display_command(mode, [sys.executable, "-B", str(Path(__file__).resolve()), "--browser"])
    if display == "xvfb":
        os.execvp(cmd[0], cmd)
    if args.offline:
        c07.c05.offline_env()
    else:
        for key in list(os.environ):
            if key.startswith(("LANGSMITH_", "LANGCHAIN_", "OPENAI_", "MPS_")):
                del os.environ[key]
    os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
    root = ROOT/(mode+"-"+uuid4().hex)
    root.mkdir(parents=True)
    report = dict(result="NOT_VERIFIED", mode=mode, model=0, langsmith=0, arms={})
    try:
        asyncio.run(run(root, args.browser, report))
    except Exception as exc:
        report["error"] = type(exc).__name__
        raise
    finally:
        (root/"report.json").write_text(json.dumps(report, indent=2))
        print(report["result"], root/"report.json")
