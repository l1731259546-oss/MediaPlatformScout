"""Strict read-only check for one uninterrupted, single-version image collection."""
import argparse
import base64
from contextlib import closing
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
import sqlite3


def check(root, render, limit):
    with closing(sqlite3.connect((root/"task.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        rows = [(k,json.loads(p)) for k,p in db.execute(
            "SELECT kind,payload FROM workflow_events ORDER BY seq")]
        kind,end = rows[-1]
        assert kind=="finished" and end["reason"] in ("budget","source_exhausted"), "abnormal end"
        assert end["version"]==1 and end["limit"]==limit and end["pending"]==0, "unexpected protocol"
        actions = {(p["role"],p["action"]) for k,p in rows if k=="activity"}
        assert {("orchestrator","planning"),("collector","collecting"),("reviewer","reviewing")} <= actions
        assert not any(a in ("WAITING_FOR_USER","restricted") for _,a in actions), "manual interruption or access restriction"
        assert not any(p.get("error") or p.get("error_chain") for _,p in rows), "event error"
        assert not db.execute("SELECT 1 FROM review_attempts WHERE error IS NOT NULL OR attempt>1").fetchone(), "review retry"
        reviews = [p for k,p in rows if k=="review"]
        assert 0 < end["used"] == end["reviewed"] == len(reviews) <= limit, "incomplete review"
        assert len({p["work_id"] for p in reviews})==len(reviews), "duplicate"
        for table in ("visits","captures","review_attempts"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]==len(reviews), table
        final = (root/"final.html").read_bytes()
        assert (root/"live.html").read_bytes()==final, "stale live page"
        html = final.decode()
        assert 'http-equiv="refresh"' not in html
        cards = re.findall(r"<article>(.*?)</article>",html,re.S)
        assert 0 < len(cards)==end["passed"] and f"入选作品 · {len(cards)}</h1>" in html, "empty/count"
        remaining = cards.copy()
        for p in reviews:
            assert p["decision"] in ("通过","不通过") and p["reason"].strip() and not p["exhausted"]
            url,meta,ref,digest = db.execute("""SELECT source,metadata,ref,sha256 FROM captures
                JOIN media ON capture_id=captures.id WHERE captures.id=? AND work_id=?
                AND kind IN ('image','frame','cover') AND mime='image/png' ORDER BY position LIMIT 1""",
                (p["capture_id"],p["work_id"])).fetchone()
            assert url.startswith(("https://","http://")), "unexpected source"
            assert re.fullmatch(r"media/[0-9a-f]{32}",ref)
            raw = (root/ref).read_bytes()
            assert sha256(raw).hexdigest()==digest and raw.startswith(b"\x89PNG\r\n\x1a\n"), "media"
            found = [c for c in cards if f'href="{escape(url)}"' in c]
            if p["decision"]=="不通过":
                assert not found, "rejected work delivered"
                continue
            assert len(found)==1, "missing/duplicate source"
            card, = found
            remaining.remove(card)
            title = json.loads(meta).get("title") or p["work_id"]
            assert f"<h2>{escape(title)}</h2>" in card and f'<p>{escape(p["reason"])}</p>' in card
            assert f'src="data:image/png;base64,{base64.b64encode(raw).decode()}"' in card, "image mismatch"
        assert not remaining
    if render:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True,java_script_enabled=False)
            for name in ("live.html","final.html"):
                page.goto((root/name).resolve().as_uri())
                images = page.locator("article img")
                assert images.count()==len(cards)
                for image in images.all():
                    assert image.is_visible() and image.evaluate("img => img.complete && img.naturalWidth > 0")
            browser.close()
    print("PASS",root.name,end["reason"],"reviewed",len(reviews),"cards",len(cards),"render",render)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task",type=Path)
    parser.add_argument("--render",action="store_true",help="also decode images in offline Chromium")
    parser.add_argument("--limit", type=int, default=15)
    args = parser.parse_args()
    if not __debug__:
        parser.error("checks require Python without -O")
    check(args.task,args.render,args.limit)
