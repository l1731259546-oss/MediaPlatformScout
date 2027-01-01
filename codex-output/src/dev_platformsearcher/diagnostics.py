"""Bounded local diagnostics. Never include frame locals, source lines or HTTP credentials."""
import os
import re
import traceback
from urllib.parse import unquote

_SECRET = re.compile(r"api[_-]?key|token|auth|password|cookie|secret|credential|private[_-]?key|proxy$",re.I)
_FIELD = re.compile(r"""(?i)(?:[\w-]*(?:api[_-]?key|token|password|secret|credential|authorization|cookie|signature|sessionid|access[_-]?key))["']?\s*[:=]\s*""")
_HEADER = re.compile(r"""(?im)\b(?:proxy-authorization|authorization|set-cookie|cookie)["']?\s*[:=][^\r\n]*""")
_URL = re.compile(r"""(?i)\b(https?|wss?)://([^\s/"'?#]+)[^\s"'<>]*""")


def redact(value):
    text = str(value)
    for name, secret in os.environ.items():
        if secret and _SECRET.search(name) and not name.lower().endswith("proxy"):
            text = text.replace(secret, "[redacted]")
    for name in ("https_proxy","HTTPS_PROXY","http_proxy","HTTP_PROXY","ALL_PROXY"):
        proxy = os.getenv(name,"")
        if "@" in proxy:
            login = proxy.rsplit("@",1)[0].split("://")[-1]
            password = login.partition(":")[2]
            for part in (password,unquote(password)):
                if part:
                    text = text.replace(part,"[redacted]")
    text = _HEADER.sub("[redacted]",text)
    text = _URL.sub(lambda m: m[1]+"://"+m[2].rsplit("@",1)[-1]+"/…",text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+\S+|\b(?:sk-|lsv2_|ls__|ghp_)[\w.\-]+","[redacted]",text)
    text = re.sub(_FIELD.pattern+r"""(?:"[^"]*"|'[^']*'|[^\s,;&}]+)""","[redacted]",text)
    text = re.sub(r"[\x00-\x1f\x7f]+"," ",text)
    return text[:800]


def error_detail(exc):
    chain, frames, seen = [], [], set()
    stage = ""
    while exc is not None and id(exc) not in seen and len(chain)<10:
        seen.add(id(exc))
        for frame, line in traceback.walk_tb(exc.__traceback__):
            code = frame.f_code
            name = os.path.basename(code.co_filename)
            frames.append(f"{name}:{line} in {code.co_name}")
            if name=="cli.py" and code.co_name=="fetch":
                stage = "Collector · 获取列表"
            elif name=="browser_collection.py":
                stage = "Collector · " + ("提取详情" if code.co_name in ("package","resolve") else "页面观察与判断")
            elif name=="browser_operations.py":
                stage = "Collector · 浏览器操作能力"
            elif name=="browser_use_executor.py":
                stage = "Collector · Browser Use 调度"
            elif name=="browser_session.py" and code.co_name in ("open_page","_inspect"):
                stage = "Collector · 页面导航" if code.co_name=="open_page" else "Collector · 检查页面"
            elif name=="task_planning.py":
                stage = "Orchestrator · 规划"
            elif name=="review_execution.py":
                stage = "Reviewer · 审核"
            elif name=="opencli_executor.py" and code.co_name=="_dispatch":
                stage = "Collector · OpenCLI 调度"
        group = isinstance(exc,BaseExceptionGroup)
        chain.append(dict(type=type(exc).__name__,message=redact(
            f"{len(exc.exceptions)} sub-exception(s)" if group else exc)))
        if group:
            exc = next((e for e in exc.exceptions if isinstance(e,Exception)),exc.exceptions[0])
        else:
            exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    root = chain[-1]
    return dict(error=root["type"],error_message=root["message"],error_chain=chain,
                error_stage=stage,error_stack=[redact(x) for x in frames[-32:]])


def format_failure(data, fallback):
    label = data.get("error_stage") or fallback
    kind = data.get("error") or "Error"
    text = redact(f"{label} · {kind} · {data.get('error_message') or '无异常消息'}")
    lines = [text]
    for item in data.get("error_chain",[])[:-1]:
        lines.append(redact(f"{item['type']} · {item['message']}"))
    lines.extend(redact(line) for line in data.get("error_stack",[]))
    return "\n".join(lines)


def last_failure(root, task_id=None):
    """Read the latest stored failure without opening a browser or initializing agents."""
    import json
    import sqlite3
    from contextlib import closing
    if task_id and not re.fullmatch("[0-9a-f]{32}",task_id):
        raise ValueError("无效任务 ID")
    files = [p for p in root.glob("*/task.sqlite3") if (not task_id or p.parent.name==task_id)
             and p.is_file() and not p.is_symlink() and not p.parent.is_symlink()]
    for file in sorted(files,key=lambda p:p.stat().st_mtime_ns,reverse=True):
        with closing(sqlite3.connect(file.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_events'").fetchone():
                continue
            row = db.execute("SELECT payload FROM workflow_events WHERE kind='finished' ORDER BY seq DESC LIMIT 1").fetchone()
            if not row:
                continue
            data = json.loads(row[0])
            if data.get("reason")!="failed":
                continue
            activity = db.execute("SELECT payload FROM workflow_events WHERE kind='activity' ORDER BY seq DESC LIMIT 8").fetchall()
        last = [json.loads(item[0]) for item in activity]
        label = next((f"{a.get('role')} · {a.get('action')}" for a in last
                      if a.get('action') not in ('waiting','stopped','draining')), "工作流")
        print("task",file.parent.name,"used",data.get("used"),"/",data.get("limit"))
        print(format_failure(data,label))
        if not data.get("error_stack"):
            print("旧任务未保存堆栈，仅显示已有证据")
        return 0
    print("未找到已记录的失败任务，请检查 --root 和任务 ID")
    return 1
