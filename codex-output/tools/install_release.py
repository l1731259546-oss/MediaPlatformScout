"""Install a trusted MediaScout release or verify it using its own interpreter."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


def main(stack):
    parser = argparse.ArgumentParser(description="MediaScout 安装与零模型验装")
    parser.add_argument("target", type=Path, help="独立发行虚拟环境目录")
    parser.add_argument("--verify", action="store_true", help="仅验装已有环境，不安装、不下载")
    parser.add_argument("--port", type=int, default=8765, help="doctor 检查的工作台端口")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口应为 1–65535")
    target = args.target.expanduser().resolve()
    windows = sys.platform == "win32"
    python = target/("Scripts/python.exe" if windows else "bin/python")
    if not (ROOT/"manifest.json").is_file():
        parser.error("请从完整发行目录运行 dist/install_release.py")
    manifest = json.loads((ROOT/"manifest.json").read_text(encoding="utf-8-sig"))
    for name, expected in manifest["sha256"].items():
        path = ROOT/name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            sys.exit("发布文件缺失或摘要不符 " + name)
    version = manifest["version"]
    wheel = ROOT/f"dev_platformsearcher-{version}-py3-none-any.whl"
    env = os.environ.copy()
    for key in ("VIRTUAL_ENV","PYTHONPATH","PYTHONHOME","PYTHONOPTIMIZE","UV_PROJECT_ENVIRONMENT"):
        env.pop(key,None)
    if not args.verify:
        if target.exists():
            parser.error("安装需要新目录。验装已有环境请加 --verify")
        subprocess.run(["uv","sync","--frozen","--no-install-project","--no-dev","--python","3.12"],
                       check=True,cwd=ROOT,env=dict(env,UV_PROJECT_ENVIRONMENT=str(target)))
        subprocess.run(["uv","pip","install","--python",str(python),"--no-deps",str(wheel)],
                       check=True,cwd=ROOT,env=env)
        subprocess.run(["uv","pip","check","--python",str(python)],check=True,cwd=ROOT,env=env)
    if not (target/"pyvenv.cfg").is_file() or not python.is_file():
        parser.error("请指定已安装 MediaScout 的发行虚拟环境目录")
    if args.verify:
        env = {k:v for k,v in env.items() if not k.startswith(
            ("MPS_", "LANGCHAIN_", "LANGSMITH_", "OPENAI_"))}
        temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="mediascout-check-"))
        env["MPS_HOME"] = str(Path(temp)/"user")
        env.update(LANGSMITH_TRACING="false",LANGCHAIN_TRACING_V2="false",PYTHON_DOTENV_DISABLED="1")
    def run(*argv, cwd=ROOT):
        subprocess.run([str(python),"-IB","-X","utf8",*argv],cwd=cwd,env=env,check=True)

    run("-m","dev_platformsearcher.launcher","doctor","--port",str(args.port))
    # Check exact payload, including same-version rebuilds and editable installs.
    run("-c", """
import hashlib, json, sys
from pathlib import Path
from dev_platformsearcher import runtime
data = json.loads(Path("manifest.json").read_text(encoding="utf-8-sig"))
if runtime.DEV or not runtime.PACKAGE.is_relative_to(Path(sys.prefix).resolve()):
    sys.exit("请指定独立发行环境，不能使用源码环境")
for name, digest in data["resources"].items():
    path = runtime.PACKAGE.parent/name
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
        sys.exit("安装内容与本次发行不符 " + name)
""")
    if args.verify:
        run(str(ROOT/"package_check.py"),cwd=temp)
        run(str(ROOT/"web_frontend.py"),"--installed-demo",cwd=temp)
        print("PASS 零模型验装",version)
    else:
        print("安装完成",version,target/("Scripts/mediascout.exe" if windows else "bin/mediascout"))


if __name__=="__main__":
    try:
        with ExitStack() as stack:
            main(stack)
    except subprocess.CalledProcessError as error:
        sys.exit(f"步骤失败（退出码 {error.returncode}），请检查上方输出。")
    except FileNotFoundError as error:
        sys.exit(f"缺少命令或文件 {error.filename}")
