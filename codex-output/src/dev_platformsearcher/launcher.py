"""MediaScout entry point. No automatic downloads, credentials or model calls."""
import argparse
from importlib.metadata import PackageNotFoundError, distribution
import tomllib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

from . import runtime


def components(backend):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        chromium = (Path(pw.chromium.executable_path) if sys.platform=="win32" and backend!="browser-use"
                    else runtime.directory("MPS_CHROMIUM_BIN", pw.chromium.executable_path))
    checks = {"display":runtime.desktop_available(),
              "chromium":chromium.is_file() and os.access(chromium,os.X_OK)}
    if backend != "browser-use":
        extension = runtime.extension()
        checks["ffmpeg-crop"] = shutil.which("ffmpeg") is not None
        binary = runtime.opencli()
        package = runtime.node_package(binary)/"package.json"
        if sys.platform=="win32" and binary.suffix.lower()!=".exe":
            binary = package.parent/"dist/src/main.js"
        node = shutil.which("node.exe" if sys.platform=="win32" else "node")
        checks["node"] = bool(node and tuple(map(int,subprocess.check_output(
            [node,"--version"],text=True,timeout=10).strip().lstrip("v").split("."))) >= (20,18,1))
        checks["opencli-2.2.0"] = (binary.is_file() and os.access(binary,os.X_OK) and package.is_file()
            and json.loads(package.read_text(encoding="utf-8-sig"))["version"]=="2.2.0")
        checks["bridge"] = all((extension/name).is_file() for name in ("manifest.json","dist/background.js"))
    if backend != "opencli":
        driver = runtime.driver()
        checks["browser-use-1.0.12"] = os.access(driver,os.X_OK) and subprocess.run(
            [str(driver),"-I","-B","-c","from importlib.metadata import version; print(version('browser-use'))"],
            capture_output=True,text=True,timeout=10).stdout.strip()=="1.0.12"
    return checks


def preflight(backend):
    from .config import load_config
    from .quota import Budget
    cfg = load_config()
    if not os.getenv("OPENAI_API_KEY") or not all(getattr(cfg.models,role).startswith("openai:")
            for role in ("orchestrator","collector","reviewer")):
        raise ValueError("请配置三角色 openai: 模型与 OPENAI_API_KEY")
    if backend:
        missing = [k for k,v in components(backend).items() if not v]
        if missing:
            raise ValueError("浏览器组件未就绪 " + ", ".join(missing))
    budget = Budget()
    used = budget.used()
    if budget.limit is not None and used >= budget.limit:
        raise ValueError("model_limit 模型请求额度已用完")
    return f"模型请求已用 {used}/{budget.limit if budget.limit is not None else '不限'} · LangSmith "+("开启" if cfg.langsmith.tracing else "关闭")


async def opencli_connection_check(profile_dir):
    from .browser_session import BrowserSession
    from .config import BrowserConfig
    from .opencli_executor import OpenCLIError, OpenCLIExecutor

    phase = "chromium_launch"
    try:
        async with BrowserSession(BrowserConfig(profile_dir,1),extension_dir=runtime.extension()) as session:
            phase = "bridge_bind"
            executor = OpenCLIExecutor(session,None,platform="doctor",landing="http://127.0.0.1",
                                       executable=runtime.opencli())
            await executor.check_connection()
    except OpenCLIError as exc:
        return False,getattr(exc,"connection_stage",None) or str(exc)
    except Exception as exc:
        return False,phase+":"+type(exc).__name__
    return True,"bound"


