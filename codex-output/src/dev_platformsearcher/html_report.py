"""Standalone snapshots and an auto-refreshing local view of the B14 journal."""
import asyncio
import base64
import sys
import time
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from .task_state import TaskState, WorkKey
from .workflow import Events
from .work_store import WorkStore

PUBLISH_MS = 1000
REFRESH_SECONDS = 1
REASONS = {"source_low_relevance":"候选相关性低，已停止探索","user_wait_timeout":"等待人工操作超时","model_limit":"模型请求额度已用完","budget":"浏览额度已用完","source_exhausted":"探索已结束","terminated":"用户已终止",
           "navigation_blocked":"浏览受阻 · 部分结果","access_restricted":"访问受限 · 部分结果","cancelled":"任务已取消","failed":"执行失败"}
STYLE = """
body{margin:auto;max-width:760px;padding:4vw;background:#f5f4ef;color:#183732;
font:16px/1.65 system-ui,sans-serif;overflow-wrap:anywhere}
header{border-top:5px solid #19785e;padding:1em 0}h1{font-size:1.8em}
article{background:white;padding:1.5em;margin:1em 0;border-radius:12px}
small,a{color:#12634f}aside{background:#fff4de;padding:.7em;color:#734213}
img{max-width:100%;max-height:460px;display:block;margin:auto}h2{font-size:1.2em}
"""


def link(source):
    try:
        url = urlsplit(source)
        if (url.scheme in ("http","https") and url.hostname and not url.username
                and not url.password and not any(ord(c)<32 for c in source)):
            return f'<a rel="noreferrer noopener" href="{escape(source)}">查看来源</a>'
    except ValueError:
        pass
    return "来源链接不可用"


def card(store, data):
    key = WorkKey(data["platform"],data["work_id"])
    cap = next(c for c in store.captures(key) if c.id==data["capture_id"])
    title = escape(str(cap.metadata.get("title") or key.work_id))
    image = ""
    for m in cap.media:
        if m.kind in ("image","cover","frame") and m.mime in ("image/png","image/jpeg","image/webp","image/gif"):
            try:
                with store.open_media(m.ref) as stream:
                    encoded = base64.b64encode(stream.read()).decode()
                image = f'<img alt="作品预览" src="data:{m.mime};base64,{encoded}">'
                break
            except OSError:
                continue
    note = data.get("evidence_note")
    hint = f'<aside>证据提示 · {escape(note)}</aside>' if note else ""
    return (f'<article>{image}<small>{escape(key.platform)} · {escape(key.work_id)}</small>'
            f'<h2>{title}</h2><p>{escape(data["reason"])}</p>{hint}{link(cap.source)}</article>')


class Report:
    def __init__(self, task: TaskState):
        self.store = WorkStore(task)
        self.journal = Events(task)
        self.last = None
        self.cards = {}

    def update(self):
        while True:
            rows = self.journal.read(self.last.sequence if self.last else 0)
            for e in rows:
                d = e.data
                if self.last and d["version"] != self.last.data["version"]:
                    self.cards.clear()
                if e.kind=="review" and d["review_version"]==d["version"]:
                    key = (d["platform"],d["work_id"])
                    if d["decision"]=="通过":
                        self.cards[key] = card(self.store,d)
                    else:
                        self.cards.pop(key,None)
                self.last = e
            if len(rows)<256:
                break

    def write(self, path, live=False):
        if not self.last:
            raise ValueError("尚无任务事件")
        data = self.last.data
        done = self.last.kind=="finished"
        state = REASONS.get(data.get("reason"),"已结束") if done else "收集中" if live else "阶段快照"
        refresh = f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">' if live and not done else ""
        feed = "".join(self.cards.values())
        if not feed:
            feed = "<p>"+("已审核作品均未入选" if data["reviewed"] else "暂无已审核作品")+"</p>"
        html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'">
{refresh}<title>作品集 · 版本 {data['version']}</title><style>{STYLE}</style></head>
<body><header><small>MEDIA PLATFORM SCOUT · 版本 {data['version']}</small>
<h1>入选作品 · {len(self.cards)}</h1>{state} · 已浏览 {data['used']} / {data['limit']} · 已审核 {data['reviewed']}
</header><main>{feed}</main></body></html>"""
        path = Path(path)
        path.parent.mkdir(parents=True,exist_ok=True)
        with NamedTemporaryFile(dir=path.parent,delete=False) as stream:
            tmp = Path(stream.name)
            try:
                stream.write(html.encode())
                stream.close()
                # Windows can briefly deny replacement while the UI reads live.html.
                for delay in (0.02, 0.05, 0.1, 0.2, 0.4, None):
                    try:
                        tmp.replace(path)
                        break
                    except PermissionError:
                        if sys.platform != "win32" or delay is None:
                            raise
                        time.sleep(delay)
            finally:
                tmp.unlink(missing_ok=True)
        return path


def export(task: TaskState, path: Path) -> Path:
    report = Report(task)
    report.update()
    return report.write(path)


async def publish(task: TaskState):
    """One writer. Readers can open live.html directly, without a local web server."""
    report = Report(task)
    path = task.directory/"live.html"
    current = None
    while True:
        await asyncio.to_thread(report.update)
        if current!=report.last:
            current = report.last
            await asyncio.to_thread(report.write,path,True)
            if current.kind=="finished":
                return await asyncio.to_thread(report.write,task.directory/"final.html")
        await asyncio.sleep(.1)
