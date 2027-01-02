"""Export task evidence with credentials and personal paths filtered from text."""
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import shutil
from tempfile import NamedTemporaryFile
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timezone

from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

from .diagnostics import _FIELD, _HEADER, _SECRET, redact

COUNTS = ("used", "limit", "pending", "reviewed", "passed", "version")
RESULTS = {"budget", "source_exhausted", "terminated", "cancelled", "failed",
           "navigation_blocked", "access_restricted", "model_limit", "user_wait_timeout", "source_low_relevance"}
DIAGNOSTIC_CODES = re.compile(
    r"\b(?:http_[1-5][0-9]{2}|ERR_[A-Z_]+|document_commit|document_readiness|"
    r"navigation_tls_verification_failed|navigation_http_(?:None|[1-5][0-9]{2})|feed_stalled|pagination_cycle|"
    r"stale_view|stale_reference|detail_redirect_(?:outside_origin|identity_changed)|navigation_unconfirmed|user_wait_timeout|collector_no_valid_work_references|invalid_observation_reference|"
    r"driver_(?:connect|command|shutdown)_timeout|dispatch_timeout_[a-z_]+|driver_disconnected|driver_pipe_closed|invalid_driver_output|IPCResponseTimeout|ConnectionResetError|BrokenPipeError|ConnectionError|TimeoutError)\b")


ERROR_TYPE = re.compile(r"[A-Za-z_]\w{0,79}",re.ASCII)
REVIEW_CODE = re.compile(r"(?:reviewer\.[a-z][a-z0-9_]{1,79}|[A-Za-z_]\w{0,79})",re.ASCII)
COLLECTOR_CODE = re.compile(r"collector\.[a-z][a-z0-9_]{1,79}",re.ASCII)
STOP_CODE = re.compile(r"[a-z][a-z0-9_]{1,79}",re.ASCII)
STACK_FRAME = re.compile(r"[A-Za-z0-9_.<>-]{1,100}:\d{1,8} in [A-Za-z0-9_.<>-]{1,100}")
STAGES = {"Collector · 获取列表","Collector · 提取详情","Collector · 页面观察与判断",
          "Collector · 浏览器操作能力","Collector · Browser Use 调度","Collector · 页面导航",
          "Collector · 检查页面","Collector · OpenCLI 调度","Orchestrator · 规划","Reviewer · 审核"}


def safe_failure(data):
    kind = data.get("error")
    if not isinstance(kind,str) or not ERROR_TYPE.fullmatch(kind):
        return None
    stack = data.get("error_stack") or []
    chain = data.get("error_chain") or []
    return dict(type=kind,message=_share_text(data.get("error_message") or ""),stage=data.get("error_stage") if data.get("error_stage") in STAGES else None,
                stack=[frame for frame in stack[-32:] if STACK_FRAME.fullmatch(frame)],
                chain=[entry["type"] for entry in chain[:10]
                       if ERROR_TYPE.fullmatch(entry.get("type",""))])


_SENSITIVE_PARAM = re.compile(
    r"token|signature|password|cookie|secret|credential|session[_-]?id|access[_-]?key|"
    r"^(?:auth|authorization|api[_-]?key|key|sig|code|x-amz-.+|x-goog-.+)$",re.I)
_PERSONAL_PATH = re.compile(r"(?i)(?:[a-z]:[\\/](?:Users|Documents and Settings)[\\/][^\\/\s]+|"
                            r"/(?:home|Users)/[^/\s]+)")


def _secrets():
    secrets = []
    for key,value in os.environ.items():
        if not value or not _SECRET.search(key):
            continue
        if key.lower().endswith("proxy"):
            try:
                proxy = urlsplit(value)
                if proxy.username and proxy.password:
                    secrets.append(unquote(proxy.password))
            except ValueError:
                continue
        elif value.strip().lower() not in {"0","1","true","false","on","off"}:
            secrets.append(value)
    return secrets


def _share_url(value):
    try:
        url = urlsplit(value)
        if url.scheme not in ("http","https") or not url.hostname:
            return ""
        host = url.netloc.rsplit("@",1)[-1]
        secrets = _secrets()
        query = "&".join(part for part in url.query.split("&")
                         if not _SENSITIVE_PARAM.search(unquote_plus(part.partition("=")[0]))
                         and not any(secret in unquote_plus(part) for secret in secrets))
        fragment = "" if _SENSITIVE_PARAM.search(unquote(url.fragment)) else url.fragment
        path = url.path
        if any(secret in unquote(path) for secret in secrets):
            path = "/[redacted]"
        if any(secret in unquote(fragment) for secret in secrets):
            fragment = ""
        return urlunsplit((url.scheme,host,path,query,fragment))
    except ValueError:
        return ""


