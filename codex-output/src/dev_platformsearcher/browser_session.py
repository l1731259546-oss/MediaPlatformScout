"""One local persistent browser per session. Adapters share the same access gate."""
import asyncio
import json
import os
import shutil
import sys
from . import runtime
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from .config import BrowserConfig
from .browser_proxy import BrowserProxy

PROXY_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


class UserWaitTimeout(RuntimeError):
    pass


@dataclass(frozen=True)
class WaitingForUser:
    reason: str


class Access(StrEnum):
    READY = "READY"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    RESTRICTED = "RESTRICTED"


class NavigationTimeout(TimeoutError):
    """Safe phase label, without the request URL or proxy credentials."""

    def __init__(self, code, *, http_status=None):
        super().__init__(code)
        self.code, self.http_status = code,http_status


class NavigationAborted(NavigationTimeout):
    def __init__(self, actual_url):
        super().__init__("ERR_ABORTED")
        self.actual_url = actual_url


class DetailFailure(RuntimeError):
    """An item cannot be read, while the rest of the session may continue."""

    def __init__(self, code, *, actual_url=None):
        super().__init__(code)
        self.actual_url = actual_url


class NavigationTLSFailure(RuntimeError):
    """The browser rejected the TLS connection."""


class AccessRestricted(RuntimeError):
    """The caller must stop this platform, including any alternative executor."""

    def __init__(self, message, *, code="access_restricted", http_status=None):
        super().__init__(message)
        self.code, self.http_status = code,http_status


def _profile(path: Path) -> Path:
    path = path.expanduser()
    if path.is_symlink() or path.is_junction():
        raise ValueError("不可使用链接指向已有浏览器配置")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    marker = path / ".mediaplatformscout"
    if marker.is_symlink():
        raise ValueError("浏览器配置标记不能为链接")
    if not marker.is_file():
        if any(path.iterdir()):
            raise ValueError("请指定空目录或已有的 Scout 专属配置")
        marker.touch(mode=0o600, exist_ok=False)
    return path.resolve()


async def _detect(page) -> tuple[Access, str]:
    title = (await page.title()).strip().casefold()
    if title.startswith(("访问受限", "禁止访问", "access denied", "too many requests")):
        return Access.RESTRICTED, "restricted_title"
    if title in {"需要人工验证", "请登录", "登录", "login", "sign in", "log in", "just a moment...", "security verification"}:
        return Access.WAITING_FOR_USER, "login_or_verification_title"
    if await page.locator('iframe[title*="captcha challenge" i]:visible,'
                          'iframe[title="security challenge" i]:visible,'
                          'iframe[title="human verification" i]:visible').count():
        return Access.WAITING_FOR_USER, "visible_verification_frame"
    return Access.READY, ""


