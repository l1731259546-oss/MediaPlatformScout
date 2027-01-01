"""Export a shareable report using only structured task diagnostics."""
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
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
    r"navigation_tls_verification_failed|feed_stalled|pagination_cycle|"
    r"collector_no_valid_work_references|invalid_observation_reference)\b")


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
                    if kind in {"started","activity","review","finished","work","page"}:
                        entry = dict(seq=seq,time_ns=ns,kind=kind)
                        entry.update({k:data[k] for k in COUNTS if type(data.get(k)) is int})
                        entry.update({k:data[k] for k, allowed in (
                            ("role",{"collector","reviewer","orchestrator"}),
                            ("action",{"WAITING_FOR_USER","exploring","collecting","reviewing",
                                       "planning","dispatching","stopped","restricted","blocked"}),
                            ("decision",{"通过","不通过"}),("reason",RESULTS))
                                      if isinstance(data.get(k),str) and data[k] in allowed})
                        events.append(entry)
        except (sqlite3.Error, ValueError):
            codes.add("event_log_unavailable")
    codes.update(DIAGNOSTIC_CODES.findall(redact(state.get("diagnostic",""))))
    summary = dict(schema=1, run_id=run_id, task_id=state.get("task_id") or None,
                   created_at=datetime.now(timezone.utc).isoformat(), backend=backend,
                   phase=state["phase"], reason=reason, worker_exit=exit_code,
                   counts=counts, local_final_html=final_exists, diagnostics=sorted(codes),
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
        out.writestr("summary.md", "# 测试结果\n\n" + f"{reason} · {counts}\n")
        out.writestr("html/final.html" if final_exists else "html/partial.html", view)
        out.writestr("logs/events.jsonl", "".join(json.dumps(e,ensure_ascii=False)+"\n" for e in events))
        out.writestr("logs/diagnostics.json", json.dumps(sorted(codes)))
        if image:
            out.writestr("screenshots/report.png",image)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    marker = dict(schema=1,run_id=run_id,file="result.zip",size=archive.stat().st_size,sha256=digest)
    pending = folder/"ready.tmp"
    pending.write_text(json.dumps(marker),encoding="utf-8")
    pending.replace(folder/"ready.json")
    return folder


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
