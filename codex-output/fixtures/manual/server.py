"""Local manual acceptance fixture. No accounts, persistence or external requests."""
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SITE = Path(__file__).resolve().parents[1] / "browser-pilot/site/a"
HOST = "127.0.0.1"
PORT = 8766
COOKIE = "scout_demo"
ASSETS = {
    name: mime
    for ext, mime in (("html", "text/html; charset=utf-8"), ("png", "image/png"),
                      ("webm", "video/webm"), ("vtt", "text/vtt; charset=utf-8"))
    for name in (f"{key}.{ext}" for key in ("a01","a02","a03","a04","a04-2","a22"))
    if (SITE / name).is_file()
}


def listing(keys, following=None):
    links = "".join(f'<a data-work-id="{key}" href="/a/{key}.html">{key} 构成系列</a> '
                    for key in keys)
    more = f'<a rel="next" href="{following}">下一页</a>' if following else ""
    return f"<main>{links}</main>{more}"


class Handler(BaseHTTPRequestHandler):
    def reply(self, data, mime="text/html; charset=utf-8", status=200, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def page(self, title, body):
        self.reply(f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
                   f'<h1>{title}</h1>{body}'.encode())

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            return self.page("本机模拟站", "仅供本机测试，无需真实账户")
        if path == "/complete":
            return self.reply(b"", status=303, headers=(
                ("Set-Cookie", f"{COOKIE}=ok; Max-Age=7200; Path=/; HttpOnly; SameSite=Strict"),
                ("Location", "/list")))
        if path == "/list":
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            if not cookie or cookie.value != "ok":
                return self.page("请登录", '<a href="/complete">模拟登录完成</a>')
            return self.page("作品列表", listing(["a01"], "/second"))
        if path == "/second":
            return self.page("第二页", listing(["a04"]))
        if path == "/start":
            return self.page("接管测试", listing(["a02", "a04"], "/list"))
        if path == "/restricted":
            return self.page("限制测试", listing(["a01"], "/blocked"))
        if path == "/blocked":
            return self.page("访问受限", listing(["a22"], "/unexpected"))
        if path == "/mixed":
            return self.page("混合媒体", listing(["a01","a04","a03","a22"]))
        name = path.removeprefix("/a/")
        if path.startswith("/a/") and name in ASSETS:
            return self.reply((SITE / name).read_bytes(), ASSETS[name])
        self.reply(b"Not found", status=404)


def main():
    with ThreadingHTTPServer((HOST, PORT), Handler) as server:
        print(f"http://{HOST}:{PORT}/list  Ctrl+C to stop", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