def _lock_windows_profile(profile):
    # Keep the handle alive until Chromium and the Playwright driver have exited.
    import msvcrt
    marker = (profile/".mediaplatformscout").open("r+b")
    try:
        msvcrt.locking(marker.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        marker.close()
        raise RuntimeError("专属浏览器配置正在使用或无法锁定，请关闭旧任务或更换 MPS_BROWSER_PROFILE") from exc
    return marker


class BrowserSession:
    """Use as an async context manager. Pass a stable platform ID across adapters.

    Each operation is one page-scoped step. Return data, never retain a page for
    later actions. A site probe may recognize additional access barriers.
    """

    def __init__(self, config: BrowserConfig, *, executable: str | None = None,
                 extension_dir: Path | None = None, expose_cdp: bool = False,
                 probe: Callable[[Any], Awaitable[Access]] | None = None):
        if type(config.max_tabs) is not int or config.max_tabs not in (1, 2):
            raise ValueError("浏览器仅支持一个或两个活动标签页")
        self.config = config
        self._extension = extension_dir
        self._expose_cdp = expose_cdp
        self._endpoint = None
        self._executable = executable
        if not executable and os.getenv("MPS_CHROMIUM_BIN") and not (sys.platform=="win32" and extension_dir):
            self._executable = str(runtime.directory("MPS_CHROMIUM_BIN", ""))
        self._probe = probe
        self._lock = asyncio.Lock()
        self._pages = {}
        self._owners = {}
        self._statuses = {}
        self._restricted = set()
        self._waiting = None
        self._context = self._driver = None
        self._proxy = None
        self._profile_lock = None

    @property
    def cdp_endpoint(self) -> str | None:
        """Session-local loopback endpoint. Do not persist it or put it in traces."""
        return self._endpoint

    def _launch_options(self):
        ignore = ["--disable-popup-blocking"]
        args = ["--no-first-run", "--disable-background-networking"]
        if self._extension is not None:
            folder = Path(self._extension).resolve(strict=True)
            if "," in str(folder) or not (folder / "manifest.json").is_file():
                raise ValueError("需要单个已解压的扩展目录")
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or manifest.get("manifest_version") != 3:
                raise ValueError("需要 Manifest V3 扩展")
            ignore.append("--disable-extensions")
            args.extend([f"--disable-extensions-except={folder}", f"--load-extension={folder}"])
        if self._expose_cdp:
            args.extend(["--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0"])
        return dict(args=args, ignore_default_args=ignore)

    async def __aenter__(self):
        from playwright.async_api import async_playwright

        async with self._lock:
            if self._driver is not None:
                raise RuntimeError("浏览器已启动")
            options = self._launch_options()
            profile = _profile(self.config.profile_dir)
            port_file = profile / "DevToolsActivePort"
            previous = port_file.read_bytes() if self._expose_cdp and port_file.is_file() else None
            try:
                if sys.platform=="win32":
                    self._profile_lock = _lock_windows_profile(profile)
                self._driver = await async_playwright().start()
                self._proxy = BrowserProxy.from_env()
                if self._proxy:
                    # Only authenticated proxy sessions use the approved UA.
                    # Playwright otherwise forces loopback through the upstream too.
                    # OpenCLI Bridge must reach the local daemon via HTTP and WS.
                    options.update(proxy={"server":await self._proxy.start(),
                                          "bypass":"127.0.0.1,localhost,[::1]"},
                                   user_agent=PROXY_USER_AGENT)
                executable = self._executable
                if not executable and sys.platform != "win32":
                    executable = shutil.which("google-chrome") or shutil.which("chromium")
                if self._extension is not None:
                    executable = self._executable  # Default to Playwright Chromium for unpacked extensions.
                    if not executable and not self.config.headed:
                        options["channel"] = "chromium"  # Full Chromium supports extensions in headless mode.
                env = {k: os.environ[k] for k in (
                    "HOME", "PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "LANG",
                    "XDG_RUNTIME_DIR", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "LOCALAPPDATA",
                    "USERPROFILE") if k in os.environ}
                env.update(runtime.child_system_env())
                self._context = await self._driver.chromium.launch_persistent_context(
                    str(profile), executable_path=executable, headless=not self.config.headed,
                    env=env, no_viewport=True, **options,
                )
                if self._expose_cdp:
                    current = port_file.read_bytes()
                    lines = current.splitlines()
                    if (current == previous or len(lines) != 2 or not lines[0].isdigit()
                            or not 0 < int(lines[0]) <= 65535 or not lines[1].startswith(b"/devtools/browser/")):
                        raise RuntimeError("无法确认本次浏览器 CDP 端点")
                    self._endpoint = f"http://127.0.0.1:{int(lines[0])}"
                pages = self._context.pages
                for extra in pages[1:]:
                    await extra.close()
                self._register("feed", pages[0] if pages else await self._context.new_page())
                self._context.on("page", self._close_unmanaged)
            except BaseException:
                await self._close()
                raise
        return self

    def _register(self, slot, page):
        self._pages[slot] = page
        self._statuses.pop(slot, None)

        def response(r):
            if (self._pages.get(slot) is page and r.request.is_navigation_request()
                    and r.frame == page.main_frame):
                self._statuses[slot] = r.status

        page.on("response", response)

    async def _close_unmanaged(self, page):
        # Context page events may arrive before new_page() returns.
        async with self._lock:
            if self._context and page not in self._pages.values() and not page.is_closed():
                await page.close()

    async def _close(self):
        self._endpoint = None
        try:
            if self._context:
                await self._context.close()
        finally:
            self._context = None
            self._pages.clear()
            self._owners.clear()
            self._statuses.clear()
            self._waiting = None
            driver, self._driver = self._driver, None
            proxy, self._proxy = self._proxy, None
            try:
                if proxy:
                    await proxy.close()
            finally:
                try:
                    if driver:
                        await driver.stop()
                finally:
                    if self._profile_lock is not None:
                        self._profile_lock.close()
                        self._profile_lock = None

    async def __aexit__(self, *exc):
        async with self._lock:
            await self._close()

    @property
    def state(self) -> Access:
        return Access.WAITING_FOR_USER if self._waiting else Access.READY

    def _check(self, platform):
        if not self._context:
            raise RuntimeError("浏览器未启动")
        key = platform.strip().casefold()
        if not key:
            raise ValueError("缺少平台标识")
        if key in self._restricted:
            raise AccessRestricted(f"{key} 已限制访问，停止该平台采集")
        return key

    async def _inspect(self, key, slot, status=None):
        page = self._pages[slot]
        if status is None:
            status = self._statuses.get(slot)
        if status in (403, 429, 451):
            access = Access.RESTRICTED
        else:
            access, cause = await _detect(page)
            extra = Access.READY
            if self._probe:
                extra = Access(await self._probe(page))
                if access == Access.READY or extra == Access.RESTRICTED:
                    access = extra
                    if extra in (Access.WAITING_FOR_USER,Access.RESTRICTED):
                        cause = "access_probe"
            if status == 401 and access == Access.READY:
                access = Access.WAITING_FOR_USER
                cause = "http_401"
        if access == Access.RESTRICTED:
            self._waiting = None
            self._restricted.add(key)
            code = f"http_{status}" if status in (403, 429, 451) else cause
            raise AccessRestricted(f"{key} 已限制访问，停止该平台采集（{code}）",
                                   code=code,http_status=status)
        if access == Access.WAITING_FOR_USER:
            notice = WaitingForUser(f"{key} 需要登录或人工验证，请在专属浏览器处理后通知继续（{cause}）")
            self._waiting = (key, slot, notice)
            return notice
        return None

    async def resume(self):
        """Explicit user acknowledgement. Never reload or submit a login form."""
        async with self._lock:
            if self._waiting:
                key, slot, _ = self._waiting
                if not self._pages[slot].is_closed():
                    notice = await self._inspect(key, slot)
                    if notice:
                        return notice
                self._waiting = None
            return None

    @property
    def proxy_status(self):
        if not self._proxy:
            return "未启用认证代理"
        return "认证代理 · Chromium 校验证书"

    async def perform(self, platform: str, tab: Literal["feed", "detail"],
                      operation: Callable[[Any], Awaitable[Any]]):
        async with self._lock:
            key = self._check(platform)
            if self._waiting:
                return self._waiting[2]
            if tab not in ("feed", "detail"):
                raise ValueError("仅支持信息流页和详情页")
            slot = "feed" if self.config.max_tabs == 1 else tab
            page = self._pages.get(slot)
            if page is None or page.is_closed():
                page = await self._context.new_page()
                self._register(slot, page)
            elif self._owners.get(slot) == key:
                # A delayed redirect may have reached a challenge between steps.
                notice = await self._inspect(key, slot)
                if notice:
                    return notice
            self._owners[slot] = key
            result = await operation(page)
            notice = await self._inspect(key, slot, getattr(result, "status", None))
            return notice if notice else result

    async def navigate(self, platform: str, tab: Literal["feed", "detail"], url: str):
        """Return an HTTP status or a workflow-compatible WaitingForUser signal."""
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("只允许 HTTP(S) 页面")
        async def open_page(page):
            from playwright.async_api import Error, TimeoutError as PlaywrightTimeout
            try:
                response = await page.goto(url, wait_until="commit", timeout=45000)
            except PlaywrightTimeout:
                raise NavigationTimeout("document_commit") from None
            except Error as exc:
                if "net::ERR_ABORTED" in str(exc):
                    raise NavigationAborted(page.url) from None
                if "ERR_CERT_" in str(exc) or "ERR_SSL_" in str(exc):
                    raise NavigationTLSFailure("navigation_tls_verification_failed") from None
                raise
            # Let the access gate handle login, restrictions and HTTP errors immediately.
            if response is not None and response.status >= 400:
                return response
            try:
                await page.wait_for_function(
                    """() => document.readyState !== 'loading' ||
                        !!document.querySelector('main a[href], [role=main] a[href], input[type="password"]')""",
                    polling=200, timeout=25000)
            except PlaywrightTimeout:
                raise NavigationTimeout("document_readiness",http_status=response.status if response else None) from None
            return response

        result = await self.perform(platform, tab, open_page)
        return result if isinstance(result, WaitingForUser) else getattr(result, "status", None)
