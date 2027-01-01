"""Offline proxy, navigation and access-gate checks."""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE/"src"))
from dev_platformsearcher.browser_proxy import BrowserProxy
from dev_platformsearcher.browser_session import (
    AccessRestricted, BrowserSession, NavigationTimeout, PROXY_USER_AGENT, WaitingForUser,
)
from dev_platformsearcher.config import BrowserConfig

TEST_PROXY = "http://sample%40name:demo%3Apass%2B@upstream.invalid:3128"
AUTH = b"Proxy-Authorization: Basic "+base64.b64encode(b"sample@name:demo:pass+")


class Writer:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.changed = asyncio.Event()

    def write(self, chunk):
        self.data.extend(chunk)
        self.changed.set()

    async def drain(self):
        pass

    def close(self):
        self.closed = True


async def exchange(proxy, first, payload):
    client, remote = asyncio.StreamReader(), asyncio.StreamReader()
    downstream, upstream = Writer(), Writer()
    connect = AsyncMock(return_value=(remote,upstream))
    with patch("asyncio.open_connection",connect):
        client.feed_data(first+b"\r\nHost: example.invalid\r\npRoXy-AuThOrIzAtIoN: stale\r\n\r\n"+payload)
        job = asyncio.create_task(proxy._forward(client,downstream))
        async with asyncio.timeout(3):
            await upstream.changed.wait()
            remote.feed_data(b"HTTP/1.1 200 OK\r\n\r\nreply")
            await downstream.changed.wait()
            remote.feed_eof()
            await job
    connect.assert_awaited_once_with("upstream.invalid",3128,ssl=None)
    header, body = upstream.data.split(b"\r\n\r\n",1)
    assert header.count(AUTH)==1 and b"stale" not in header and header.startswith(first)
    assert body==payload and downstream.data==b"HTTP/1.1 200 OK\r\n\r\nreply"
    assert upstream.closed and downstream.closed


async def navigation(folder):
    from playwright.async_api import TimeoutError as PlaywrightTimeout
    session = BrowserSession(BrowserConfig(folder,2))
    session._context = Mock()
    page = Mock()
    page.is_closed.return_value = False
    page.title = AsyncMock(return_value="fixture")
    page.locator.return_value.count = AsyncMock(return_value=0)
    page.goto = AsyncMock(return_value=SimpleNamespace(status=200))
    page.wait_for_function = AsyncMock()
    session._pages["feed"] = page
    url = "https://example.invalid/search"
    assert await session.navigate("test","feed",url)==200
    page.goto.assert_awaited_once_with(url,wait_until="commit",timeout=45000)
    # A generic iframe URL may contain "challenge" without presenting a challenge.
    def count(selector):
        return SimpleNamespace(count=AsyncMock(return_value=int('src*="challenge"' in selector)))
    page.locator.side_effect = count
    assert await session.navigate("test","feed",url)==200
    page.locator.side_effect = None
    page.locator.side_effect = lambda selector: SimpleNamespace(
        count=AsyncMock(return_value=int('password' in selector)))
    assert await session.navigate("test","feed",url)==200
    page.locator.side_effect = None
    page.wait_for_function.assert_awaited()
    session._proxy = Mock()
    assert await session.navigate("test","feed",url)==200
    page.goto.assert_awaited_with(url,wait_until="commit",timeout=45000)
    assert "document.readyState" in page.wait_for_function.await_args.args[0]
    for method,phase in [(page.goto,"document_commit"),(page.wait_for_function,"document_readiness")]:
        method.side_effect = PlaywrightTimeout("synthetic")
        try:
            await session.navigate("test","feed",url)
        except NavigationTimeout as exc:
            assert str(exc)==phase
        else:
            raise AssertionError("timeout ignored")
        method.side_effect = None
    from playwright.async_api import Error
    from dev_platformsearcher.browser_session import NavigationTLSFailure
    page.goto.side_effect = Error("net::ERR_CERT_AUTHORITY_INVALID")
    try:
        await session.navigate("test","feed",url)
    except NavigationTLSFailure:
        pass
    else:
        raise AssertionError("TLS failure ignored")
    page.goto.side_effect = None
    page.goto.return_value.status = 202
    assert await session.navigate("test","feed",url)==202
    page.wait_for_function.reset_mock()
    page.goto.return_value.status = 401
    notice = await session.navigate("test","feed",url)
    assert isinstance(notice,WaitingForUser) and "http_401" in notice.reason
    assert await session.resume() is None
    for status in (403,429,451):
        page.goto.return_value.status = status
        platform = f"test-{status}"
        try:
            await session.navigate(platform,"feed",url)
        except AccessRestricted as exc:
            assert f"http_{status}" in str(exc)
        else:
            raise AssertionError("restriction ignored")
        visits = page.goto.await_count
        try:
            await session.navigate(platform,"feed",url)
        except AccessRestricted:
            assert page.goto.await_count == visits
        else:
            raise AssertionError("restricted target revisited")
    page.wait_for_function.assert_not_awaited()
    print("PASS direct DOM, proxy commit/content, phase timeouts, login and restriction")


