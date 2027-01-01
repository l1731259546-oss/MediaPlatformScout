"""Reserve a request before dispatch. Fail closed on conflicts or database errors."""
import os
import sqlite3
import threading
import time
from contextlib import closing

from .runtime import BUNDLE, location

exhausted = threading.Event()
denied = threading.Event()
demo_handler = None


class Budget:
    def __init__(self):
        value = os.environ.get("MPS_MODEL_LIMIT","")
        if value == "unlimited":
            self.limit = None
        else:
            if not value.isascii() or not value.isdecimal() or len(value)>19:
                raise ValueError("MPS_MODEL_LIMIT 需要正整数或 unlimited")
            self.limit = int(value)
            if not 0 < self.limit <= 2**63-1:
                raise ValueError("MPS_MODEL_LIMIT 需要正整数或 unlimited")
        self.name = os.environ.get("MPS_BUDGET_ID", "default").strip()
        if not self.name:
            raise ValueError("预算批次不能为空")
        self.path = location("data")/"requests-v1.sqlite3"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS budgets(id TEXT PRIMARY KEY, cap INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT, n INTEGER, role TEXT, ts INTEGER, PRIMARY KEY(id,n))")
            db.execute("INSERT OR IGNORE INTO budgets VALUES (?,?)", (self.name,self.limit))
            if db.execute("SELECT cap FROM budgets WHERE id=?", (self.name,)).fetchone()[0] != self.limit:
                raise ValueError("同一 MPS_BUDGET_ID 的上限不能修改")

    def count(self, db):
        return db.execute("SELECT COALESCE(MAX(n),0) FROM requests WHERE id=?", (self.name,)).fetchone()[0]

    def used(self):
        with closing(sqlite3.connect(self.path)) as db:
            return self.count(db)

    def reserve(self, role):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            n = self.count(db) + 1
            if self.limit is not None and n > self.limit:
                denied.set()
                exhausted.set()
                raise RuntimeError("model_limit")
            db.execute("INSERT INTO requests VALUES (?,?,?,?)", (self.name,n,role,time.time_ns()))
        if n == self.limit:
            exhausted.set()


def clients(provider, role):
    if demo_handler is None and "MPS_MODEL_LIMIT" not in os.environ:
        if BUNDLE.exists():
            raise ValueError("已安装版本必须配置 MPS_MODEL_LIMIT")
        return {}
    if provider != "openai":
        raise ValueError("额度拦截目前仅支持 openai: 兼容端点")
    import httpx2 as http
    if demo_handler:
        options = dict(transport=http.MockTransport(demo_handler), trust_env=False)
    else:
        budget = Budget()
        def check(request):
            budget.reserve(role)
        async def async_check(request):
            check(request)
        options = dict(event_hooks={"request":[check]})
    sync = http.Client(**options)
    if not demo_handler:
        options = dict(event_hooks={"request":[async_check]})
    return dict(http_client=sync, http_async_client=http.AsyncClient(**options), max_retries=0)
