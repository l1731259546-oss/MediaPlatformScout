"""OpenCLI pilot: borrow B18 targets only. No adapter, launch or fallback commands."""
import asyncio
import inspect
import json
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from . import runtime
from .browser_operations import OBSERVE, CapabilityError, button, observation
from .browser_session import BrowserSession, DetailFailure, NavigationAborted, NavigationTimeout, WaitingForUser
from .task_state import BudgetExhausted, WorkKey
from .work_store import WorkStore


class OpenCLIError(RuntimeError):
    """Safe diagnostic code. Raw CLI output may contain private page data."""


def _bridge_stage(error):
    message = error.get("message")
    if not isinstance(message,str):
        return "bridge_connect"
    for prefix,stage in (
        ("Browser Bridge extension not connected","extension_registration"),
        ("Multiple Browser Bridge profiles","profile_selection"),
        ("Browser profile ","profile_disconnected"),
        ("Failed to start opencli daemon","daemon_start"),
        ("Stale daemon could not be replaced","daemon_version"),
    ):
        if message.startswith(prefix):
            return stage
    return "bridge_connect"


@dataclass(frozen=True)
class Operation:
    command: str
    tab: str
    elapsed_ms: float
    error: str | None
    requested_skill: str | None
    connection_stage: str | None = None


def _origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("需要获准的 HTTP(S) 站点")
    return parsed.scheme, parsed.hostname, parsed.port


def _detail_url(requested, actual):
    try:
        same_origin = _origin(requested)==_origin(actual)
    except ValueError:
        same_origin = False
    if not same_origin:
        raise DetailFailure("detail_redirect_outside_origin",actual_url=actual)
    before,after = urlsplit(requested),urlsplit(actual)
    same_path = (before.path==after.path or
                 (not before.path.endswith("/") and before.path+"/"==after.path) or
                 (not after.path.endswith("/") and after.path+"/"==before.path))
    def business_query(url):
        values = {}
        for name,value in parse_qsl(url.query,keep_blank_values=True):
            if not name.lower().startswith("utm_"):
                values.setdefault(name,[]).append(value)
        return values
    if not same_path or before.fragment!=after.fragment or business_query(before)!=business_query(after):
        raise DetailFailure("detail_redirect_identity_changed",actual_url=actual)
    return actual


