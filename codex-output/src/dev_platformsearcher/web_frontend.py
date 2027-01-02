"""Local Scout console. Run: uv run python -m dev_platformsearcher.web_frontend
Default http://127.0.0.1:8765/ uses OpenCLI. Enter an authorized list URL before starting.
Select --backend opencli|browser-use|hybrid and optionally --hybrid-first opencli|browser-use.
Override --port, --root, --platform and --browser-url or --feed at server startup.
Starting a task runs the configured CLI models. One active task per server.
"""
import argparse
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from .task_state import TaskState
from . import runtime
from .diagnostics import error_detail, format_failure, redact

HOST = "127.0.0.1"
CLI = (sys.executable, "-B", "-u", "-X", "utf8", "-m", "dev_platformsearcher.cli", "--web-worker")
COMMANDS = {"status":"status", "budget":"budget +1", "resume":"resume",
            "export":"export", "stop":"stop"}


class TargetError(ValueError):
    pass


def target_url(value):
    if not isinstance(value,str) or not value.strip():
        raise TargetError("请填写目标站点地址，任务尚未启动。")
    value = value.strip()
    try:
        site = urlsplit(value)
        if (len(value)<=4096 and not re.search(r"[\\\s\x00-\x1f\x7f]",value)
                and site.scheme in ("http","https") and site.hostname
                and site.username is None and site.port != 0):
            return value
    except ValueError:
        pass
    raise TargetError("请填写完整的 HTTP 或 HTTPS 列表页地址，不要包含账号或密码。")


def requirement(data):
    value = data.get("requirement")
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 4000 or "\0" in value:
        raise ValueError
    return value.strip()


