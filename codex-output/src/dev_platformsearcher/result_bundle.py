"""Export a shareable report using only structured task diagnostics."""
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
import shutil
from tempfile import NamedTemporaryFile
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timezone

from .diagnostics import redact

COUNTS = ("used", "limit", "pending", "reviewed", "passed", "version")
RESULTS = {"budget", "source_exhausted", "terminated", "cancelled", "failed",
           "navigation_blocked", "access_restricted", "model_limit"}
DIAGNOSTIC_CODES = re.compile(
    r"\b(?:http_[1-5][0-9]{2}|ERR_[A-Z_]+|document_commit|document_readiness|"
    r"navigation_tls_verification_failed|navigation_http_(?:None|[1-5][0-9]{2})|feed_stalled|pagination_cycle|"
    r"collector_no_valid_work_references|invalid_observation_reference|"
    r"driver_(?:connect|command|shutdown)_timeout|dispatch_timeout_[a-z_]+|driver_disconnected|driver_pipe_closed|invalid_driver_output|IPCResponseTimeout|ConnectionResetError|BrokenPipeError|ConnectionError|TimeoutError)\b")


ERROR_TYPE = re.compile(r"[A-Za-z_]\w{0,79}",re.ASCII)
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
    return dict(type=kind,stage=data.get("error_stage") if data.get("error_stage") in STAGES else None,
                stack=[frame for frame in stack[-32:] if STACK_FRAME.fullmatch(frame)],
                chain=[entry["type"] for entry in chain[:10]
                       if ERROR_TYPE.fullmatch(entry.get("type",""))])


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
    if task_dir:
        db = Path(task_dir)/"task.sqlite3"
        try:
            with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
                for seq, ns, kind, payload in conn.execute(
                    "SELECT seq,time_ns,kind,payload FROM workflow_events ORDER BY seq LIMIT 10000"
                ):
                    data = json.loads(payload)
                    # Only retain fixed-format codes. The original text may contain
                    # page content, arbitrary PII or paths which regex cannot sanitize.
                    for field in ("error_message","reason"):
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
                    if kind in {"started","activity","review","finished","work","page"}:
                        entry = dict(seq=seq,time_ns=ns,kind=kind)
                        entry.update({k:data[k] for k in COUNTS if type(data.get(k)) is int})
                        entry.update({k:data[k] for k, allowed in (
                            ("role",{"collector","reviewer","orchestrator"}),
                            ("action",{"WAITING_FOR_USER","exploring","collecting","reviewing",
                                       "planning","dispatching","stopped","restricted","blocked","detail_skipped",
                                       "validation_retry","validation_recovery"}),
                            ("decision",{"通过","不通过"}),("reason",RESULTS))
                                      if isinstance(data.get(k),str) and data[k] in allowed})
                        if entry.get("action")=="detail_skipped":
                            entry["diagnostic_codes"] = DIAGNOSTIC_CODES.findall(redact(data.get("reason","")))
                        if entry.get("action") in ("validation_retry","validation_recovery"):
                            code = data.get("diagnostic_code")
                            if isinstance(code,str) and COLLECTOR_CODE.fullmatch(code):
                                entry["diagnostic_codes"] = [code]
                                codes.add(code)
                        events.append(entry)
        except (sqlite3.Error, ValueError):
            codes.add("event_log_unavailable")
    codes.update(DIAGNOSTIC_CODES.findall(redact(state.get("diagnostic",""))))
    if reason in ("navigation_blocked","access_restricted"):
        failure = blocker or failure or dict(type="BlockWithoutDiagnostic",stage=None,stack=[],chain=[])
    if reason=="failed" and not failure:
        failure = dict(type="WorkerExitWithoutException" if exit_code else "FailureWithoutException",
                       stage=None,stack=[],chain=[])
    diagnostic = dict(codes=sorted(codes),failure=failure)
    summary = dict(schema=1, run_id=run_id, task_id=state.get("task_id") or None,
                   created_at=datetime.now(timezone.utc).isoformat(), backend=backend,
                   phase=state["phase"], reason=reason, worker_exit=exit_code,
                   counts=counts, local_final_html=final_exists, diagnostics=sorted(codes), failure=failure, completion_reviews=completion,
                   omissions=["原始网页截图、作品图像、完整网址及原始文本留在本机"])
    # Build a passive HTML summary. The original report may embed private
    # images or unrecognized personal information, so never copy it wholesale.
    body = html.escape(json.dumps(summary,ensure_ascii=False,indent=2))
    view = ('<!doctype html><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">'
            f'<title>MediaScout 测试报告</title><h1>MediaScout 测试报告</h1><pre>{body}</pre>')
    image = screenshot(view) if screenshot else None
    if not image:
        summary["omissions"].append("脱敏报告截图不可用")
    archive = folder/"result.zip"
    with zipfile.ZipFile(archive,"w",compression=zipfile.ZIP_DEFLATED) as out:
        out.writestr("manifest.json", json.dumps(summary,ensure_ascii=False,indent=2))
        markdown = "# 测试结果\n\n" + f"{reason} · {counts}\n"
        if failure:
            markdown += f"\n## 失败诊断\n\n异常类型：{failure['type']}\n"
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
        out.writestr("html/final.html" if final_exists else "html/partial.html", view)
        out.writestr("logs/events.jsonl", "".join(json.dumps(e,ensure_ascii=False)+"\n" for e in events))
        out.writestr("logs/diagnostics.json", json.dumps(diagnostic,ensure_ascii=False,indent=2))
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
