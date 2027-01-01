"""Zero-model regression. Windows uses native pipes, profile locks and sockets."""
import argparse
import asyncio
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dev_platformsearcher import browser_session, cli, config, runtime, web_frontend
from dev_platformsearcher.task_state import TaskState

WIN = sys.platform == "win32"
BASE = Path(__file__).resolve().parents[2]/".scratch/tmp"


def settings(root):
    package = root/"src/dev_platformsearcher"
    package.mkdir(parents=True)
    env = root/".env"
    env.write_text("export MPS_BROWSER_PROFILE=guest\nMPS_MODEL_LIMIT=3\n"
                   'MPS_TOOLS_DIR="C:\\目录 A\\tools" # 示例\n'
                   "OPENAI_API_KEY='dummy#only'\nPATH=ignored\n",encoding="utf-8-sig")
    with patch.object(runtime,"PACKAGE",package), patch.object(runtime,"DEV",True), patch.dict(
            os.environ, {"MPS_HOME":str(root),"MPS_MODEL_LIMIT":"4"},clear=True):
        runtime.configure()
        assert os.environ["MPS_MODEL_LIMIT"]=="4" and os.environ["OPENAI_API_KEY"]=="dummy#only"
        assert os.environ["MPS_TOOLS_DIR"]==r"C:\目录 A\tools" and "PATH" not in os.environ
        assert config._browser(os.environ).profile_dir==root/"profiles/guest"
        for name in ("NUL","con","lPt1",".."):
            try:
                config._browser({"MPS_BROWSER_PROFILE":name})
            except ValueError:
                continue
            raise AssertionError(name)
    print("PASS source .env BOM, quoted paths, priority, profile names")


def compatibility(root):
    with patch.object(sys,"platform","win32"), patch.dict(os.environ,
            {"MPS_TOOLS_DIR":str(root),"SYSTEMROOT":"Windows","OPENAI_API_KEY":"dummy"},clear=True):
        with patch.object(runtime,"windows_desktop",return_value=True):
            assert runtime.desktop_available()
        with patch.object(runtime,"windows_desktop",return_value=False):
            assert not runtime.desktop_available()
        assert runtime.driver()==root/"browser-use/.venv/Scripts/python.exe"
        assert runtime.opencli()==root/"node_modules/.bin/opencli.cmd"
        js = root/"node_modules/@jackwener/opencli/dist/src/main.js"
        js.parent.mkdir(parents=True)
        js.touch()
        with patch("shutil.which",return_value="node.exe"):
            assert runtime.opencli_command(runtime.opencli())==["node.exe",str(js)]
        assert runtime.child_system_env()=={"SYSTEMROOT":"Windows"}
        with patch.object(asyncio,"ProactorEventLoop",create=True) as proactor:
            assert cli.service_loop() is proactor.return_value
        with patch.object(socket,"SO_EXCLUSIVEADDRUSE",123,create=True):
            sock = Mock()
            runtime.exclusive_port(sock)
            sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET,123,1)
    print("PASS desktop selection, tools, node argv, env isolation, Proactor, exclusive bind")


def files(root):
    from dev_platformsearcher.html_report import Report
    task = TaskState.create(root,"蓝色茶杯",2)
    assert TaskState.open(root,task.task_id).progress().requirement.text=="蓝色茶杯"
    report = Report(task)
    report.last = SimpleNamespace(kind="finished",data=dict(version=1,reviewed=0,used=0,limit=2))
    target = task.directory/"live.html"
    target.write_text("old")
    real = Path.replace
    calls = []
    def replace(path,dest):
        calls.append(1)
        if len(calls)<3:
            raise PermissionError
        return real(path,dest)
    with patch.object(sys,"platform","win32"), patch.object(Path,"replace",replace):
        report.write(target)
    assert len(calls)==3 and "作品集" in target.read_text(encoding="utf-8")
    profile = browser_session._profile(root/"profile")
    if WIN:
        with browser_session._lock_windows_profile(profile):
            try:
                with browser_session._lock_windows_profile(profile):
                    raise AssertionError("concurrent profile")
            except RuntimeError:
                pass
        browser_session._lock_windows_profile(profile).close()
    else:
        fake = Mock()
        with patch.dict(sys.modules,msvcrt=fake):
            browser_session._lock_windows_profile(profile).close()
            fake.locking.assert_called_once()
            fake.locking.side_effect = PermissionError
            try:
                browser_session._lock_windows_profile(profile)
            except RuntimeError:
                pass
            else:
                raise AssertionError("lock refusal")
    print("PASS SQLite, short sharing violation, profile locking", "native" if WIN else "simulated")


