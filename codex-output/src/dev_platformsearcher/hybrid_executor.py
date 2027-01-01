"""One explicit transfer per browser task. The caller owns the B18 session."""
import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from time import monotonic

from .browser_session import Access, AccessRestricted
from .browser_use_executor import DetailCommunicationError
from .workflow import WaitingForUser


class HandoffError(RuntimeError):
    pass


@dataclass(frozen=True)
class Transfer:
    source: str
    target: str
    outcome: str
    elapsed_ms: float
    error: str | None


class HybridExecutor:
    """Use exclusively with fresh B19/B20 instances. login_probe returns an opaque
    stable identity or None for a lost login. Never persist its return value.
    """

    def __init__(self, opencli, browser_use, *, initial, login_probe, trace=None):
        self._drivers = {"opencli": opencli, "browser-use": browser_use}
        if (initial not in self._drivers or opencli.session is not browser_use.session
                or opencli.store is not browser_use.store or opencli.platform != browser_use.platform
                or opencli.landing != browser_use.landing or not callable(login_probe)):
            raise ValueError("需要同一会话、平台、入口和作品库")
        self.session, self.store, self.platform = opencli.session, opencli.store, opencli.platform
        self._probe, self._trace = login_probe, trace
        self._owner = initial
        self._lock = asyncio.Lock()
        self._active = self._transferred = False
        self._last_tab = None
        self.transfers: list[Transfer] = []

    @property
    def owner(self):
        return self._owner

    async def __aenter__(self):
        async with self._lock:
            if self._active or self.session.state != Access.READY:
                raise HandoffError("session_not_ready")
            driver = self._drivers["browser-use"]
            await driver.__aenter__()
            self._active = True
            return self

    async def __aexit__(self, *exc):
        async with self._lock:
            self._active = False
            await self._drivers["browser-use"].__aexit__(*exc)

    def _check(self):
        if not self._active:
            raise HandoffError("inactive")
        self.session._check(self.platform)

    async def _connect(self):
        # B20 requires one spare tab and a navigated target. An initial blank
        # Chromium tab may be replaced by the CDP bootstrap.
        driver = self._drivers["browser-use"]
        if driver._process:
            return None
        if self.session._pages["feed"].url == "about:blank":
            status = await self.session.navigate(self.platform, "feed", driver.landing)
            if isinstance(status, WaitingForUser):
                return status
            if status != 200:
                raise HandoffError("landing_failed")
        return await self.session.perform(self.platform, "feed", driver._start)

    async def _run(self, action, *args):
        async with self._lock:
            self._check()
            driver = self._drivers[self._owner]
            previous = len(driver.operations)
            try:
                if action == "detail":
                    notice = await self._connect()
                    if isinstance(notice, WaitingForUser):
                        return notice
                result = await getattr(driver, action)(*args)
                # Browser Use starts itself on its first feed. When OpenCLI
                # leads, attach after unbind while the detail slot is free.
                if action == "feed" and not isinstance(result, WaitingForUser):
                    notice = await self._connect()
                    if isinstance(notice, WaitingForUser):
                        return notice
            except DetailCommunicationError:
                raise
            except BaseException:
                self._active = False
                raise
            if len(driver.operations) > previous and not isinstance(result, WaitingForUser):
                self._last_tab = action
            return result

    async def feed(self, url):
        return await self._run("feed", url)

    async def detail(self, key, url, package):
        return await self._run("detail", key, url, package)

    async def _state(self):
        session = self.session
        self._check()
        if session.state != Access.READY:
            raise HandoffError("waiting_for_user")
        identity = await self._probe(session)
        if not identity:
            raise HandoffError("login_lost")
        pages = tuple((slot, p, p.url) for slot, p in session._pages.items())
        if (any(p.is_closed() for _, p, _ in pages)
                or set(session._context.pages) != {p for _, p, _ in pages}):
            raise HandoffError("unmanaged_tab")
        task = self.store.task
        visited = task.visited()
        return (session._context, session.config.profile_dir, session.cdp_endpoint, identity,
                pages, task.progress(), visited, tuple(self.store.captures(k) for k in visited))

    async def handoff(self, target):
        """Confirm control by a read-only snapshot on the existing tab. Never replay detail."""
        async with self._lock:
            start, source = monotonic(), self._owner
            outcome, error = "blocked", None
            try:
                self._check()
                if target not in self._drivers or target == source or self._transferred:
                    raise HandoffError("invalid_or_repeat_transfer")
                if not self._last_tab or self.session.state != Access.READY:
                    raise HandoffError("no_ready_page")
                outcome = "failed"
                span = self._trace.event("hybrid.handoff", module_id="B21", agent_role="collector",
                                         backend=target) if self._trace else nullcontext()
                with span:
                    before = await self._state()
                    tab = self._last_tab
                    url = self.session._pages[tab].url
                    driver = self._drivers[target]
                    if target == "opencli":
                        result = await driver._step(tab, url, "snapshot")
                    else:
                        result = await driver._step(tab, "snapshot", url)
                    if isinstance(result, WaitingForUser):
                        outcome = "waiting"
                        return result
                    if not result or not result.get("snapshot") or before != await self._state():
                        raise HandoffError("handoff_state_changed")
                    self._owner, self._transferred = target, True
                    outcome = "success"
            except BaseException as exc:
                error = type(exc).__name__
                if outcome == "failed" or isinstance(exc, AccessRestricted):
                    self._active = False
                raise
            finally:
                self.transfers.append(Transfer(source, target, outcome,
                                               round((monotonic()-start)*1000, 2), error))
