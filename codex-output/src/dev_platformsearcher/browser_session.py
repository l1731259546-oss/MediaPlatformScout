"""One local persistent browser per session. Adapters share the same access gate."""
import asyncio
import json
import os
from urllib.parse import urlsplit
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


@dataclass(frozen=True)
class WaitingForUser:
    reason: str


class Access(StrEnum):
    READY = "READY"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    RESTRICTED = "RESTRICTED"


class NavigationTimeout(TimeoutError):
    """Safe phase label, without the request URL or proxy credentials."""


class AccessRestricted(RuntimeError):
    """The caller must stop this platform, including any alternative executor."""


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


async def _detect(page) -> Access:
    title = (await page.title()).strip().casefold()
    if title in {"访问受限", "禁止访问", "access denied", "too many requests"}:
        return Access.RESTRICTED
    if title in {"需要人工验证", "请登录", "登录", "login", "sign in", "log in"}:
        return Access.WAITING_FOR_USER
    if await page.locator('input[type="password"]:visible').count():
        return Access.WAITING_FOR_USER
    return Access.READY


# Read-only observations. All dismissal actions use normal Playwright input.
_PIN_VIEW = r"""(wantButton=false) => {
  const visible = e => {
    const r=e.getBoundingClientRect(), style=getComputedStyle(e);
    return r.width>0 && r.height>0 && style.visibility==='visible' && +style.opacity>0 &&
      r.bottom>0 && r.right>0 && r.top<innerHeight && r.left<innerWidth;
  };
  const first = sel => [...document.querySelectorAll(sel)].find(visible);
  if (/access denied|too many requests|访问受限|禁止访问/i.test(document.title)) return {kind:'restricted'};
  if (first('iframe[src*="captcha" i], iframe[src*="challenge" i], [id*="captcha" i], [data-sitekey], input[autocomplete="one-time-code"]') ||
      /captcha|verify (you are|you're) human|security check|人机验证|安全验证|验证码/i.test(document.title+' '+document.body?.innerText?.slice(0,2500)))
    return {kind:'challenge'};
  if (/^\/(login|auth|signup)(\/|$)/i.test(location.pathname)) return {kind:'required'};
  const pwd=first('input[type=password]');
  const modal='[role=dialog],dialog,[aria-modal=true]';
  let box=pwd?.closest(modal) || [...document.querySelectorAll(modal)].find(e =>
    visible(e) && !e.closest('header,nav,[role=banner],[role=navigation]') &&
    /log in|sign in|welcome to pinterest|登录|登入/i.test(e.innerText) &&
    (e.matches('dialog[open],[aria-modal=true]') ||
     e.querySelector('input[type=email],input[autocomplete=username],form') ||
     /welcome to pinterest|log in to|sign in to|登录以|登录后/i.test(e.innerText)));
  if (!box && pwd) {
    for (let e=pwd.parentElement; e && e!==document.body; e=e.parentElement)
      if (getComputedStyle(e).position==='fixed') { box=e; break; }
  }
  if (box && /captcha|security check|verify you are human|安全验证|验证码/i.test(box.innerText))
    return {kind:'challenge'};
  if (box) {
    // Close controls can be siblings of the dialog inside a fixed backdrop.
    // Do not search the page header, where the search-field clear icon lives.
    let scope=box;
    for (let e=box; e && e!==document.body; e=e.parentElement) {
      if (getComputedStyle(e).position==='fixed') {
        if (!e.querySelector('main,nav,[role=search],input[type=search]')) scope=e;
        break;
      }
    }
    const closeName=/^(?:[×✕✖x]|close|dismiss|not now|maybe later|continue as guest|关闭|关闭弹窗|暂不|稍后再说|以访客身份继续)(?: (?:the )?(?:login |log in |sign up |signup )?(?:dialog|modal|popup|window|button))?$/i;
    const candidates=[...scope.querySelectorAll('button,[role=button]')].filter(b=>{
      if (!visible(b) || b.disabled || b.matches('[aria-disabled=true],a[href]') ||
          (b.form && b.type==='submit') || b.closest('[role=search],nav,header[role=banner]')) return false;
      const labels=(b.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
        .map(id=>document.getElementById(id)).filter(e=>e && scope.contains(e));
      const name=(labels.map(e=>e.textContent).join(' ').trim() ||
                  b.getAttribute('aria-label') || b.innerText?.trim() ||
                  b.getAttribute('title') || b.querySelector('svg title')?.textContent ||
                  b.querySelector('svg[aria-label]')?.getAttribute('aria-label') || '').trim();
      return closeName.test(name) || (!name && /^(?:modal-close|close-modal|close-button|close-dialog|close-icon)$/i.test(b.getAttribute('data-test-id')));
    });
    if (wantButton===true) return candidates.length===1 ? candidates[0] : null;
    const dialog={kind:'dialog', closeCount:candidates.length,
      scope:scope===box?'dialog':'container', semantic:box.matches(modal)};
    const r=box.getBoundingClientRect();
    for (const x of [12,innerWidth-12]) {
      const y=Math.floor(innerHeight/2), e=document.elementFromPoint(x,y);
      if (!e || e.closest('a,button,input,label,form,[role=button],[tabindex="0"]')) continue;
      const b=e.getBoundingClientRect();
      if ((x<r.left || x>=r.right || e===box) &&
          (e.contains(box) || e===box || /backdrop|scrim|overlay/i.test(e.className)) &&
          b.width>=innerWidth*.95 && b.height>=innerHeight*.95 &&
          !['BODY','HTML'].includes(e.tagName)) return {...dialog,outside:[x,y]};
    }
    return dialog;
  }
  if (pwd) return {kind:'required'};
  let reason='no_pin_links_or_cards';
  const hit = e => {
    if (!visible(e) || e.closest('[inert],[aria-hidden=true],[aria-disabled=true],:disabled')) return false;
    const r=e.getBoundingClientRect();
    const left=Math.max(0,r.left), right=Math.min(innerWidth,r.right);
    const top=Math.max(0,r.top), bottom=Math.min(innerHeight,r.bottom);
    if (right-left<8 || bottom-top<8) return false;
    const target=document.elementFromPoint((left+right)/2,(top+bottom)/2);
    if (target && e.contains(target)) return true;
    reason='obstructed';
    return false;
  };
  for (const link of document.querySelectorAll('a[href*="/pin/"]')) {
    if (link.origin!==location.origin || !/^\/pin\/[^/]+/.test(link.pathname)) continue;
    if (reason!=='obstructed') reason='hidden_or_offscreen';
    if (hit(link)) return wantButton==='pin' ? link : {kind:'public',via:'link'};
  }
  // Guest search grids can render the entire image as a button without a Pin href.
  let cards=0, images;
  for (const card of document.querySelectorAll('button,[role=button]')) {
    if (!visible(card) || card.closest('header,nav,[role=banner],[role=navigation],[role=search],form')) continue;
    const r=card.getBoundingClientRect();
    if (r.width<96 || r.height<96) continue;
    const tile=card.closest('[data-test-id="pin"],[data-test-id="pinWrapper"],[data-grid-item],[data-pin-id]');
    // Some transparent card buttons sit above sibling images.
    const pool=tile ? [...tile.querySelectorAll('img')] :
      (images ??= [...document.querySelectorAll('img')].filter(visible));
    const image=pool.find(img=>{
      if (!visible(img) || !img.complete || !img.naturalWidth) return false;
      const b=img.getBoundingClientRect();
      const w=Math.min(r.right,b.right)-Math.max(r.left,b.left);
      const h=Math.min(r.bottom,b.bottom)-Math.max(r.top,b.top);
      if (w<r.width*.6 || h<r.height*.6) return false;
      return (tile || img.parentElement?.contains(card) || card.contains(img) || card.parentElement?.contains(img)) &&
        (tile || /^https:\/\/([a-z0-9-]+\.)*pinimg\.com\//i.test(img.currentSrc || img.src));
    });
    if (!image) continue;
    cards++;
    if (hit(card)) return wantButton==='pin' ? card : {kind:'public',via:'card',cards};
  }
  return {kind:'empty',reason,cards};
}"""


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
        if not executable and os.getenv("MPS_CHROMIUM_BIN"):
            self._executable = str(runtime.directory("MPS_CHROMIUM_BIN", ""))
        self._probe = probe
        self._lock = asyncio.Lock()
        self._pages = {}
        self._owners = {}
        self._statuses = {}
        self._restricted = set()
        self._pin_pending = set()
        self.pin_actions = []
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
                    # Only authenticated proxy sessions use the approved UA. Verify destination TLS.
                    # Playwright otherwise forces loopback through the upstream too.
                    # OpenCLI Bridge must reach the local daemon via HTTP and WS.
                    options.update(proxy={"server":await self._proxy.start(),
                                          "bypass":"127.0.0.1,localhost,[::1]"},
                                   user_agent=PROXY_USER_AGENT)
                executable = self._executable or shutil.which("google-chrome") or shutil.which("chromium")
                if self._extension is not None:
                    executable = self._executable  # Default to Playwright Chromium for unpacked extensions.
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
        self._pin_pending.discard(slot)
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
            self._pin_pending.clear()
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

    async def _pin_access(self, slot, page):
        from playwright.async_api import Error as PlaywrightError

        async def observe():
            status = self._statuses.get(slot)
            if status in (403, 429, 451):
                return {"kind":"restricted"}
            if status == 401 or page.url != original:
                return {"kind":"required"}
            return await page.evaluate(_PIN_VIEW)

        original = page.url
        view = await observe()
        if view["kind"] in ("dialog", "required"):
            self._pin_pending.add(slot)
        if view["kind"] == "dialog" and not self._waiting:
            # The initial skeleton can show the form before its controls are mounted.
            for _ in range(6):
                if view["kind"] != "dialog" or view.get("closeCount"):
                    break
                await asyncio.sleep(.25)
                view = await observe()
            for action in ("close", "escape", "outside"):
                view = await observe()
                if view["kind"] != "dialog":
                    break
                try:
                    if action == "close":
                        if view.get("closeCount") != 1:
                            continue
                        # Re-resolve after hydration and let Playwright verify actionability.
                        handle = await page.evaluate_handle(_PIN_VIEW, True)
                        try:
                            button = handle.as_element()
                            if button is None:
                                continue
                            await button.click(timeout=1200)
                        finally:
                            await handle.dispose()
                    elif action == "escape":
                        await page.keyboard.press("Escape")
                    elif view.get("outside"):
                        await page.mouse.click(*view["outside"])
                    else:
                        break
                    self.pin_actions.append(action)
                except PlaywrightError:
                    if page.is_closed():
                        raise
                await asyncio.sleep(.4)
            view = await observe()
        if slot in self._pin_pending:
            for _ in range(20):
                if view["kind"] != "empty":
                    break
                await asyncio.sleep(.2)
                view = await observe()
            if view["kind"] == "public":
                self._pin_pending.discard(slot)
        if view["kind"] == "restricted":
            return Access.RESTRICTED
        if slot in self._pin_pending or view["kind"] not in ("empty","public"):
            return Access.WAITING_FOR_USER
        return Access.READY

    async def _inspect(self, key, slot, status=None):
        page = self._pages[slot]
        if status is None:
            status = self._statuses.get(slot)
        if status in (403, 429, 451):
            access = Access.RESTRICTED
        else:
            access = await _detect(page)
            extra = Access.READY
            if self._probe:
                extra = Access(await self._probe(page))
                if access == Access.READY or extra == Access.RESTRICTED:
                    access = extra
            url = getattr(page, "url", "")
            if (isinstance(url, str) and urlsplit(url).hostname in {"www.pinterest.com","pinterest.com"}
                    and status != 401 and access != Access.RESTRICTED
                    and extra == Access.READY
                    and (await page.title()).strip().casefold() not in
                    {"需要人工验证","请登录","登录","login","sign in","log in"}):
                access = await self._pin_access(slot, page)
            if status == 401 and access == Access.READY:
                access = Access.WAITING_FOR_USER
        if access == Access.RESTRICTED:
            self._waiting = None
            self._restricted.add(key)
            raise AccessRestricted(f"{key} 已限制访问，停止该平台采集")
        if access == Access.WAITING_FOR_USER:
            notice = WaitingForUser(f"{key} 需要登录或人工验证，请在专属浏览器处理后通知继续")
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
            if self._proxy is None:
                return await page.goto(url, wait_until="domcontentloaded")
            from playwright.async_api import TimeoutError as PlaywrightTimeout
            try:
                response = await page.goto(url, wait_until="commit", timeout=45000)
            except PlaywrightTimeout:
                raise NavigationTimeout("document_commit") from None
            # Let the access gate handle login, restrictions and HTTP errors immediately.
            if response is not None and response.status >= 400:
                return response
            try:
                await page.wait_for_function(
                    """() => document.readyState !== 'loading' ||
                        !!document.querySelector('main a[href], #mw-content-text a[href], #content a[href], [role=main] a[href], a[href*="/pin/"], input[type="password"]')""",
                    polling=200, timeout=25000)
            except PlaywrightTimeout:
                raise NavigationTimeout("dom_or_content") from None
            return response

        result = await self.perform(platform, tab, open_page)
        return result if isinstance(result, WaitingForUser) else getattr(result, "status", None)