async def offline(folder):
    import c01
    sys.addaudithook(c01.guard)
    with patch.dict(os.environ,{"MPS_PROXY_CA_FILE":"test-ca.pem"},clear=True), patch(
            "ssl.create_default_context") as factory:
        BrowserProxy("proxy.invalid",80,False,b"")
        factory.assert_not_called()
        BrowserProxy("proxy.invalid",443,True,b"")
        factory.return_value.load_verify_locations.assert_called_once_with(cafile="test-ca.pem")
        print("PASS custom CA only for TLS upstream")
    with patch.dict(os.environ,{"https_proxy":TEST_PROXY},clear=True):
        proxy = BrowserProxy.from_env()
        await exchange(proxy,b"CONNECT example.invalid:443 HTTP/1.1",b"\x16\x03opaque-tunnel")
        await exchange(proxy,b"POST http://example.invalid/ HTTP/1.1\r\nContent-Length: 4",b"body")
        print("PASS CONNECT and HTTP Basic replacement, percent decoding, bidirectional relay")
    with patch.dict(os.environ,{"HTTPS_PROXY":"http://sample:synthetic@proxy.invalid:bad"},clear=True):
        try:
            BrowserProxy.from_env()
        except ValueError as exc:
            assert "synthetic" not in str(exc)
        else:
            raise AssertionError("malformed proxy accepted")
    for env,enabled,fail in [
        ({},False,False), ({"https_proxy":"http://proxy.invalid:8080"},False,False),
        ({"HTTPS_PROXY":TEST_PROXY},True,False), ({"https_proxy":TEST_PROXY},True,False), ({"https_proxy":TEST_PROXY},True,True),
    ]:
        server = Mock(sockets=[Mock(getsockname=lambda:("127.0.0.1",45678))],wait_closed=AsyncMock())
        listen = AsyncMock(return_value=server)
        context = Mock(pages=[Mock()],close=AsyncMock())
        launch = AsyncMock(return_value=context,side_effect=RuntimeError("launch") if fail else None)
        driver = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch),stop=AsyncMock())
        playwright = SimpleNamespace(start=AsyncMock(return_value=driver))
        api = SimpleNamespace(async_playwright=lambda:playwright)
        with (patch.dict(os.environ,env,clear=True), patch("asyncio.start_server",listen),
              patch.dict(sys.modules,{"playwright.async_api":api})):
            session = BrowserSession(BrowserConfig(folder,2))
            try:
                async with session:
                    assert not fail
                    assert ("Chromium 校验证书" in session.proxy_status) == enabled
                    context.new_cdp_session.assert_not_called()
                    if enabled:
                        accept,host,port = listen.await_args.args
                        assert (host,port)==("127.0.0.1",0)
                        writers = [Writer(),Writer()]
                        accept(asyncio.StreamReader(),writers[0])
                        await asyncio.sleep(0)
                        accept(asyncio.StreamReader(),writers[1])
                    else:
                        assert session._proxy is None
            except RuntimeError as exc:
                assert fail and str(exc)=="launch"
            opts = launch.await_args.kwargs
            assert not {"https_proxy","HTTPS_PROXY"} & opts["env"].keys()
            assert "demo" not in str(opts) and "upstream.invalid" not in str(opts)
            if enabled:
                assert opts["proxy"]["server"]=="http://127.0.0.1:45678"
                assert set(opts["proxy"]["bypass"].split(","))=={"127.0.0.1","localhost","[::1]"}
                assert opts["user_agent"]==PROXY_USER_AGENT and "ignore_https_errors" not in opts
                server.close.assert_called_once()
                server.wait_closed.assert_awaited_once()
                if not fail:
                    assert all(w.closed for w in writers)
            else:
                assert not {"proxy","user_agent","ignore_https_errors"} & opts.keys()
                listen.assert_not_called()
            assert session._proxy is None
            driver.stop.assert_awaited_once()
    await navigation(folder)
    assert not c01.BLOCKED
    print("PASS no proxy, unauthenticated, upper/lower env, UA, TLS, redaction, shutdown, launch failure")
    print("OFFLINE PASS model=0 langsmith=0")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    args=parser.parse_args()
    os.environ.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false")
    root=CODE.parent/".scratch/tmp/browser-proxy"
    root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        asyncio.run(offline(Path(tmp)))