def doctor(args):
    skills = sorted(p.parent.name for p in runtime.skills().glob("*/SKILL.md") if p.is_file())
    checks = {"python":sys.version_info >= (3,12),
              "skills":set(skills)>=set("opencli-usage opencli-browser opencli-adapter-author opencli-autofix smart-search review".split())}
    for name,path in [("tasks",runtime.tasks()),("data",runtime.location("data"))]:
        while not path.exists():
            path = path.parent
        checks[name] = path.is_dir() and os.access(path,os.W_OK|os.X_OK)
        print(name,"free_MiB",shutil.disk_usage(path).free//2**20)
    try:
        with socket.socket() as s:
            runtime.exclusive_port(s)
            s.bind(("127.0.0.1",args.port))
        checks["port"] = True
    except PermissionError:
        print("port NOT_VERIFIED (bind denied)")
        if sys.platform=="win32":
            checks["port"] = False
    except OSError:
        checks["port"] = False
    if args.backend:
        browser_checks = components(args.backend)
        checks.update(browser_checks)
        if args.backend in ("opencli","hybrid"):
            required = ("display","chromium","bridge","node","opencli-2.2.0")
            if all(browser_checks[k] for k in required):
                import asyncio
                from tempfile import TemporaryDirectory
                with TemporaryDirectory(prefix="mediascout-doctor-",ignore_cleanup_errors=True) as directory:
                    ok,stage = asyncio.run(opencli_connection_check(Path(directory)/"profile"))
                print("opencli-connection-stage",stage)
                checks["opencli-connection"] = ok
            else:
                print("opencli-connection-stage prerequisites")
                checks["opencli-connection"] = False
    try:
        dist = distribution("dev-platformsearcher")
        installed = dist.version
        metadata_root = Path(dist.locate_file("")).resolve()
    except PackageNotFoundError:
        installed, metadata_root = "未安装", None
    if runtime.DEV:
        project = runtime.PACKAGE.parent.parent/"pyproject.toml"
        declared = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    else:
        marker = runtime.BUNDLE/"VERSION"
        declared = marker.read_text().strip() if marker.is_file() else "缺少发行标记"
    print("MediaScout", installed, "·", "开发模式" if runtime.DEV else "发行模式",
          "· 声明版本", declared, "· skills", len(skills))
    print("解释器", sys.executable)
    print("安装目录", metadata_root or "未安装")
    print("加载目录", runtime.PACKAGE)
    checks["version"] = installed == declared
    if not checks["version"]:
        print("警告：安装元数据与当前代码版本不一致。开发环境请执行 uv sync --locked，发行环境请核对安装目录和 PATH。")
    if not runtime.DEV:
        checks["location"] = (metadata_root == runtime.PACKAGE.parent and
                              runtime.PACKAGE.is_relative_to(Path(sys.prefix).resolve()))
        if not checks["location"]:
            print("警告：加载目录与当前解释器的安装目录不匹配。")
    for name,ok in checks.items():
        print(name,"OK" if ok else "FAIL")
    return int(not all(checks.values()))


def main(argv=None):
    if sys.platform=="win32":
        for output in (sys.stdout, sys.stderr):
            if hasattr(output,"reconfigure"):
                output.reconfigure(encoding="utf-8",errors="backslashreplace")
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="mediascout")
    sub = parser.add_subparsers(dest="cmd",required=True)
    for cmd in ("doctor","demo","history","diagnose","web","cli"):
        p = sub.add_parser(cmd)
        if cmd in ("doctor","demo"):
            p.add_argument("--port",type=int,default=8765)
        if cmd=="doctor":
            p.add_argument("--backend",choices=("opencli","browser-use","hybrid"))
        if cmd=="diagnose":
            p.add_argument("--task")
        if cmd in ("history","diagnose"):
            p.add_argument("--root",type=Path)
    try:
        if argv[:1] != ["demo"]:
            runtime.configure()
        if argv[:1] in (["web"],["cli"]):
            if argv[0]=="cli":
                from .cli import main as dispatch
            else:
                from .web_frontend import main as dispatch
            return dispatch(argv[1:],packaged=True)
        args = parser.parse_args(argv)
        if args.cmd=="diagnose":
            from .diagnostics import last_failure
            return last_failure(args.root or runtime.tasks(),args.task)
        if args.cmd=="history":
            roots = [args.root.absolute()] if args.root else [runtime.tasks(),runtime.location("data")/"demo"]
            for root in roots:
                for page in sorted(root.glob("*/final.html")):
                    if page.is_file() and not page.is_symlink() and not page.parent.is_symlink():
                        print(page.as_uri())
            return 0
        if not 1<=args.port<=65535:
            parser.error("端口应为 1–65535")
        if args.cmd=="demo":
            from . import demo,web_frontend
            web_frontend.serve(demo.console(),args.port)
            return 0
        return doctor(args)
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__=="__main__":
    sys.exit(main())
