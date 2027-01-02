"""Browser Use 1.0.12 pilot. One isolated browser driver, no autonomous Agent."""
from __future__ import annotations

import asyncio
import inspect
import base64
import json
import logging
import os
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4


async def _cleanup_driver_temp(tmp):
    if tmp is None:
        return
    for attempt in range(3):
        try:
            tmp.cleanup()
            return
        except PermissionError:
            if sys.platform != "win32":
                raise
            if attempt < 2:
                await asyncio.sleep(.1 * (attempt + 1))
    logging.getLogger(__name__).warning("browser_use_temp_cleanup_permission_denied")


class BrowserUseError(RuntimeError):
    pass


class DetailCommunicationError(BrowserUseError):
    """A detail read could not be recovered, but the session can continue."""

    def __init__(self, code, *, actual_url=None):
        super().__init__(code)
        self.actual_url = actual_url


_COMMUNICATION_CODES = {
    "driver_command_timeout", "driver_connect_timeout", "driver_disconnected",
    "invalid_driver_output", "driver_pipe_closed", "TimeoutError", "ConnectionError",
    "BrokenPipeError", "ConnectionResetError", "IPCResponseTimeout",
}


def _command(h, request):
    target = request["target"]
    h.switch_tab(target, activate=False)
    if h.current_tab()["targetId"] != target or h.page_info()["url"] != request["expected"]:
        raise BrowserUseError("identity_mismatch")
    if request["action"] == "open":
        result = h.goto_url(request["url"])
        if result.get("errorText") or not h.wait_for_load(timeout=12):
            raise BrowserUseError("navigation_failed")
        data = h.page_info()["url"]
    elif request["action"] in ("inspect","scroll","click","crop"):
        view = h.js(OBSERVE)
        if not isinstance(view,dict) or view.get("url")!=request["expected"]:
            raise BrowserUseError("invalid_backend_observation")
        data = view
        if request["action"]!="inspect":
            if any(view.get(k)!=request[k] for k in ("y","viewport","modal")):
                raise BrowserUseError("stale_view")
            w,height=view["viewport"]
            if request["action"]=="scroll":
                h.scroll(w//2,height//2,dy=max(1,int(height*.7)))
            else:
                node=request["node"]
                if node not in view["nodes"]:
                    raise BrowserUseError("stale_reference")
                x,y,width,height=node["box"]
                if request["action"]=="click":
                    h.click_at_xy(x+width//2,y+height//2)
                else:
                    clip=dict(x=x,y=y+view["y"],width=width,height=height,scale=1)
                    png=h.cdp("Page.captureScreenshot",format="png",clip=clip,captureBeyondViewport=False)
                    data=dict(url=view["url"],png=png["data"])
    elif request["action"] == "snapshot":
        data = {"url": h.page_info()["url"], "snapshot": h.js("document.body.innerText")}
    else:
        raise BrowserUseError("unsupported_command")
    if h.current_tab()["targetId"] != target:
        raise BrowserUseError("target_changed")
    return data


async def _worker():
    from importlib.metadata import version
    if version("browser-use") != "1.0.12":
        raise BrowserUseError("version_mismatch")
    from browser_use import Browser

    endpoint = input()
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", endpoint):
        raise BrowserUseError("invalid_endpoint")
    browser = Browser(cdp_url=endpoint, live_view=False)
    try:
        os.environ.update(await browser.start())
        from browser_harness import helpers
        if browser.kind != "cdp" or "browser_use.agent" in sys.modules:
            raise BrowserUseError("unexpected_driver")
        print(json.dumps({"ready": True, "version": version("browser-use")}), flush=True)
        for line in sys.stdin:
            try:
                data = _command(helpers, json.loads(line))
                row = {"data": data}
            except Exception as exc:
                row = {"error": str(exc) if isinstance(exc, BrowserUseError) else type(exc).__name__}
            print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        await browser.stop()


if __name__ == "__main__":
    # The isolated driver runs with -I and has no application import path.
    # Load the fixed observation from this package, never from an IPC payload.
    from runpy import run_path
    OBSERVE = run_path(str(Path(__file__).with_name("browser_operations.py")))["OBSERVE"]
    if sys.argv[1:] != ["--worker"]:
        raise SystemExit(2)
    try:
        asyncio.run(_worker())
    except Exception as exc:
        print(json.dumps({"error": "driver_" + type(exc).__name__}), flush=True)
        raise SystemExit(1)
    raise SystemExit(0)


from . import runtime
from .browser_operations import OBSERVE, CapabilityError, button, observation
from .browser_session import BrowserSession, NavigationTimeout, WaitingForUser
from .task_state import BudgetExhausted, WorkKey
from .work_store import WorkStore


@dataclass(frozen=True)
class Operation:
    command: str
    tab: str
    elapsed_ms: float
    error: str | None
    external_model_cost: str  # not_applicable or unknown, never an estimated zero


def _origin(url):
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username is not None:
        raise ValueError("需要授权的 HTTP(S) 来源")
    return p.scheme, p.hostname, p.port


def _verified_detail_url(requested, actual):
    try:
        same_origin = _origin(requested)==_origin(actual)
    except ValueError:
        same_origin = False
    if not same_origin:
        raise DetailCommunicationError("detail_redirect_outside_origin",actual_url=actual)
    want, got = urlsplit(requested),urlsplit(actual)
    def query(url):
        values = {}
        for name,value in parse_qsl(url.query,keep_blank_values=True):
            if not name.lower().startswith("utm_"):
                values.setdefault(name,[]).append(value)
        return values
    if want.path!=got.path or want.fragment!=got.fragment or query(want)!=query(got):
        raise DetailCommunicationError("detail_redirect_identity_changed",actual_url=actual)
    return actual


async def _target(page):
    cdp = await page.context.new_cdp_session(page)
    try:
        return (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
    finally:
        await cdp.detach()


def _driver_python(venv: Path, platform: str) -> Path:
    return venv/("Scripts/python.exe" if platform=="win32" else "bin/python")


class BrowserUseExecutor:
    """Use inside B18's async context. Start before creating the detail tab."""

    def __init__(self, session: BrowserSession, store: WorkStore, *, platform: str,
                 landing: str, python: Path | None = None, trace=None, session_navigation=False):
        self.session_navigation = session_navigation
        self.session, self.store, self.trace = session, store, trace
        self.platform = platform.strip().casefold()
        if not self.platform:
            raise ValueError("缺少平台标识")
        self.landing, self.origin = landing, _origin(landing)
        self.python = python or runtime.driver()
        self.operations: list[Operation] = []
        self._lock = asyncio.Lock()
        self._process = self._tmp = None
        self._stopped = False
        self._reconnecting = False

    async def __aenter__(self):
        if not self.session.cdp_endpoint or self._stopped:
            raise BrowserUseError("B18_loopback_required")
        return self

    async def __aexit__(self, *exc):
        self._stopped = True
        proc = self._process
        try:
            if proc:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                    raise BrowserUseError("driver_shutdown_timeout") from None
                if proc.returncode and not exc[0]:
                    raise BrowserUseError("driver_shutdown_failed")
        finally:
            await _cleanup_driver_temp(self._tmp)

    async def _exchange(self, line):
        p = self._process
        try:
            async with asyncio.timeout(35):
                p.stdin.write((line+"\n").encode())
                await p.stdin.drain()
                raw = await p.stdout.readline()
        except (BrokenPipeError, ConnectionResetError):
            raise BrowserUseError("driver_pipe_closed") from None
        except TimeoutError:
            phase = "command" if line.startswith("{") else "connect"
            raise BrowserUseError(f"driver_{phase}_timeout") from None
        if not raw:
            raise BrowserUseError("driver_disconnected")
        try:
            row = json.loads(raw)
        except ValueError:
            raise BrowserUseError("invalid_driver_output") from None
        if not isinstance(row, dict) or "error" in row:
            raise BrowserUseError(row.get("error") if isinstance(row, dict) else "bad_response")
        return row

    async def _start(self, page):
        pages = list(page.context.pages)
        if (page not in pages or self.session.config.max_tabs < 2
                or (not self._reconnecting and pages != [page])):
            raise BrowserUseError("bootstrap_needs_one_free_slot")
        root = runtime.location("data")/"tmp"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._tmp = TemporaryDirectory(dir=root)
        env = dict(PATH=os.environ.get("PATH",""), HOME=self._tmp.name, TMPDIR=self._tmp.name,
                   BH_RUNTIME_DIR=self._tmp.name, BH_AGENT_WORKSPACE=self._tmp.name, PYTHON_DOTENV_DISABLED="1",
                   ANONYMIZED_TELEMETRY="false", BH_TELEMETRY="0", BROWSER_USE_SETUP_LOGGING="false")
        if sys.platform == "win32":
            env.update(runtime.child_system_env())
            env.pop("HOMEDRIVE",None)
            env.pop("HOMEPATH",None)
            for name in ("USERPROFILE","APPDATA","LOCALAPPDATA","TEMP","TMP"):
                env[name] = self._tmp.name
        self._process = await asyncio.create_subprocess_exec(
            str(self.python), "-I", "-B", "-u", "-X", "utf8", str(Path(__file__).resolve()), "--worker",
            cwd=self._tmp.name, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=32*2**20)
        ready = await self._exchange(self.session.cdp_endpoint)
        if ready != {"ready": True, "version":"1.0.12"} or list(page.context.pages) != pages:
            raise BrowserUseError("bootstrap_target_mismatch")
        self._reconnecting = False

    async def _reset_transport(self):
        # A late response must not be mistaken for the next command's reply.
        proc, tmp = self._process, self._tmp
        self._process = self._tmp = None
        self._reconnecting = True
        try:
            if proc:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await asyncio.wait_for(proc.wait(),10)
        finally:
            await _cleanup_driver_temp(tmp)

    async def _step(self, tab, action, expected, url=None, **fields):
        for attempt in range(2):
            try:
                return await self._step_once(tab,action,expected,url,**fields)
            except BrowserUseError as exc:
                if action in ("scroll","click","crop") and str(exc) in ("stale_reference","stale_view"):
                    raise
                if tab!="detail" or action not in ("inspect","snapshot","crop") or str(exc) not in _COMMUNICATION_CODES:
                    self._stopped = True
                    raise
                await self._reset_transport()
                if attempt:
                    raise DetailCommunicationError(str(exc)) from exc

    async def _step_once(self, tab, action, expected, url=None, **fields):
        async def run(page):
            if page.url != expected:
                raise BrowserUseError("unexpected_page")
            target = await _target(page)
            if not self._process:
                await self._start(page)
            row = await self._exchange(json.dumps(dict(action=action, target=target, expected=expected, url=url, **fields)))
            if page.is_closed() or await _target(page) != target:
                raise BrowserUseError("target_changed")
            return page.url, row["data"]

        start, error = time.monotonic(), None
        try:
            span = self.trace.event("browser_use."+action, backend="browser-use",
                                    module_id="B20", agent_role="collector") if self.trace else nullcontext()
            with span:
                result = await self.session.perform(self.platform, tab, run)
                if isinstance(result, WaitingForUser):
                    return result
                current, data = result
                reported = data if action=="open" else data["url"]
                if current != (url or expected) or reported != current:
                    raise BrowserUseError("navigation_unconfirmed")
                return data
        except BaseException as exc:
            if not isinstance(exc,BrowserUseError):
                self._stopped = True
            error = str(exc) if isinstance(exc, BrowserUseError) else type(exc).__name__
            raise
        finally:
            self.operations.append(Operation(action, tab, (time.monotonic()-start)*1000,
                                             error, "unknown" if error else "not_applicable"))

    async def observe(self, tab, url):
        data = await self._step(tab,"inspect",url)
        return data if isinstance(data,WaitingForUser) else observation(data,url)

    async def operate(self, tab, view, action, ref=None):
        if action not in ("scroll","click","crop"):
            raise CapabilityError("unsupported_browser_use_action")
        node = None if action=="scroll" else view["nodes"][ref]
        if action=="click":
            button(node,view["modal"])
        if action=="crop" and node["type"]!="media":
            raise CapabilityError("invalid_media_reference")
        result = await self._step(tab,action,view["url"],node=node,
                                  y=view["y"],viewport=view["viewport"],modal=view["modal"])
        if isinstance(result,WaitingForUser) or action!="crop":
            return result
        return base64.b64decode(result["png"],validate=True)

    async def _read(self, tab, url, key=None):
        if self._stopped or not self.session.cdp_endpoint:
            raise BrowserUseError("session_unavailable")
        if _origin(url) != self.origin:
            raise ValueError("目标不在授权站点")
        if self.session_navigation:
            # Public sites may redirect or reject the homepage even when the requested
            # URL is valid. B18 owns navigation, Browser Use reads the same CDP target.
            status = await self.session.navigate(self.platform, tab, url)
            if isinstance(status, WaitingForUser):
                return status
            if status not in (200, 202):
                raise BrowserUseError(f"navigation_http_{status}")
            async def verify(page):
                if key is not None:
                    return _verified_detail_url(url,page.url)
                if page.url != url:
                    raise BrowserUseError("navigation_unconfirmed")
                return url
            confirmed = await self.session.perform(self.platform, tab, verify)
            if isinstance(confirmed, WaitingForUser):
                return confirmed
            url = confirmed
        else:
            seed = self.landing.partition("#")[0]+"#scout-"+uuid4().hex
            status = await self.session.navigate(self.platform, tab, seed)
            if isinstance(status, WaitingForUser):
                return status
            if status != 200:
                raise BrowserUseError("landing_failed")
            opened = await self._step(tab, "open", seed, url)
            if isinstance(opened, WaitingForUser):
                return opened
        if key:
            self.store.task.enter_detail(key)
        return await self.observe(tab,url) if self.session_navigation else await self._step(tab, "snapshot", url)

    async def feed(self, url):
        async with self._lock:
            return await self._read("feed", url)

    async def recover_source_failure(self, exc):
        if not (isinstance(exc,BrowserUseError) and str(exc) in _COMMUNICATION_CODES):
            return False
        if not self.session.cdp_endpoint:
            return False
        await self._reset_transport()
        self._stopped = False
        return True

    async def detail(self, key: WorkKey, url: str, package):
        async with self._lock:
            if key.platform != self.platform:
                raise ValueError("作品平台不匹配")
            saved = self.store.captures(key)
            if saved:
                return saved[-1]
            if key in self.store.task.visited():
                raise BrowserUseError("previous_entry_incomplete")
            if not self.store.task.progress().remaining:
                raise BudgetExhausted("浏览额度已耗尽")
            try:
                view = await self._read("detail", url, key)
            except DetailCommunicationError:
                raise
            except NavigationTimeout as exc:
                raise DetailCommunicationError(exc.code) from exc
            except BrowserUseError as exc:
                code = str(exc)
                if code in _COMMUNICATION_CODES:
                    await self._reset_transport()
                    self._stopped = False
                elif not (code=="navigation_http_None" or re.fullmatch(r"navigation_http_(?:404|410|5[0-9]{2})",code)):
                    raise
                raise DetailCommunicationError(code) from exc
            if isinstance(view, WaitingForUser):
                return view
            if not self.session_navigation and not view.get("snapshot"):
                raise BrowserUseError("empty_snapshot")
            data = package(view)
            if inspect.isawaitable(data):
                data = await data
            if isinstance(data, WaitingForUser):
                return data
            return self.store.save(key, url, **data)