async def _target(page):
    session = await page.context.new_cdp_session(page)
    try:
        return (await session.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
    finally:
        await session.detach()


class OpenCLIExecutor:
    """One approved origin. Seed both tabs with its neutral landing page before binding."""

    def __init__(self, session: BrowserSession, store: WorkStore, *, platform: str,
                 landing: str, profile: str | None = None, executable="opencli", trace=None,
                 instruction: str = "", session_navigation: bool = False):
        self.session_navigation = session_navigation
        self.session, self.store = session, store
        self.platform = platform.strip().casefold()
        if not self.platform or (profile is not None and (not profile.strip() or profile.startswith("-"))):
            raise ValueError("需要平台及专属 Bridge 配置名")
        self.landing, self.origin = landing, _origin(landing)
        self.profile, self.executable, self.trace = profile, executable, trace
        # Only a delegation marker; read_file evidence belongs to the Collector trace.
        marker = instruction.lstrip().partition(" ")[0]
        self.requested_skill = marker[1:] if marker.startswith("$") else None
        self.operations: list[Operation] = []
        self._lock = asyncio.Lock()
        self._stopped = False

    async def _dispatch(self, args):
        env = {k: os.environ[k] for k in ("HOME", "PATH", "SYSTEMROOT", "USERPROFILE",
               "LOCALAPPDATA", "TMPDIR", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR") if k in os.environ}
        env.update(runtime.child_system_env())
        # Let the CLI report a handshake or command error before the outer watchdog.
        opening = args[0] == "open"
        # Leave time for reconnect backoff and the extension’s 30 s keepalive.
        env.update(OPENCLI_BROWSER_CONNECT_TIMEOUT="45",
                   OPENCLI_BROWSER_COMMAND_TIMEOUT="45" if opening else "20")
        profile = ["--profile", self.profile] if self.profile else []
        proc = await asyncio.create_subprocess_exec(
            *runtime.opencli_command(self.executable), *profile, "browser", *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env)
        try:
            async with asyncio.timeout(100 if opening else 80):
                raw, _ = await proc.communicate()
        except TimeoutError:
            raise OpenCLIError("dispatch_timeout_" + args[0]) from None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            raise OpenCLIError("invalid_envelope") from None
        if not isinstance(body, dict):
            raise OpenCLIError("invalid_envelope")
        if proc.returncode or body.get("ok") is not True:
            error = body.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", code):
                code = "command_failed"
            exc = OpenCLIError(code)
            if code=="BROWSER_CONNECT":
                exc.connection_stage = _bridge_stage(error)
            raise exc
        return body.get("data")

    async def _call(self, tab, name, command, *args):
        start = time.monotonic()
        error = stage = None
        try:
            span = self.trace.event("opencli."+command, backend="opencli", agent_role="collector",
                                    module_id="B19") if self.trace else nullcontext()
            with span:
                return await self._dispatch([command, *args, "--session", name])
        except BaseException as exc:
            error = str(exc) if isinstance(exc, OpenCLIError) else type(exc).__name__
            stage = getattr(exc,"connection_stage",None)
            raise
        finally:
            self.operations.append(Operation(command, tab, (time.monotonic()-start)*1000,
                                             error, self.requested_skill,stage))

    async def _release(self, tab, name, page, target):
        # A timed-out navigate may still own the Bridge lease. Only retry cleanup.
        for delay in (0, .5, 1, 2, 4):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with asyncio.timeout(8):
                    await self._call(tab, name, "unbind")
                return
            except OpenCLIError as exc:
                if str(exc) != "SESSION_BUSY":
                    raise
                if delay == 4:
                    # Bridge removes borrowed leases on tabs.onRemoved. Only retire
                    # our failed B18 target, never other tabs or a shared daemon.
                    if (getattr(self.session, "_pages", {}).get(tab) is page
                            and not page.is_closed() and await _target(page) == target):
                        await page.close()
                    raise

    async def _open(self, page, tab, name, url):
        # A late acknowledgement is not permission to send a second navigation.
        responses = []
        def record(response):
            if (response.request.is_navigation_request() and response.frame == page.main_frame
                    and response.url == url):
                responses.append(response.status)

        watching = hasattr(page, "remove_listener")
        if watching:
            page.on("response", record)
        try:
            try:
                return await self._call(tab, name, "open", url)
            except OpenCLIError as exc:
                if str(exc) != "command_result_unknown" or not watching:
                    raise
                # Only reconcile a fresh, successful top-level document at the exact
                # destination. _step still checks identity, URL and the access gate.
                for _ in range(30):
                    if page.is_closed() or any(status >= 400 for status in responses):
                        break
                    if responses and 200 <= responses[-1] < 300 and page.url == url:
                        return None
                    await asyncio.sleep(.2)
                raise
        finally:
            if watching:
                page.remove_listener("response", record)

    async def _select_bridge_profile(self, page):
        if self.profile is not None or getattr(self.session,"_extension",None) is None:
            return
        from playwright.async_api import Error
        stage = "extension_load"
        deadline = time.monotonic()+5
        while time.monotonic()<deadline:
            for worker in page.context.service_workers:
                if not worker.url.startswith("chrome-extension://") or not worker.url.endswith("/dist/background.js"):
                    continue
                try:
                    async with asyncio.timeout(max(.01,deadline-time.monotonic())):
                        info = await worker.evaluate("""async () => {
                            const manifest = chrome.runtime.getManifest();
                            if (manifest.name !== 'OpenCLI' || manifest.version !== '1.0.29') return null;
                            return (await chrome.storage.local.get('opencli_context_id_v1')).opencli_context_id_v1 || '';
                        }""")
                except (Error,TimeoutError):
                    continue
                if info is not None:
                    stage = "extension_identity"
                    if isinstance(info,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}",info):
                        self.profile = info
                        return
            await asyncio.sleep(.1)
        exc = OpenCLIError("BROWSER_CONNECT")
        exc.connection_stage = stage
        raise exc

    async def check_connection(self):
        """Bind the session-owned blank tab without navigating a platform."""
        return await self._step("feed","about:blank","state")

    async def _step(self, tab, expected, command, *args):
        async def operate(page):
            if page.url != expected:
                raise OpenCLIError("unexpected_page")
            target = await _target(page)
            name = "scout-" + uuid4().hex
            try:
                await self._select_bridge_profile(page)
            except OpenCLIError as exc:
                self.operations.append(Operation("bridge_preflight",tab,0,str(exc),
                                                 self.requested_skill,exc.connection_stage))
                raise
            await self._call(tab, name, "bind", "--page", target)
            try:
                state = await self._call(tab, name, "state")
                if not isinstance(state, dict) or state.get("url") != expected or page.url != expected:
                    raise OpenCLIError("bound_url_mismatch")
                if command in ("inspect","scroll","crop","click"):
                    from .browser_operations import CONTROLS, crop_screenshot
                    view = observation(await self._call(tab,name,"eval",OBSERVE),expected)
                    result = view
                    if command != "inspect":
                        before,ref = args
                        if before["y"]!=view["y"] or before["viewport"]!=view["viewport"] or before["modal"]!=view["modal"]:
                            raise CapabilityError("stale_view")
                        if command=="scroll":
                            await self._call(tab,name,"scroll","down","--amount",str(max(1,int(view["viewport"][1]*.7))))
                        else:
                            node=before["nodes"][ref]
                            if node not in view["nodes"]:
                                raise CapabilityError("stale_reference")
                            if command=="click":
                                button(node,view["modal"])
                                await self._call(tab,name,"click",CONTROLS,"--nth",str(node["index"]))
                            elif node["type"]=="media":
                                encoded=await self._call(tab,name,"screenshot")
                                result=await asyncio.to_thread(crop_screenshot,encoded,view["viewport"],node["box"])
                            else:
                                raise CapabilityError("invalid_media_reference")
                elif command == "open":
                    result = await self._open(page, tab, name, args[0])
                else:
                    result = await self._call(tab, name, command, *args)
            except BaseException as primary:
                try:
                    await self._release(tab, name, page, target)
                except Exception as cleanup:
                    primary.add_note("OpenCLI cleanup failed: " + type(cleanup).__name__)
                raise
            else:
                await self._release(tab, name, page, target)
            if page.is_closed() or await _target(page) != target:
                raise OpenCLIError("target_changed")
            return page.url, result
        try:
            outcome = await self.session.perform(self.platform, tab, operate)
            if isinstance(outcome, WaitingForUser):
                return outcome
            url, data = outcome
            if url != (args[0] if command == "open" else expected):
                raise OpenCLIError("navigation_unconfirmed")
            return data
        except BaseException as exc:
            stale = command in ("scroll","click","crop") and str(exc) in ("stale_reference","stale_view")
            empty_crop = command=="crop" and str(exc)=="opencli_screenshot_crop_empty"
            if not (isinstance(exc,CapabilityError) and (stale or empty_crop)):
                self._stopped = True
            raise

    async def observe(self, tab, url):
        return await self._step(tab,url,"inspect")

    async def operate(self, tab, view, action, ref=None):
        if action not in ("scroll","click","crop"):
            raise CapabilityError("unsupported_opencli_action")
        return await self._step(tab,view["url"],action,view,ref)

    async def _navigate(self, tab, url, detail):
        for attempt in range(2 if detail else 1):
            start = time.monotonic()
            error = None
            try:
                status = await self.session.navigate(self.platform,tab,url)
                if not isinstance(status,WaitingForUser) and status not in (200,202):
                    code = f"navigation_http_{status}"
                    if detail and (status in (404,410,None) or 500<=status<=599):
                        raise DetailFailure(code)
                    raise OpenCLIError(code)
                return status
            except NavigationAborted as exc:
                error = exc.code
                if not detail:
                    raise
                if attempt:
                    raise DetailFailure(exc.code,actual_url=exc.actual_url) from exc
            except NavigationTimeout as exc:
                error = exc.code
                if detail:
                    raise DetailFailure(exc.code) from exc
                raise
            except Exception as exc:
                error = str(exc) if isinstance(exc,(DetailFailure,OpenCLIError)) else getattr(exc,"code",type(exc).__name__)
                raise
            finally:
                self.operations.append(Operation("navigate",tab,(time.monotonic()-start)*1000,error,self.requested_skill))

    async def _read(self, tab, url, key=None):
        if self._stopped:
            raise OpenCLIError("executor_stopped")
        if _origin(url) != self.origin:
            raise ValueError("目标不在已授权站点")
        if self.session_navigation:
            # Commit/content readiness before acquiring any Bridge lease.
            status = await self._navigate(tab,url,key is not None)
            if isinstance(status, WaitingForUser):
                return status
            async def verify(page):
                if key is not None:
                    return _detail_url(url,page.url)
                if page.url != url:
                    raise OpenCLIError("navigation_unconfirmed")
                return url
            started = time.monotonic()
            error = None
            try:
                gate = await self.session.perform(self.platform, tab, verify)
            except (DetailFailure,OpenCLIError) as exc:
                error = str(exc)
                raise
            finally:
                self.operations.append(Operation("verify",tab,(time.monotonic()-started)*1000,error,self.requested_skill))
            if isinstance(gate, WaitingForUser):
                return gate
            url = gate
        else:
            # B18 owns creation and the neutral bootstrap. Only OpenCLI opens work URLs.
            seed = self.landing.partition("#")[0] + "#scout-" + uuid4().hex
            status = await self.session.navigate(self.platform, tab, seed)
            if isinstance(status, WaitingForUser):
                return status
            if status != 200:
                raise OpenCLIError("landing_failed")
            opened = await self._step(tab, seed, "open", url)
            if isinstance(opened, WaitingForUser):
                return opened
        if key:
            self.store.task.enter_detail(key)
        view = await self.observe(tab,url) if self.session_navigation else await self._step(tab, url, "snapshot")
        if isinstance(view, WaitingForUser):
            return view
        if not view:
            raise OpenCLIError("empty_snapshot")
        return view

    async def feed(self, url):
        async with self._lock:
            return await self._read("feed", url)

    async def detail(self, key: WorkKey, url: str, package):
        """package(snapshot) supplies WorkStore.save kwargs, never browser control."""
        async with self._lock:
            if key.platform != self.platform:
                raise ValueError("作品平台不匹配")
            saved = self.store.captures(key)
            if saved:
                return saved[-1]
            if key in self.store.task.visited():
                raise OpenCLIError("previous_entry_incomplete")
            if not self.store.task.progress().remaining:
                raise BudgetExhausted("浏览额度已耗尽")
            view = await self._read("detail", url, key)
            if isinstance(view, WaitingForUser):
                return view
            data = package(view)
            if inspect.isawaitable(data):
                data = await data
            if isinstance(data, WaitingForUser):
                return data
            return self.store.save(key, url, **data)
