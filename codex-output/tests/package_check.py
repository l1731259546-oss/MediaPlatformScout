"""Run with the installed interpreter in isolated mode. No network or credentials."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

HINT = "请运行 python3 dist/install_release.py --verify <发行虚拟环境目录>，无需激活开发环境。"
try:
    from dev_platformsearcher import demo, quota, runtime
except ImportError as exc:
    sys.exit(f"无法加载 MediaScout 发行包（{exc.name}）。{HINT}")


def isolated():
    demo.setup()
    quota.demo_handler = None
    os.environ.update(MPS_MODEL_LIMIT="1",MPS_BUDGET_ID="stop")
    # Substitute the network below HTTPX hooks. All application dispatch guards still run.
    import httpx2
    for cls in (httpx2.Client,httpx2.AsyncClient):
        old = cls.__init__
        def init(self,*args,_old=old,**kw):
            kw.update(transport=httpx2.MockTransport(demo.respond),trust_env=False)
            _old(self,*args,**kw)
        cls.__init__ = init


def concurrent(i):
    try:
        quota.Budget().reserve("reviewer")
        return 1
    except RuntimeError as exc:
        assert str(exc)=="model_limit"
        return 0


async def hooks():
    import httpx2
    sent = []
    def simulate(req):
        sent.append(1)
        return httpx2.Response(503,request=req)
    with ExitStack() as stack:
        for cls in (httpx2.Client,httpx2.AsyncClient):
            old = cls.__init__
            def init(self,*args,_old=old,**kw):
                kw.update(transport=httpx2.MockTransport(simulate),trust_env=False)
                _old(self,*args,**kw)
            stack.enter_context(patch.object(cls,"__init__",init))
        clients = quota.clients("openai","collector")
        with clients["http_client"] as sync:
            async with clients["http_async_client"] as client:
                assert sync.post("https://test.invalid").status_code==503
                assert (await client.post("https://test.invalid")).status_code==503
                assert quota.exhausted.is_set()
                try:
                    await client.post("https://test.invalid")
                except RuntimeError as e:
                    assert str(e)=="model_limit"
                else:
                    raise AssertionError("overdraw")
        assert len(sent)==quota.Budget().used()==2


def run():
    if runtime.DEV:
        sys.exit(f"验装拒绝使用开发源码 {runtime.PACKAGE}。{HINT}")
    if not runtime.BUNDLE.is_dir() or not runtime.BUNDLE.is_relative_to(Path(sys.prefix).resolve()):
        sys.exit(f"当前解释器 {sys.executable} 未加载本环境的完整发行资源。{HINT}")
    from dev_platformsearcher import cli
    assert (runtime.extension()/"dist/background.js").is_file()
    assert len(list(runtime.skills().glob("*/SKILL.md")))==6
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        root = Path(folder)
        os.environ.update(MPS_HOME=folder,MPS_MODEL_LIMIT="7",MPS_BUDGET_ID="race")
        with ThreadPoolExecutor(8) as pool:
            assert sum(pool.map(concurrent,range(30)))==7
        assert quota.Budget().used()==7
        os.environ["MPS_MODEL_LIMIT"]="8"
        try:
            quota.Budget()
        except ValueError:
            pass
        else:
            raise AssertionError("changed cap")
        quota.exhausted.clear()
        os.environ.update(MPS_MODEL_LIMIT="2",MPS_BUDGET_ID="hooks")
        asyncio.run(hooks())
        quota.exhausted.clear()
        print("PASS reserve 7/30, restart, cap conflict, sync + async 503, denied before transport",flush=True)
        os.environ.update(MPS_BUDGET_ID="stop",MPS_MODEL_LIMIT="1")
        code = cli.main([demo.BLUE,"--platform","demo","--limit","3","--root",folder,"--json"],
                        worker_setup=isolated,source_factory=demo.source)
        assert not code and quota.Budget().used()==1
        html = next(root.glob("*/final.html")).read_text()
        assert "模型请求额度已用完" in html
        print("PASS worker stopped at 1, final HTML, no external requests")


if __name__=="__main__":
    run()
