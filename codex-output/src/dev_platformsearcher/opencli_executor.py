"""OpenCLI pilot: borrow B18 targets only. No adapter, launch or fallback commands."""
import asyncio
import json
import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

from .browser_session import BrowserSession, WaitingForUser
from .task_state import BudgetExhausted, WorkKey
from .work_store import WorkStore


class OpenCLIError(RuntimeError):
    """Safe diagnostic code. Raw CLI output may contain private page data."""


@dataclass(frozen=True)
class Operation:
    command: str
    tab: str
    elapsed_ms: float
    error: str | None
    requested_skill: str | None


def _origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("需要获准的 HTTP(S) 站点")
    return parsed.scheme, parsed.hostname, parsed.port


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
                 instruction: str = ""):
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
        # Let the CLI report a handshake or command error before the outer watchdog.
        env.update(OPENCLI_BROWSER_CONNECT_TIMEOUT="15", OPENCLI_BROWSER_COMMAND_TIMEOUT="20")
        profile = ["--profile", self.profile] if self.profile else []
        proc = await asyncio.create_subprocess_exec(
            self.executable, *profile, "browser", *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env)
        try:
            async with asyncio.timeout(45):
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
            raise OpenCLIError(code)
        return body.get("data")

    async def _call(self, tab, name, command, *args):
        start = time.monotonic()
        error = None
        try:
            span = self.trace.event("opencli."+command, backend="opencli", agent_role="collector",
                                    module_id="B19") if self.trace else nullcontext()
            with span:
                return await self._dispatch([command, *args, "--session", name])
        except BaseException as exc:
            error = str(exc) if isinstance(exc, OpenCLIError) else type(exc).__name__
            raise
        finally:
            self.operations.append(Operation(command, tab, (time.monotonic()-start)*1000,
                                             error, self.requested_skill))

    async def _step(self, tab, expected, command, *args):
        async def operate(page):
            if page.url != expected:
                raise OpenCLIError("unexpected_page")
            target = await _target(page)
            name = "scout-" + uuid4().hex
            await self._call(tab, name, "bind", "--page", target)
            try:
                state = await self._call(tab, name, "state")
                if not isinstance(state, dict) or state.get("url") != expected or page.url != expected:
                    raise OpenCLIError("bound_url_mismatch")
                result = await self._call(tab, name, command, *args)
            finally:
                await self._call(tab, name, "unbind")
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
        except BaseException:
            self._stopped = True
            raise

    async def _read(self, tab, url, key=None):
        if self._stopped:
            raise OpenCLIError("executor_stopped")
        if _origin(url) != self.origin:
            raise ValueError("目标不在已授权站点")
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
        view = await self._step(tab, url, "snapshot")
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
            return self.store.save(key, url, **package(view))
