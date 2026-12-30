"""Session-owned loopback forwarder for a Basic-authenticated upstream proxy."""
import asyncio
import base64
from contextlib import suppress
import os
import ssl
from urllib.parse import unquote, urlsplit


def _headers(block: bytes, auth: bytes) -> bytes:
    """Authenticate the proxy request only. Never rewrite bytes inside CONNECT."""
    first, *fields = block[:-4].split(b"\r\n")
    method, target, version = first.split(b" ")
    if version not in (b"HTTP/1.0", b"HTTP/1.1") or not target:
        raise ValueError
    tunnel = method == b"CONNECT"
    if not tunnel and not target.lower().startswith(b"http://"):
        raise ValueError
    result = [first]
    for line in fields:
        key, colon, _ = line.partition(b":")
        if not colon or not key or key.strip() != key or b"\n" in line or b"\r" in line:
            raise ValueError
        if key.lower() not in (b"proxy-authorization", b"proxy-connection", b"connection"):
            result.append(line)
    result.append(b"Proxy-Authorization: Basic " + auth)
    if not tunnel:
        # One plain HTTP request per connection, including requests with a body.
        result.extend([b"Connection: close", b"Proxy-Connection: close"])
    return b"\r\n".join(result) + b"\r\n\r\n"


async def _copy(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


class BrowserProxy:
    def __init__(self, host, port, tls, auth):
        self._host = host
        self._port = port
        self._tls = ssl.create_default_context() if tls else None
        if tls and os.getenv("MPS_PROXY_CA_FILE"):
            self._tls.load_verify_locations(cafile=os.environ["MPS_PROXY_CA_FILE"])
        self._auth = auth
        self._clients = {}
        self._server = None

    @classmethod
    def from_env(cls):
        raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
        if not raw or "@" not in raw:
            return None
        try:
            url = urlsplit(raw)
            if url.username is None or url.password is None:
                return None
            if url.scheme not in ("http","https") or not url.hostname or url.port == 0:
                raise ValueError
            user = unquote(url.username,errors="strict")
            password = unquote(url.password,errors="strict")
            if ":" in user:
                raise ValueError
            tls = url.scheme=="https"
            auth = base64.b64encode(f"{user}:{password}".encode())
            return cls(url.hostname, url.port or (443 if tls else 80), tls, auth)
        except ValueError:
            raise ValueError("认证代理配置无效，请检查协议、地址和端口") from None

    async def start(self):
        self._server = await asyncio.start_server(self._accept,"127.0.0.1",0)
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    def _accept(self, reader, writer):
        if self._server is None:
            writer.close()
            return
        task = asyncio.create_task(self._forward(reader,writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def _forward(self, reader, writer):
        upstream = None
        pumps = []
        try:
            async with asyncio.timeout(30):
                block = await reader.readuntil(b"\r\n\r\n")
                request = _headers(block,self._auth)
                response, upstream = await asyncio.open_connection(self._host,self._port,ssl=self._tls)
                upstream.write(request)
                await upstream.drain()
            pumps = [asyncio.create_task(_copy(reader,upstream)),
                     asyncio.create_task(_copy(response,writer))]
            await asyncio.wait(pumps,return_when=asyncio.FIRST_COMPLETED)
        except (OSError, ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            if not pumps:
                with suppress(OSError):
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        finally:
            for task in pumps:
                task.cancel()
            writer.close()
            if upstream:
                upstream.close()
            await asyncio.gather(*pumps,return_exceptions=True)

    async def close(self):
        server, self._server = self._server, None
        if server:
            server.close()
            clients = list(self._clients)
            for task in clients:
                self._clients[task].close()  # also covers cancellation before the coroutine starts
                task.cancel()
            await asyncio.gather(*clients,return_exceptions=True)
            await server.wait_closed()