class Console:
    def __init__(self, root, source, prefix=CLI, *, backend="opencli", hybrid_first="opencli"):
        self.root = root.resolve()
        self.result_inbox = None
        self.result_spool = None
        self.result_status = ""
        self.prefill_limit = 3
        self.notice = "开始后会按本机配置调用模型。请只使用已授权内容。"
        self.prefill = ""
        self.metered = False
        self.meter = None
        self.launched = time.monotonic()
        self.startup_timeout = 120 if prefix == CLI else None
        self.mode = "web"
        self.backend = backend
        self.hybrid_first = hybrid_first if backend=="hybrid" else None
        order = ("--hybrid-first", hybrid_first) if self.hybrid_first else ()
        self.target = source[1] if source[0]=="--browser-url" else None
        self.args = (*source, "--backend", backend, *order, "--root", str(self.root), "--json")
        self.prefix = prefix
        self.lock = threading.Lock()
        self.proc = self.task = None
        self.token = secrets.token_hex(24)
        self.files = {}
        self.state = dict(phase="idle",source=redact(source[1]) if source[0]=="--browser-url" else source[1],task_id="",reviews=[],agents={})

    def start(self, data):
        args = self.args
        source = self.state["source"]
        if self.target is not None:
            url = target_url(data.get("browser_url",self.target))
            args = ("--browser-url",url,*self.args[2:])
            source = redact(url)
        limit = data.get("limit")
        if type(limit) is not int or not 1 <= limit <= 2147483647:
            raise ValueError
        text = requirement(data)
        if args[:2]==("--browser-url","http://127.0.0.1:8766/start"):
            try:
                with socket.create_connection(("127.0.0.1",8766), timeout=1):
                    pass
            except OSError as exc:
                self.launched = time.monotonic()
                self.failure(error_detail(exc),"本地模拟站 8766 未就绪，请用 --browser-url 指定已授权列表页")
                raise RuntimeError("fixture_unavailable") from None
        if self.metered:
            from .quota import Budget
            meter = Budget()
            if meter.limit is not None and meter.used() >= meter.limit:
                self.state.update(message="model_limit")
                raise RuntimeError("model_limit")
        options = {}
        if self.startup_timeout or sys.platform=="win32":
            options["env"] = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
            if sys.platform == "win32":
                options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen([*self.prefix,*args,"--limit",str(limit),"--",text],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8",bufsize=1,**options)
        self.task = None
        self.files = {}
        self.proc = proc
        self.state = dict(source=source,phase="starting",task_id="",requirement=text,
                          limit=limit,used=0,version=1,reviews=[],agents={},waiting="",message="")
        if self.startup_timeout:
            self.launched = time.monotonic()
            self.startup("启动演示进程" if self.mode=="demo" else "启动采集进程")
            timer = threading.Timer(self.startup_timeout, self.startup_expired, args=(proc,))
            timer.daemon = True
            timer.start()
            self.timer = timer
        threading.Thread(target=self.read,args=(proc,args[1] if args[0]=="--browser-url" else None),daemon=True).start()

    def startup(self, stage):
        elapsed = time.monotonic() - self.launched
        entry = f"{elapsed:.1f}s · {stage}"
        self.state.setdefault("startup_log", []).append(entry)
        self.state.update(message=stage, startup_stage=stage)
        try:
            print(f"[MediaScout {self.mode}]",entry,file=sys.stderr,flush=True)
        except (OSError, UnicodeError):
            pass  # A detached or legacy console must not stop the event reader.

    def failure(self, data, fallback):
        report = format_failure(data, fallback)
        summary = report.splitlines()[0]
        if self.state.get("error") != summary or not self.state.get("diagnostic"):
            self.startup(report)
        self.state["failure_detail"] = {key:data[key] for key in
            ("error","error_message","error_stage","error_stack","error_chain") if key in data}
        self.state.update(phase="failed", waiting="", agents={}, error=summary,
                          message=summary, diagnostic=report)

    def startup_expired(self, proc):
        with self.lock:
            if self.proc is not proc or self.state["phase"]!="starting":
                return
            message = f'任务启动超时（{self.startup_timeout}s）· {self.state["startup_stage"]}'
            self.startup(message)
            self.state.update(phase="failed",error=message,
                              failure_detail={"error":"WorkerStartupTimeout"})
        self.kill_worker(proc)

    def kill_worker(self, proc):
        if proc.poll() is not None:
            return
        if sys.platform=="win32" and self.mode=="web":
            # Scope cleanup to this Popen tree, including a partially started Playwright.
            try:
                taskkill = Path(os.environ["SystemRoot"])/"System32/taskkill.exe"
                subprocess.run([str(taskkill),"/PID",str(proc.pid),"/T","/F"],
                               timeout=5,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            except (KeyError,OSError,subprocess.TimeoutExpired):
                pass
        if proc.poll() is None:
            proc.kill()

    def submit(self, data):
        action = data.get("action")
        with self.lock:
            if action=="start":
                if self.proc is not None:
                    raise RuntimeError
                self.start(data)
                return
            if not self.proc or self.state["phase"]!="running" or data.get("task_id")!=self.state["task_id"]:
                raise RuntimeError
            if action=="revise":
                line = "revise "+json.dumps(dict(requirement=requirement(data),history="all"))
            elif isinstance(action,str) and action in COMMANDS:
                line = COMMANDS[action]
            else:
                raise ValueError
            print(line,file=self.proc.stdin,flush=True)
            self.state["message"] = "等待任务回执…"

    def read(self, proc, target_url=None):
        try:
            for line in proc.stdout:
                if not line.startswith("{"):
                    continue
                row = json.loads(line)
                with self.lock:
                    if row.get("kind")=="usage" or not self.startup_timeout or self.state["phase"] != "failed":
                        self.apply(row)
        except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
            with self.lock:
                self.failure(error_detail(exc),"读取工作流事件")
            proc.stdin.close()
        finally:
            proc.stdout.close()
            proc.stdin.close()
            code = proc.wait()
            with self.lock:
                if self.startup_timeout:
                    self.timer.cancel()
                if code or self.state["phase"] not in ("finished","failed"):
                    self.state["phase"] = "failed"
                    self.state["message"] = self.state.get("error") or f"CLI 已退出（{code}），请查看服务终端"
                bundle_state = dict(self.state,target_url=target_url)
                task_dir = self.task.directory if self.task else None
            try:
                if self.result_inbox is not None:
                    from .result_bundle import export_result, publish_result, report_screenshot
                    folder = export_result(self.result_spool or self.result_inbox,task_dir,bundle_state,self.backend,code,
                                           screenshot=report_screenshot)
                    try:
                        publish_result(folder,self.result_inbox)
                    except (OSError, ValueError, KeyError, TypeError):
                        self.result_status = f"待发送 · {folder}"
                    else:
                        self.result_status = f"已写入交接目录 · {folder.name}"
                    print(f"[MediaScout] {self.result_status} · 本地包 {folder}",flush=True)
            except Exception as exc:
                print(f"[MediaScout] 回传包生成失败：{type(exc).__name__}",file=sys.stderr,flush=True)
            finally:
                with self.lock:
                    self.proc = None

    def apply(self,row):
        s = self.state
        kind,d = row["kind"],row.get("data",{})
        if kind=="usage":
            s["model_calls"] = row.get("calls",[])
            return
        if kind=="startup" and self.startup_timeout:
            self.startup(row["stage"])
            return
        if kind=="started":
            if self.startup_timeout:
                self.timer.cancel()
                self.startup("工作流已启动")
            self.task = TaskState.open(self.root,row["task_id"])
            s.update(phase="running",task_id=self.task.task_id)
        if "sequence" in row:
            s.update({k:d[k] for k in ("version","used","limit","pending","reviewed","passed") if k in d})
        if kind=="activity":
            s["agents"][d["role"]] = d["action"]
            if d["action"]=="WAITING_FOR_USER":
                s["waiting"] = d.get("reason") or "需要人工处理"
        elif kind=="handoff":
            s["handoff"] = {k:d[k] for k in ("source","target","outcome")}
        elif kind=="requirement_changed":
            s.update(requirement=self.task.progress().requirement.text,reviews=[],message="新需求已生效")
        elif kind=="review" and d["review_version"]==s["version"]:
            self.add_card(d)
        elif kind=="reply":
            if "path" in d:
                s["stage"] = Path(d["path"]).name
                s["message"] = "阶段页已导出"
            elif "running" in d:
                s.update(waiting=d.get("waiting") or "",message=f'已保存 {d["saved"]} 件，剩余 {d["remaining"]} 件')
            elif d.get("resumed"):
                s.update(waiting="",message="已恢复")
            else:
                s["message"] = {"budget_changed":"额度已更新","change_requested":"已接收变更，等待生效",
                                "termination_requested":"已请求终止"}.get(d.get("kind"),"已收到回执")
        elif kind=="invalid":
            s["message"] = "操作未生效，请检查当前状态或登录页面"
        elif kind=="finished" and d.get("reason")=="failed":
            self.failure(d,"工作流运行")
        elif kind=="finished":
            s.update(phase="failed" if d["reason"]=="failed" else "finished",
                     waiting="",message=d.get("error") or d["reason"],agents={})
        elif kind=="error":
            self.failure(row, "工作流运行" if s.get("task_id") else s.get("startup_stage","启动"))

    def add_card(self,d):
        with self.task.transaction() as db:
            cap = db.execute("SELECT metadata,source FROM captures WHERE id=?",(d["capture_id"],)).fetchone()
            img = db.execute("""SELECT ref,mime FROM media WHERE capture_id=?
                AND kind IN ('image','cover','frame') AND mime IN ('image/png','image/jpeg','image/webp')
                ORDER BY position LIMIT 1""",(d["capture_id"],)).fetchone()
        if img:
            self.files[img[0]] = img[1]
        self.state["reviews"].insert(0,dict(id=d["work_id"],title=json.loads(cap[0]).get("title"),
            decision=d["decision"],reason=d["reason"] or d.get("error",""),note=d["evidence_note"],
            source=cap[1],image=img[0] if img else None))

    def snapshot(self):
        usage = None
        if self.meter is not None:
            try:
                usage = dict(used=self.meter.used(), limit=self.meter.limit)
            except sqlite3.Error:
                usage = dict(used=None, limit=self.meter.limit)
        with self.lock:
            names = ("live.html",self.state.get("stage"),"final.html")
            reports = [n for n in names if self.task and n and (self.task.directory/n).is_file()]
            return json.dumps(dict({k:v for k,v in self.state.items() if k not in ("failure_detail","model_calls")},result_status=self.result_status,model_usage=usage,reports=reports,busy=self.proc is not None,
                                  backend=self.backend,hybrid_first=self.hybrid_first),
                              ensure_ascii=False).encode()

    def asset(self,path):
        with self.lock:
            if not self.task or not path.startswith("/task/"+self.task.task_id+"/"):
                raise FileNotFoundError
            name = path.split("/",3)[3]
            mime = self.files.get(name)
            if not mime and not re.fullmatch(r"(live|final|stage-[0-9]+)\.html",name):
                raise FileNotFoundError
            file = self.task.directory/name
            if file.is_symlink() or file.parent.is_symlink():
                raise FileNotFoundError
        return mime or "text/html; charset=utf-8",file.read_bytes()

    def close(self):
        with self.lock:
            proc = self.proc
        if proc:
            try:
                print("stop",file=proc.stdin,flush=True)
            except (OSError,ValueError):
                pass
            try:
                proc.wait(timeout=5 if self.mode=="demo" or self.state["phase"]=="starting" else 30)
            except subprocess.TimeoutExpired:
                if sys.platform=="win32" and not self.startup_timeout:
                    try:
                        import signal
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                        proc.wait(timeout=20)
                        return
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                self.kill_worker(proc)
                proc.wait()


class Handler(BaseHTTPRequestHandler):
    def reply(self,code,body=b"",mime="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        scripts = "'unsafe-inline'" if self.path=="/" else "'none'"
        self.send_header("Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; style-src 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; script-src "+scripts)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        host = f"{HOST}:{self.server.server_port}"
        return self.headers.get("Host")==host and self.headers.get("Origin","http://"+host)=="http://"+host

    def do_GET(self):
        if not self.allowed():
            return self.reply(403)
        app = self.server.app
        if self.path=="/":
            links = []
            for page in app.root.glob("*/final.html"):
                name = page.parent.name
                if (re.fullmatch("[a-f0-9]{32}",name) and not page.parent.is_symlink()
                        and not page.is_symlink() and page.is_file()):
                    links.append(f'<p><a target="_blank" rel="noopener" href="/history/{name}">{name}</a></p>')
            field = "" if app.target is None else (
                '<label for="target">目标站点地址（必填）</label>'
                f'<input id="target" type="url" required maxlength="4096" value="{escape(app.target)}" '
                'placeholder="https://…  粘贴已授权的搜索结果或作品列表页地址" autocomplete="off" spellcheck="false">'
                '<small>请使用完整的 HTTP 或 HTTPS 地址。采集需求不会自动生成网址。</small>')
            fields = dict(TOKEN=app.token,HISTORY="".join(links),PREFILL=escape(app.prefill),
                          NOTICE=escape(app.notice),TARGET=field,LIMIT=str(app.prefill_limit))
            body = re.sub(r"__(TOKEN|HISTORY|PREFILL|NOTICE|TARGET|LIMIT)__",
                          lambda match: fields[match[1]],PAGE)
            return self.reply(200,body.encode(),"text/html; charset=utf-8")
        prior = re.fullmatch(r"/history/([a-f0-9]{32})",self.path)
        if prior:
            path = app.root/prior[1]/"final.html"
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                return self.reply(404)
            return self.reply(200,path.read_bytes(),"text/html; charset=utf-8")
        if self.path=="/api/state":
            return self.reply(200,app.snapshot())
        try:
            mime,data = app.asset(self.path)
        except OSError:
            return self.reply(404)
        self.reply(200,data,mime)

    def do_POST(self):
        app = self.server.app
        if not self.allowed() or self.headers.get("X-Scout")!=app.token:
            return self.reply(403)
        if self.path!="/api/command":
            return self.reply(404)
        try:
            size = int(self.headers.get("Content-Length","0"))
            if not 0<size<=65536:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data,dict):
                raise ValueError
            app.submit(data)
        except TargetError as exc:
            return self.reply(400,json.dumps({"error":str(exc)}).encode())
        except ValueError:
            return self.reply(400)
        except (RuntimeError,OSError):
            return self.reply(409)
        self.reply(202,b'{"queued":true}')

    def log_message(self,*_):
        pass


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        runtime.exclusive_port(self.socket)
        super().server_bind()


def serve(app,port=8765):
    try:
        instance = LocalHTTPServer((HOST,port),Handler)
    except OSError as exc:
        raise OSError(f"无法绑定 {HOST}:{port}，请检查端口占用或权限，或用 --port 改端口（{exc.errno}）") from None
    with instance as server:
        server.app = app
        print(f"http://{HOST}:{server.server_port}/",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.close()


def main(argv=None, *, packaged=False):
    parser = argparse.ArgumentParser(description="Scout 本机控制台")
    parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--root",type=Path,default=runtime.tasks() if packaged else Path("tasks"))
    parser.add_argument("--platform")
    parser.add_argument("--result-inbox",type=Path,help="每次任务结束后写入脱敏回传包")
    parser.add_argument("--backend", choices=("opencli","browser-use","hybrid"), default="opencli")
    parser.add_argument("--hybrid-first", choices=("opencli","browser-use"))
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--browser-url",help="预填目标列表页地址，可在页面修改")
    source.add_argument("--feed",type=Path)
    source.add_argument("--preset-target",help="预填目标地址，需手动开始")
    parser.add_argument("--preset-requirement")
    parser.add_argument("--preset-limit",type=int,default=3)
    args = parser.parse_args(argv)
    if not 1<=args.preset_limit<=2147483647:
        parser.error("预填浏览上限应为 1–2147483647")
    prefill = ""
    if args.preset_requirement is not None:
        try:
            prefill = requirement({"requirement":args.preset_requirement})
        except ValueError:
            parser.error("预填需求应为非空文本且不超过 4000 字符")
    if not 1<=args.port<=65535:
        parser.error("端口应为 1–65535")
    if args.hybrid_first and args.backend!="hybrid":
        parser.error("--hybrid-first 仅用于 hybrid")
    if args.feed and args.backend=="hybrid":
        parser.error("混用需要 --browser-url")
    if args.feed:
        if not args.feed.is_file():
            parser.error("找不到信息流文件")
        options = ["--feed",str(args.feed.resolve())]
    else:
        try:
            options = ["--browser-url",target_url(args.preset_target if args.preset_target is not None else args.browser_url)
                       if args.preset_target is not None or args.browser_url else ""]
        except TargetError as exc:
            parser.error(str(exc))
    if args.platform:
        options.extend(["--platform",args.platform])
    app = Console(args.root,options,backend=args.backend,hybrid_first=args.hybrid_first or "opencli")
    app.prefill, app.prefill_limit = prefill,args.preset_limit
    if args.result_inbox:
        import hashlib
        from .result_bundle import retry_pending
        app.result_inbox = args.result_inbox.resolve()
        key = hashlib.sha256(os.path.normcase(str(app.result_inbox)).encode("utf-8")).hexdigest()
        app.result_spool = runtime.location("data")/"result-outbox"/key
        sent,pending = retry_pending(app.result_spool,app.result_inbox)
        if sent or pending:
            app.result_status = f"交接目录已就绪 {sent} 份，待发送 {pending} 份"
            if pending:
                app.result_status += f" · {app.result_spool}"
    if packaged:
        from .launcher import preflight
        from .quota import Budget
        notice = preflight(None if args.feed else args.backend)
        app.meter = Budget()
        app.notice = "真实任务 · "+notice.partition(" · ")[2]+" · "+str(app.root)
        app.metered = True
    serve(app,args.port)


PAGE = r"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Scout · 采集工作台</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f5f6f2;color:#19332d;font:15px/1.55 system-ui,sans-serif}
main{max-width:1100px;margin:auto;padding:26px 5% 60px}header,.row,nav{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
header{justify-content:space-between;margin-bottom:24px}header strong{font-size:22px;letter-spacing:1px}
header strong:before{content:'◈';color:#008568;margin-right:8px}h1{font-size:26px;margin:0 0 16px}h2{font-size:18px;margin:25px 0 12px}
section,article{background:white;border:1px solid #dae1d9;border-radius:16px;padding:22px}
label,small,#source{font-size:13px;color:#576e66}input,textarea,button{font:inherit;border:1px solid #cad7cf;border-radius:9px;padding:10px 15px;color:inherit;background:white}
input{width:110px}#target{display:block;width:100%;margin:6px 0}#target+small{display:block;margin-bottom:14px}textarea{width:100%;display:block;resize:vertical;margin:6px 0 14px}button{cursor:pointer;font-weight:600}
button:disabled{opacity:.45;cursor:default}button:hover:enabled{border-color:#008568}
.primary{background:#12634f;color:white;border-color:#12634f}.danger{color:#a03e32}
#phase,.tag{padding:4px 12px;border-radius:30px;background:#e2f3e9;color:#16644f;font-size:13px}
#wait:not(:empty){padding:14px;background:#fff3ce;border-radius:10px;margin:12px 0;color:#714d07}
#steps{white-space:pre-wrap;overflow-wrap:anywhere}#source,#msg,#current,article{overflow-wrap:anywhere}#source{margin:12px 0 0}#msg{margin:10px 0;color:#865022}
#agents{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:14px}
#agents div{padding:14px;background:#edf1ed;border-radius:10px}#agents b{display:block}
a{color:#006f60}nav{margin-top:14px}#feed{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:16px}
article img{width:100%;height:180px;object-fit:contain;background:#f4f5f3;border-radius:9px;margin-bottom:10px}
article p{margin:8px 0}article small{display:block}.no{background:#fcebe6;color:#963821}
@media(max-width:600px){#agents{grid-template-columns:1fr}section{padding:15px}}
</style>
<main>
<header><strong>MediaScout</strong><span id="phase">连接中</span></header>
<section>
<h1>采集工作台</h1>
<form id="form">
__TARGET__
<label for="req">采集需求</label>
<textarea required id="req" rows="3" maxlength="4000" placeholder="想收集什么作品？描述筛选条件和希望保留的内容。">__PREFILL__</textarea>
<div class="row"><label>浏览上限 <input id="limit" required type="number" min="1" max="2147483647" value="__LIMIT__"></label>
<button class="primary" id="start" disabled>开始采集</button></div>
</form>
<p id="result-status" aria-live="polite"></p><p id="source"></p><strong id="usage" aria-live="polite"></strong><small>__NOTICE__</small>
<details><summary>历史交付（刷新后更新）</summary>__HISTORY__</details>
<div id="controls" hidden>
<p id="current"></p><div class="row">
<button data-act="status">状态</button><button data-act="budget">预算 +1</button>
<button id="edit">改需求</button><button data-act="export">导出阶段页</button>
<button class="danger" data-act="stop">终止</button></div>
<form id="change" hidden><label>完整新需求（将复审全部历史作品）
<textarea id="revision" maxlength="4000" required rows="3"></textarea></label><button class="primary">提交变更</button></form>
<div id="wait"></div><button data-act="resume" class="primary" hidden>检查并继续</button>
</div>
<p id="msg" role="status"></p>
<details id="startup" hidden><summary>启动记录</summary><ol id="steps"></ol></details><div id="actions" role="alert"></div><nav id="reports"></nav>
</section>
<h2>Agent 当前活动</h2><div id="agents"></div>
<h2>作品信息流</h2><p id="counts"></p><div id="feed"></div>
</main>
<script>
const $=id=>document.getElementById(id);
const el=(tag,text)=>{const n=document.createElement(tag);n.textContent=text??'';return n};
const phases={idle:'待开始',starting:'启动中',running:'采集中',finished:'已结束',failed:'任务失败'};
const words={user_wait_timeout:"等待人工操作超时",model_limit:"模型请求额度已用完",planning:'规划中',dispatching:'分配采集',exploring:'浏览中',collecting:'收集中',waiting:'等待作品',reviewing:'审核中',WAITING_FOR_USER:'等候人工操作',stopped:'已停止',restricted:'访问受限',budget:'浏览额度已用完',source_exhausted:'列表已浏览完',terminated:'已终止',access_restricted:'访问受限',navigation_blocked:'浏览受阻 · 部分结果'};
const names={'live.html':'实时结果','final.html':'最终交付'};
let state={},lastFeed='',lastLinks='',pending=false;
function link(url,text){
 const a=el('a',text);a.href=url;a.target='_blank';a.rel='noopener noreferrer';return a
}
function render(s){
 $('result-status').textContent=s.result_status||'';
 const usage=s.model_usage;
 $('usage').textContent=usage?'模型请求已用 '+(usage.used??'读取失败')+'/'+(usage.limit??'不限')+' · ':'';
 const running=s.phase==='running',base='/task/'+s.task_id+'/';
 if(s.task_id!==state.task_id||!running)$('change').hidden=true;
 state=s;
 $('phase').textContent=s.waiting?'等待人工操作':phases[s.phase];
 $('start').disabled=s.busy||pending;
 $('req').disabled=$('limit').disabled=s.busy;
 if(target)target.disabled=s.busy||pending;
 $('controls').hidden=!running;
 $('current').textContent='版本 '+s.version+' · '+s.requirement;
 const backendName={'opencli':'OpenCLI','browser-use':'Browser Use'};
 const route=s.handoff?backendName[s.handoff.source]+' → '+backendName[s.handoff.target]+' ('+s.handoff.outcome+')':'起始 '+backendName[s.hybrid_first];
 const backend=s.source==='demo'?'离线演示':s.backend==='hybrid'?'Hybrid · '+route:backendName[s.backend];
 $('source').textContent=backend+(s.source?' · '+s.source:'')+(s.task_id?' · '+s.task_id:'');
 $('wait').textContent=s.waiting?s.waiting+'。处理完成后请检查并继续。':'';
 document.querySelector('[data-act=resume]').hidden=!s.waiting;
 $('msg').textContent=words[s.message]||s.message||'';
 if(s.diagnostic && $('startup').dataset.lastError!==s.diagnostic){
  $('startup').open=true;
  $('startup').dataset.lastError=s.diagnostic;
 }
 $('startup').hidden=!s.startup_log?.length;
 $('steps').replaceChildren(...(s.startup_log||[]).map(step=>el('li',step)));
 $('counts').textContent=s.task_id?'已浏览 '+s.used+' / '+s.limit+'　待审 '+s.pending+'　已审 '+s.reviewed+'　通过 '+s.passed:'尚未启动任务';
 $('agents').replaceChildren(...['orchestrator','collector','reviewer'].map(role=>{
  let box=el('div'),action=s.agents[role];
  box.append(el('small',role[0].toUpperCase()+role.slice(1)),el('b',words[action]||action||'—'));return box
 }));
 const links=base+JSON.stringify(s.reports);
 if(links!==lastLinks){
  $('reports').replaceChildren(...s.reports.map(f=>link(base+f,names[f]||'最新阶段页')));lastLinks=links
 }
 const key=base+s.version+':'+s.reviews.length;
 if(key===lastFeed)return;
 lastFeed=key;
 $('feed').replaceChildren(...s.reviews.map(r=>{
  const card=el('article');
  if(r.image){const img=el('img');img.src=base+r.image;img.alt=r.title||r.id;img.loading='lazy';card.append(img)}
  const tag=el('span',r.decision==='不通过'?'未通过':r.decision||'审核异常');tag.className='tag'+(r.decision==='通过'?'':' no');
  card.append(tag,el('p',r.title||r.id),el('small',r.id),el('p',r.reason));
  if(r.note)card.append(el('small','证据提示 · '+r.note));
  if(/^https?:\/\//i.test(r.source))card.append(link(r.source,'查看来源'));
  return card
 }));
}
async function poll(){
 try{const res=await fetch('/api/state');if(!res.ok)throw Error();render(await res.json())}
 catch{$('phase').textContent='连接中断';$('start').disabled=true}
 setTimeout(poll,600)
}
async function send(action,extra={}){
 if(pending)return false;
 pending=true;$('actions').textContent='';
 try{
  const res=await fetch('/api/command',{method:'POST',headers:{'Content-Type':'application/json','X-Scout':'__TOKEN__'},
    body:JSON.stringify({action,task_id:state.task_id,...extra})});
  if(!res.ok){
   const detail=await res.json().catch(()=>({}));
   $('actions').textContent=detail.error||(res.status===400?'请检查需求和浏览上限':'任务状态已变化或请求被拒绝，请刷新后重试');
   return false
  }
  return true
 }catch{$('actions').textContent='连接异常，请先核对任务状态'}finally{pending=false}
}
const target=$('target');
if(target){
 target.oninput=()=>{target.setCustomValidity('');$('actions').textContent=''};
 target.oninvalid=()=>{$('actions').textContent=target.value.trim()?'请输入完整的 HTTP 或 HTTPS 列表页地址。':'请填写目标站点地址，任务尚未启动。'};
}
$('form').onsubmit=e=>{
 e.preventDefault();
 const data={requirement:$('req').value,limit:$('limit').valueAsNumber};
 if(target){
  data.browser_url=target.value.trim();
  try{
   const u=new URL(data.browser_url);
   if(!/^https?:\/\//i.test(data.browser_url)||u.username||u.password||/[\s\\]/.test(data.browser_url))throw Error();
  }catch{
   target.setCustomValidity('请填写完整的 HTTP 或 HTTPS 列表页地址，不要包含账号或密码。');
   target.reportValidity();return
  }
 }
 send('start',data)
};
$('edit').onclick=()=>{$('revision').value=state.requirement;$('change').hidden=!$('change').hidden};
$('change').onsubmit=async e=>{e.preventDefault();if(await send('revise',{requirement:$('revision').value}))$('change').hidden=true};
document.querySelectorAll('[data-act]').forEach(b=>b.onclick=()=>{if(b.dataset.act!=='stop'||confirm('确定终止当前采集？'))send(b.dataset.act)});
poll();
</script></html>"""


if __name__=="__main__":
    main()
