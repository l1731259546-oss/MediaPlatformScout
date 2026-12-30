"""Two local cup illustrations, a scripted chat transport and two manual stops."""
from contextlib import asynccontextmanager
import asyncio
import faulthandler
import json
import queue
import threading
import os
import struct
import sys
import zlib

from . import runtime

BLUE = "只保留蓝色茶杯"
RED = "只保留红色茶杯"


def picture(red):
    def chunk(name, data):
        return struct.pack(">I",len(data))+name+data+struct.pack(">I",zlib.crc32(name+data))
    def pixel(x,y):
        cup = 30 <= y < 90 and abs(x-55) <= 35-(y-30)//6
        handle = 11**2 <= (x-88)**2+(y-55)**2 <= 19**2
        if cup or handle or (95<=y<=99 and 14<=x<=98):
            return bytes((202,51,49) if red else (43,95,192))
        return bytes((248,245,236))
    rows = b"".join(b"\0"+b"".join(pixel(x,y) for x in range(128)) for y in range(120))
    return (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",128,120,8,2,0,0,0))
            +chunk(b"IDAT",zlib.compress(rows))+chunk(b"IEND",b""))


def respond(req):
    import httpx2
    part = json.loads(req.content)["messages"][-1]["content"]
    text = part if isinstance(part,str) else part[0]["text"]
    red = "红色" in text.partition("材料：")[0]
    if "材料：" in text:
        title = json.loads(text.split("材料：",1)[1])["title"]
        data = dict(decision="通过" if ("红色" in title)==red else "不通过",
                    reason="根据标题："+title,evidence_note="")
    elif "仅规划本次采集" in text:
        data = dict(platforms=["demo"],queries=["红色茶杯" if red else "蓝色茶杯"],
                    exclude=[],fields=[],media=["image"],full_video=False,skill=None)
    else:
        data = dict(indices=list(map(int,json.loads(text.splitlines()[-1]))))
    return httpx2.Response(200,request=req,json=dict(id="chatcmpl-demo",object="chat.completion",
        model="qwen3.6-flash",created=1721234567,choices=[dict(index=0,finish_reason="stop",
        message=dict(role="assistant",content=json.dumps(data,ensure_ascii=False)))],
        usage=dict(prompt_tokens=0,completion_tokens=0,total_tokens=0)))


def setup():
    def offline(event,args):
        if event in ("socket.connect","socket.getaddrinfo","socket.sendto") or (
                event=="open" and os.path.basename(str(args[0]))==".env"):
            raise PermissionError("offline demo")
    sys.addaudithook(offline)
    for name in list(os.environ):
        if name.startswith(("MPS_","OPENAI_","LANGCHAIN_","LANGSMITH_")) and name!="MPS_HOME":
            del os.environ[name]
    os.environ.update(OPENAI_API_KEY="offline",OPENAI_BASE_URL="https://demo.invalid/v1",
                      LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false",PYTHON_DOTENV_DISABLED="1")
    for role in ("ORCHESTRATOR","COLLECTOR","REVIEWER"):
        os.environ[f"MPS_{role}_MODEL"]="openai:qwen3.6-flash"
    from . import quota
    quota.demo_handler = respond


@asynccontextmanager
async def source(service,cfg):
    from .collection import Listing
    from .task_state import WorkKey
    from .work_store import MediaInput
    from .workflow import WaitingForUser
    def item(i,title):
        return [Listing(WorkKey("demo",str(i)),title,f"https://example.invalid/{i}",
                        metadata=dict(title=title),media=(MediaInput("image","image/png",picture(i==2)),))]
    rows = iter([item(1,"蓝色茶杯"),WaitingForUser("请调整预算和需求后继续"),
                 item(2,"红色茶杯"),WaitingForUser("再次确认")])
    async def fetch(direction):
        return next(rows,None)
    yield fetch


def console():
    from .web_frontend import Console
    app = Console(runtime.location("data")/"demo",["--platform","demo"],
                  (sys.executable,"-B","-u","-X","utf8","-m","dev_platformsearcher.demo"))
    app.notice = ("离线演示 · 模拟响应，无模型调用或追踪。仅支持蓝色或红色茶杯。"
                  "看到蓝杯后点预算 +1，导出阶段页，改需求为「只保留红色茶杯」，复审后检查并继续，看到红杯后终止。")
    app.startup_timeout = 120
    app.prefill = BLUE
    return app


class DemoStream:
    """The web server already isolates this process. No nested spawn or named pipe."""
    def __init__(self):
        self.commands = queue.SimpleQueue()
        self.stage = "启动演示进程"
        self.current = None

    def read_commands(self):
        # A separate descriptor avoids blocking Python shutdown on stdin's buffer.
        try:
            with open(os.dup(sys.stdin.fileno()), "r", encoding="utf-8") as stream:
                for seq, line in enumerate(stream, 1):
                    self.commands.put((seq, line))
        finally:
            self.commands.put(None)

    def poll(self, timeout):
        try:
            self.current = self.commands.get(timeout=timeout)
            return True
        except queue.Empty:
            return False

    def recv(self):
        if self.current is None:
            raise EOFError
        return self.current

    def send(self, row):
        if row["kind"] == "started":
            faulthandler.cancel_dump_traceback_later()
        print(json.dumps(row, ensure_ascii=True), flush=True)

    def progress(self, stage):
        self.stage = stage
        self.send(dict(kind="startup", stage=stage))


def run_worker(args):
    from .cli import serve, service_loop
    stream = DemoStream()
    try:
        stream.progress("初始化事件循环")
        if sys.stderr is not None:
            faulthandler.dump_traceback_later(45, file=sys.stderr)
        threading.Thread(target=stream.read_commands, daemon=True).start()
        # Windows creates the loop's wakeup socket pair before the network guard.
        with asyncio.Runner(loop_factory=service_loop) as runner:
            runner.run(serve(args, stream, setup, progress=stream.progress))
        return 0
    except Exception as exc:
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        stream.send(dict(kind="error", error=f"{stream.stage} · {type(exc).__name__}"))
        return 1
    finally:
        faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    from .cli import main
    sys.exit(main(source_factory=source, local_worker=run_worker))