def _share_text_fragment(text):
    for secret in _secrets():
        text = text.replace(secret,"[redacted]")
    for key in ("USERPROFILE","HOME","LOCALAPPDATA","APPDATA","TEMP","TMP","TMPDIR"):
        path = os.getenv(key)
        if path and len(path)>3:
            text = re.sub(re.escape(path),"[personal-path]",text,flags=re.I)
    text = re.sub(r"""\[personal-path\][^\s<>"'|,;]*""","[personal-path]",text)
    text = _HEADER.sub("[redacted]",text)
    text = re.sub(
        _FIELD.pattern+r"""(?:"[^"]*"|'[^']*'|[^\s,;&}]+)""","[redacted]",text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+\S+|\b(?:sk-|lsv2_|ls__|ghp_)[\w.\-]+","[redacted]",text)
    text = re.sub(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+\b","[redacted]",text)
    text = re.sub(_PERSONAL_PATH.pattern+r"""[^\s<>"'|,;]*""","[personal-path]",text)
    return text


def _share_text(value):
    parts = re.split(r"""(https?://[^\s<>"']+)""",str(value),flags=re.I)
    return "".join(_share_url(part) if i%2 else _share_text_fragment(part)
                   for i,part in enumerate(parts))


def _usage(rows):
    records = []
    for row in rows:
        if not isinstance(row,dict) or row.get("role") not in ("collector","reviewer","orchestrator"):
            continue
        entry = {"role":row["role"]}
        for key in ("input_tokens","output_tokens","total_tokens"):
            value = row.get(key)
            entry[key] = value if type(value) is int and value>=0 else None
        value = row.get("duration_ms")
        entry["duration_ms"] = value if type(value) in (int,float) and 0<=value<1e12 else None
        records.append(entry)
    roles = {}
    for entry in records:
        total = roles.setdefault(entry["role"],dict(calls=0,total_tokens=0,token_known_calls=0,duration_ms=0))
        total["calls"] += 1
        if entry["total_tokens"] is not None:
            total["token_known_calls"] += 1
            total["total_tokens"] += entry["total_tokens"]
        total["duration_ms"] += entry["duration_ms"] or 0
    return dict(calls=len(records),by_role=roles,records=records)


def export_result(root, task_dir, state, backend, exit_code, *, screenshot=None):
    """Publish a unique directory. Readers must wait for ready.json."""
    run_id = uuid.uuid4().hex
    folder = Path(root) / run_id
    folder.mkdir(parents=True)
    counts = {key: state[key] for key in COUNTS if type(state.get(key)) is int}
    reason = state.get("message")
    if reason not in RESULTS:
        reason = "failed" if state["phase"] == "failed" else "unknown"
    final_exists = bool(task_dir and (Path(task_dir)/"final.html").is_file())
    events = []
    codes = set()
    failure = safe_failure(state.get("failure_detail",{}))
    blocker = None
    completion = []
    reviews = []
    review_errors = []
    captures = {}
    raw_images = {}
    requirements = []
    usage = _usage(state.get("model_calls",[])) if "model_calls" in state else None
    if task_dir:
        db = Path(task_dir)/"task.sqlite3"
        try:
            with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
                requirements = [{"version":version,"text":_share_text(description)} for version,description
                                in conn.execute("SELECT version,description FROM requirements ORDER BY version")]
                for cid,source,metadata in conn.execute("SELECT id,source,metadata FROM captures ORDER BY id"):
                    captures[cid] = dict(capture_id=cid,title=_share_text(json.loads(metadata).get("title","")),
                                         source=_share_url(source),screenshots=[])
                media_dir = Path(task_dir)/"media"
                if not media_dir.is_symlink() and not media_dir.is_junction():
                    for cid,ref,mime,size in conn.execute(
                            """SELECT capture_id,ref,mime,size FROM media
                               WHERE kind IN ('image','frame','cover') ORDER BY capture_id,position"""):
                        extension = {"image/png":"png","image/jpeg":"jpg","image/webp":"webp",
                                     "image/gif":"gif"}.get(mime)
                        if not extension or not re.fullmatch(r"media/[a-f0-9]{32}",ref):
                            continue
                        path = Path(task_dir)/ref
                        if path.is_symlink() or not path.is_file() or path.stat().st_size!=size:
                            continue
                        name = f"screenshots/original/{cid}-{path.name}.{extension}"
                        captures[cid]["screenshots"].append(name)
                        raw_images[name] = path
                for seq, ns, kind, payload in conn.execute(
                    "SELECT seq,time_ns,kind,payload FROM workflow_events ORDER BY seq LIMIT 10000"
                ):
                    data = json.loads(payload)
                    # Only retain fixed-format codes. The original text may contain
                    # page content, arbitrary PII or paths which regex cannot sanitize.
                    for field in ("error_message","reason","diagnostic_code"):
                        codes.update(DIAGNOSTIC_CODES.findall(redact(data.get(field,""))))
                    if kind=="activity" and data.get("action") in ("blocked","restricted"):
                        blocker = safe_failure(data)
                        if blocker:
                            code,status = data.get("diagnostic_code"),data.get("http_status")
                            if isinstance(code,str) and STOP_CODE.fullmatch(code):
                                blocker["code"] = code
                                codes.add(code)
                            if type(status) is int and 100<=status<=599:
                                blocker["http_status"] = status
                                codes.add(f"http_{status}")
                    if kind=="finished":
                        saved = safe_failure(data)
                        if saved and (not failure or saved["stack"]):
                            failure = saved
                    if kind=="completion_review" and data.get("decision") in ("finish","continue","replan"):
                        # Record decisions and program evidence. The model's natural language
                        # rationale stays in the local journal, which can contain private task data.
                        evidence = data.get("summary",{}).get("collector_evidence",{})
                        entry = dict(round=data["round"],decision=data["decision"],
                                     stop_candidate=data["stop_candidate"],
                                     collector_evidence={k:v for k,v in evidence.items()
                                         if k in ("bottom","busy","next_link","load_more","probe_rounds","page_changed")
                                         and type(v) in (bool,int)})
                        if data.get("reason") in ("review_round_limit","review_interrupted",
                                                  "hard_stop_during_review","unrecoverable_workflow_error",
                                                  "recoverable_failure_continue"):
                            entry["reason_code"] = data["reason"]
                        completion.append(entry)
                        events.append(dict(seq=seq,time_ns=ns,kind=kind,**entry))
                    if kind in {"started","activity","review","review_error","finished","work","page"}:
                        entry = dict(seq=seq,time_ns=ns,kind=kind)
                        entry.update({k:data[k] for k in COUNTS if type(data.get(k)) is int})
                        entry.update({k:data[k] for k, allowed in (
                            ("role",{"collector","reviewer","orchestrator"}),
                            ("action",{"WAITING_FOR_USER","exploring","collecting","reviewing",
                                       "planning","dispatching","stopped","restricted","blocked","detail_skipped","searching","low_relevance",
                                       "user_wait_timeout","stale_view_retry","stale_view_exhausted","validation_retry","validation_recovery","preview_backfill","preview_missing","preview_backfill_failed","preview_capture_retry"}),
                            ("decision",{"通过","不通过"}),("reason",RESULTS))
                                      if isinstance(data.get(k),str) and data[k] in allowed})
                        if kind in ("review","review_error"):
                            entry.update({k:data[k] for k in ("capture_id","review_version","attempt")
                                          if type(data.get(k)) is int})
                            if isinstance(data.get("error"),str) and REVIEW_CODE.fullmatch(data["error"]):
                                entry.update(error=data["error"],exhausted=data.get("exhausted") is True)
                                codes.add(data["error"])
                            cap = captures.get(data.get("capture_id"))
                            if cap:
                                entry.update(title=cap["title"],source=cap["source"],screenshots=cap["screenshots"])
                            if kind=="review":
                                entry["reason"] = _share_text(data.get("reason",""))
                                reviews.append(entry)
                            else:
                                for field in ("raw_decision","raw_decision_type"):
                                    if isinstance(data.get(field),str):
                                        entry[field] = _share_text(data[field])
                                review_errors.append(entry)
                        if entry.get("action")=="searching":
                            entry["source"] = _share_url(data["source"])
                        if entry.get("action")=="detail_skipped":
                            code = data.get("diagnostic_code")
                            entry["diagnostic_codes"] = ([code] if isinstance(code,str) and STOP_CODE.fullmatch(code)
                                else DIAGNOSTIC_CODES.findall(redact(data.get("reason",""))))
                            codes.update(entry["diagnostic_codes"])
                            for field in ("source","actual_url"):
                                if isinstance(data.get(field),str):
                                    entry[field] = _share_url(data[field])
                        if entry.get("action") in ("validation_retry","validation_recovery"):
                            code = data.get("diagnostic_code")
                            if isinstance(code,str) and COLLECTOR_CODE.fullmatch(code):
                                entry["diagnostic_codes"] = [code]
                                codes.add(code)
                        if entry.get("action") in ("stale_view_retry","stale_view_exhausted"):
                            code = data.get("diagnostic_code")
                            if code in ("stale_view","stale_reference"):
                                entry["diagnostic_codes"] = [code]
                        if entry.get("action")=="preview_missing":
                            code = data.get("diagnostic_code")
                            if code in ("preview_capture_failed","preview_not_selected","preview_not_observed"):
                                entry["diagnostic_codes"] = [code]
                                codes.add(code)
                            entry["preview_evidence"] = {k:v for k,v in data.get("preview_evidence",{}).items()
                                if k in ("total","unready","not_visible","below_viewport","below_area","limited") and type(v) is int}
                        if entry.get("action")=="preview_capture_retry":
                            entry["diagnostic_codes"] = ["blank_preview"]
                        events.append(entry)
                    if kind=="preview_decision":
                        events.append(dict(kind=kind,seq=seq,time_ns=ns,**{
                            k:_share_text(data[k]) if isinstance(data[k],str) else data[k]
                            for k in ("capture_id","review_version","preview_state","proposed","effective","drift")
                            if k in data}))
                    if kind in ("preview_requested","preview_backfill"):
                        events.append({k:v for k,v in dict(kind=kind,seq=seq,time_ns=ns,
                            capture_id=data.get("capture_id"),outcome=data.get("outcome")).items() if v is not None})
        except (sqlite3.Error, ValueError, OSError):
            codes.add("event_log_unavailable")
    codes.update(DIAGNOSTIC_CODES.findall(redact(state.get("diagnostic",""))))
    if reason in ("navigation_blocked","access_restricted"):
        failure = blocker or failure or dict(type="BlockWithoutDiagnostic",stage=None,stack=[],chain=[])
    if reason=="failed" and not failure:
        failure = dict(type="WorkerExitWithoutException" if exit_code else "FailureWithoutException",
                       stage=None,stack=[],chain=[])
    operations = []
    if task_dir:
        try:
            path = Path(task_dir)/"operations.json"
            if path.is_file() and not path.is_symlink():
                rows = json.loads(path.read_text(encoding="utf-8")).get("opencli",[])
                operations = [
                    dict(command=row["command"],tab=row["tab"],code=row["error"],
                         elapsed_ms=row.get("elapsed_ms"), connection_stage=row.get("connection_stage")
                         if row.get("connection_stage") in ("bridge_connect","extension_registration",
                            "profile_selection","profile_disconnected","daemon_start","daemon_version",
                            "extension_load","extension_identity") else None)
                    for row in rows if row.get("command") in {
                        "bridge_preflight","navigate","verify","bind","state","eval","open","scroll","click","screenshot","unbind"}
                    and row.get("tab") in ("feed","detail") and isinstance(row.get("error"),str)
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}",row["error"])]
        except (OSError,ValueError,AttributeError,TypeError):
            codes.add("opencli_operations_unavailable")
    codes.update(row["code"] for row in operations)
    diagnostic = dict(codes=sorted(codes),failure=failure,review_errors=review_errors,opencli_errors=operations)
    summary = dict(schema=1, run_id=run_id, task_id=state.get("task_id") or None,
                   created_at=datetime.now(timezone.utc).isoformat(), backend=backend,
                   phase=state["phase"], reason=reason, worker_exit=exit_code, interrupted=state.get("interrupted") is True,
                   counts=counts, local_final_html=final_exists, diagnostics=sorted(codes), failure=failure, completion_reviews=completion,
                   model_usage=usage,
                   target_url=_share_url(state.get("target_url") or state.get("source") or ""),
                   requirement=_share_text(state["requirement"]) if "requirement" in state else
                               (requirements[-1]["text"] if requirements else ""),
                   requirements=requirements, original_screenshots=len(raw_images),
                   omissions=["模型原始输入和账号凭据留在本机"])
    # Link original evidence from a passive report.
    body = html.escape(json.dumps(summary,ensure_ascii=False,indent=2))
    table = "".join("<li>" + html.escape(" · ".join(filter(None,(
        r.get("title",""), ("未通过" if r.get("decision")=="不通过" else r.get("decision","审核异常")), r.get("reason") or r.get("error",""),
        r.get("source",""))))) + "".join(
            f' <a href="../{name}">原始截图</a>' for name in r.get("screenshots",[])) + "</li>" for r in reviews)
    view = ('<!doctype html><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">'
            f'<title>MediaScout 测试报告</title><h1>MediaScout 测试报告</h1><pre>{body}</pre><h2>作品审核</h2><ul>{table}</ul>')
    image = screenshot(view) if screenshot else None
    if not image:
        summary["omissions"].append("脱敏报告截图不可用")
    archive = folder/"result.zip"
    with zipfile.ZipFile(archive,"w",compression=zipfile.ZIP_DEFLATED) as out:
        out.writestr("manifest.json", json.dumps(summary,ensure_ascii=False,indent=2))
        markdown = "# 测试结果\n\n" + f"{reason} · {counts}\n"
        if failure:
            markdown += f"\n## 失败诊断\n\n异常类型：{failure['type']}\n"
            if failure.get("message"):
                markdown += f"\n异常消息：{failure['message']}\n"
            if failure["stage"]:
                markdown += f"\n阶段：{failure['stage']}\n"
            if "http_status" in failure:
                markdown += f"\nHTTP 状态：{failure['http_status']}\n"
            if failure["stack"]:
                markdown += "\n```text\n" + "\n".join(failure["stack"]) + "\n```\n"
            else:
                markdown += "\n没有收到可导出的异常堆栈。\n"
        if codes:
            markdown += "\n诊断代码：" + ", ".join(sorted(codes)) + "\n"
        if completion:
            markdown += "\n## 完结审查\n"
            for entry in completion:
                markdown += (f"\n- 第 {entry['round']} 轮 · {entry['decision']} · "
                             f"{entry.get('reason_code',entry['stop_candidate'])}\n")
        out.writestr("summary.md",markdown)
        if usage is not None:
            out.writestr("logs/model_calls.json",json.dumps(usage,ensure_ascii=False,indent=2))
        out.writestr("html/final.html" if final_exists else "html/partial.html", view)
        out.writestr("logs/events.jsonl", "".join(json.dumps(e,ensure_ascii=False)+"\n" for e in events))
        out.writestr("logs/diagnostics.json", json.dumps(diagnostic,ensure_ascii=False,indent=2))
        out.writestr("logs/works.json",json.dumps(list(captures.values()),ensure_ascii=False,indent=2))
        for name,path in raw_images.items():
            out.write(path,name)
        if image:
            out.writestr("screenshots/report.png",image)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    marker = dict(schema=1,run_id=run_id,file="result.zip",size=archive.stat().st_size,sha256=digest)
    pending = folder/"ready.tmp"
    pending.write_text(json.dumps(marker),encoding="utf-8")
    pending.replace(folder/"ready.json")
    return folder


def _copy_atomic(source, destination):
    tmp = None
    try:
        with NamedTemporaryFile(dir=destination.parent,delete=False) as stream:
            tmp = Path(stream.name)
            with source.open("rb") as content:
                shutil.copyfileobj(content,stream)
        tmp.replace(destination)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _matches(archive, marker):
    if archive.is_symlink() or archive.stat().st_size != marker["size"]:
        return False
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest() == marker["sha256"]


def publish_result(folder, inbox):
    """Copy a completed local package to its configured inbox, ready marker last."""
    marker_path = folder/"ready.json"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    if (not re.fullmatch(r"[a-f0-9]{32}",folder.name) or marker.get("run_id") != folder.name
            or marker.get("schema") != 1 or marker.get("file") != "result.zip"):
        raise ValueError("invalid result marker")
    archive = folder/"result.zip"
    if not _matches(archive,marker):
        raise ValueError("invalid local archive")
    dest = inbox/folder.name
    if dest.resolve() == folder.resolve():
        return
    dest.mkdir(parents=True,exist_ok=True)
    ready = dest/"ready.json"
    if ready.exists():
        if ready.read_bytes() != marker_path.read_bytes() or not _matches(dest/"result.zip",marker):
            raise ValueError("conflicting inbox package")
        return
    _copy_atomic(archive,dest/"result.zip")
    _copy_atomic(marker_path,ready)


def retry_pending(spool, inbox):
    sent = pending = 0
    for ready in sorted(spool.glob("*/ready.json")):
        try:
            publish_result(ready.parent,inbox)
        except (OSError, ValueError, KeyError, TypeError):
            pending += 1
        else:
            sent += 1
    return sent,pending


def report_screenshot(view):
    """Render only the sanitized report in an isolated, offline browser."""
    import subprocess
    import sys

    try:
        result = subprocess.run(
            [sys.executable,"-B","-m","dev_platformsearcher.result_bundle"],
            input=view.encode("utf-8"),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            timeout=20,check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.stdout.startswith(b"\x89PNG\r\n\x1a\n") else None


if __name__ == "__main__":
    import sys

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-background-networking"])
        page = browser.new_page(offline=True,java_script_enabled=False)
        page.set_content(sys.stdin.buffer.read().decode("utf-8"),timeout=5000)
        sys.stdout.buffer.write(page.screenshot(timeout=5000))
        browser.close()