def unlimited_budget(root):
    from dev_platformsearcher.quota import Budget
    with patch.dict(os.environ,{"MPS_HOME":str(root),"MPS_MODEL_LIMIT":"unlimited",
                                "MPS_BUDGET_ID":"windows-unlimited"}):
        meter = Budget()
        assert meter.limit is None
        for _ in range(3):
            meter.reserve("collector")
        assert Budget().used() == 3
        with patch.dict(os.environ,{"MPS_MODEL_LIMIT":"100"}):
            try:
                Budget()
            except ValueError:
                pass
            else:
                raise AssertionError("existing budget changed")
    print("PASS unlimited budget preserves accounting and batch policy")


async def echo():
    proc = await asyncio.create_subprocess_exec(sys.executable,"-I","-X","utf8","-c",
        "import sys;print(sys.stdin.readline().strip())",stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE)
    output,_ = await asyncio.wait_for(proc.communicate("中文 & #\n".encode()),10)
    assert output.decode().strip()=="中文 & #" and proc.returncode==0
    print("PASS async child UTF-8",type(asyncio.get_running_loop()).__name__)


async def local_browser(root, backend):
    """Optional headed smoke against a synthetic loopback page, never a public site."""
    from dev_platformsearcher import browser_use_executor, opencli_executor
    from dev_platformsearcher.work_store import WorkStore

    async def page(reader,writer):
        try:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"),5)
            body = '<meta charset="utf-8"><main><a href="/work">蓝色茶杯</a></main>'.encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                         b"Connection: close\r\nContent-Length: "+str(len(body)).encode()+b"\r\n\r\n"+body)
            await writer.drain()
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    task = TaskState.create(root,"浏览器接管",1)
    use = backend=="browser-use"
    async with await asyncio.start_server(page,"127.0.0.1",0) as server:
        origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        cfg = config.BrowserConfig(root/"browser-profile",2)
        async with browser_session.BrowserSession(cfg,expose_cdp=use,
                extension_dir=None if use else runtime.extension()) as session:
            args = (session,WorkStore(task))
            url = origin+"list?test=1&other=2"
            if use:
                async with browser_use_executor.BrowserUseExecutor(
                        *args, platform="fixture",landing=origin) as executor:
                    result = await executor.feed(url)
            else:
                executor = opencli_executor.OpenCLIExecutor(*args,platform="fixture",landing=origin,
                    executable=runtime.opencli(),session_navigation=True)
                result = await executor.feed(url)
            assert not isinstance(result,browser_session.WaitingForUser)
            async def inspect(tab):
                return tab.url,await tab.locator("main a").inner_text(timeout=5000)
            assert await session.perform("fixture","feed",inspect)==(url,"蓝色茶杯")
            assert executor.operations and all(not op.error for op in executor.operations)
    print("PASS local Chromium",backend,"snapshot and cleanup")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser",choices=["opencli","browser-use"])
    options = parser.parse_args()
    BASE.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BASE,prefix="Windows 中文 # ") as folder:
        root=Path(folder)
        settings(root)
        compatibility(root)
        files(root)
        unlimited_budget(root)
        if options.browser:
            runtime.configure()
            with patch.dict(os.environ,{"MPS_HOME":str(root),"LANGSMITH_TRACING":"false",
                    "LANGCHAIN_TRACING_V2":"false","HTTPS_PROXY":"","https_proxy":""}):
                with asyncio.Runner(loop_factory=cli.service_loop) as runner:
                    runner.run(local_browser(root,options.browser))
    with asyncio.Runner(loop_factory=cli.service_loop) as runner:
        runner.run(echo())
    if WIN:
        assert runtime.windows_desktop(),"请在 Windows 交互桌面复测"
        with web_frontend.LocalHTTPServer(("127.0.0.1",0),web_frontend.Handler) as server:
            with socket.socket() as other:
                try:
                    other.bind(server.server_address)
                except OSError:
                    pass
                else:
                    raise AssertionError("duplicate bind")
        print("PASS native desktop and port exclusion")
    print("PASS",sys.platform,"model=0 trace=0")
