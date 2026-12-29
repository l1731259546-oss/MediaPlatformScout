"""Task-scoped orchestration with a replayable event stream for independent clients."""
import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass

from .collection import Exploration, Listing
from .collector import create_collector
from .config import RuntimeConfig
from .models import ModelCall
from .observability import TaskTrace
from .review_execution import ReviewExecutor
from .review_replanning import ReviewRecovery
from .reviewer import create_reviewer
from .task_planning import CollectionPlan, TaskPlanner
from .task_state import TaskState
from .work_store import WorkStore


def error_detail(exc: BaseException) -> dict:
    """Root-cause chain for the finished event; unwraps ExceptionGroups.

    Messages are truncated and credential-looking assignments masked so the
    event journal stays readable without leaking secrets.
    """
    import re
    chain = []
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            chain.append({"type": type(current).__name__,
                          "message": f"{len(current.exceptions)} sub-exception(s)"})
            current = current.exceptions[0] if current.exceptions else None
            continue
        message = re.sub(r"(?i)(api[_-]?key|token|password|secret|authorization)\s*[:=]\s*\S+",
                         r"\1=***", str(current))[:500]
        chain.append({"type": type(current).__name__, "message": message})
        current = current.__cause__ or current.__context__
    root = chain[-1] if chain else {"type": type(exc).__name__, "message": ""}
    return {"error": root["type"], "error_message": root["message"],
            "error_chain": chain}


@dataclass(frozen=True)
class Event:
    task_id: str
    sequence: int
    time_ns: int
    kind: str
    data: dict


class Events:
    """One append-only journal per task. Each reader owns its own cursor."""

    def __init__(self, task: TaskState):
        self.task = task

    def _append(self, kind: str, **data) -> Event:
        with self.task.transaction(write=True) as db:
            if kind == "started":
                db.execute("""CREATE TABLE IF NOT EXISTS workflow_events (
                    seq INTEGER PRIMARY KEY, time_ns INTEGER NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL)""")
                if db.execute("SELECT 1 FROM workflow_events LIMIT 1").fetchone():
                    raise RuntimeError("任务已启动，客户端应订阅已有事件")
            now = time.time_ns()
            seq = db.execute("INSERT INTO workflow_events(time_ns,kind,payload) VALUES(?,?,?)",
                             (now, kind, json.dumps(data, ensure_ascii=False))).lastrowid
        return Event(self.task.task_id, seq, now, kind, data)

    def read(self, after: int = 0, limit: int = 256) -> list[Event]:
        if after < 0 or limit < 1:
            raise ValueError("无效游标或批量大小")
        with self.task.transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_events'").fetchone():
                return []
            rows = db.execute("""SELECT seq,time_ns,kind,payload FROM workflow_events
                                 WHERE seq>? ORDER BY seq LIMIT ?""", (after, limit)).fetchall()
        return [Event(self.task.task_id, seq, stamp, kind, json.loads(data))
                for seq, stamp, kind, data in rows]

    async def subscribe(self, after: int = 0, poll: float = .1) -> AsyncIterator[Event]:
        if poll <= 0:
            raise ValueError("订阅间隔必须为正数")
        while True:
            batch = await asyncio.to_thread(self.read, after)
            if not batch:
                if after:
                    previous = await asyncio.to_thread(self.read, after-1, 1)
                    if previous and previous[0].kind == "finished":
                        return
                await asyncio.sleep(poll)
            for event in batch:
                yield event
                after = event.sequence
                if event.kind == "finished":
                    return


@dataclass(frozen=True)
class WaitingForUser:
    reason: str


# A source returns None only when exploration has ended. It owns its browser cursor.
PageSource = Callable[[str], Awaitable[Sequence[Listing] | WaitingForUser | None]]


@dataclass(frozen=True)
class _Dispatch:
    """B11 rechecks the instruction before entering each detail, including mid-page."""
    plan: CollectionPlan
    stopped: Callable[[], bool]

    def __getattr__(self, name):
        return getattr(self.plan, name)

    def collector_instruction(self, task):
        return None if self.stopped() else self.plan.collector_instruction(task)


class Workflow:
    """Single coordinator for one task, independent of the number of connected clients."""

    def __init__(self, store: WorkStore, planner: TaskPlanner, collector,
                 recovery: ReviewRecovery, *, trace: TaskTrace | None = None):
        self.store, self.task = store, store.task
        self.planner, self.collector, self.recovery = planner, collector, recovery
        self.trace = trace
        self.events = Events(self.task)
        self._queue = asyncio.Queue()
        self._feedback = deque()
        self._resume = asyncio.Event()
        self._fetch = None
        self.stopping = False
        self._peak = self._reviewed = self._passed = self._queued = 0

    @classmethod
    def create(cls, task: TaskState, config: RuntimeConfig, *, backend,
               trace: TaskTrace | None = None, on_call: Callable[[ModelCall], None] | None = None):
        store = WorkStore(task)
        collector = create_collector(config.models, backend=backend, on_call=on_call)
        planner = TaskPlanner(config.models, collector=collector, on_call=on_call)
        reviewer = create_reviewer(config.models, on_call=on_call)
        executor = ReviewExecutor(store, reviewer, config.review)
        return cls(store, planner, collector, ReviewRecovery(executor, planner.orchestrator), trace=trace)

    def request_stop(self):
        """Called on the service loop. Let an active detail or review settle."""
        self.stopping = True
        self._resume.set()
        if self._fetch is not None:
            self._fetch.cancel()

    def resume(self):
        self._resume.set()

    def _span(self, name, **labels):
        return self.trace.event(name, **labels) if self.trace else nullcontext()

    def _emit(self, kind, **data):
        p = self.task.progress()
        return self.events._append(kind, version=p.requirement.version, used=p.used,
                                   limit=p.limit, reviewed=self._reviewed, passed=self._passed,
                                   pending=self._queued, peak=self._peak, **data)

    def _activity(self, role, action, **data):
        self._emit("activity", role=role, action=action, **data)

    async def _plan(self, platforms, exclusions):
        self._activity("orchestrator", "planning")
        with self._span("workflow.plan"):
            plan = await self.planner.aplan(self.task, platforms=platforms, exclusions=exclusions)
        self._activity("orchestrator", "dispatching")
        return Exploration(self.store, _Dispatch(plan, lambda: self.stopping), self.collector)

    async def _collect(self, source, platforms, exclusions):
        exploration = None
        while not self.stopping:
            if not self.task.progress().remaining:
                return "budget"
            # Only the producer mutates Exploration, never during its worker thread.
            while self._feedback:
                owner, capture_id = self._feedback.popleft()
                if owner is exploration:
                    change = owner.reviewed(capture_id)
                    if change:
                        self._emit("direction", action=change[0], reason=change[1])
            if exploration is None or exploration.escalated:
                exploration = await self._plan(platforms, exclusions)
            if self.stopping:
                break
            self._activity("collector", "exploring", direction=exploration.direction)
            with self._span("workflow.source"):
                self._fetch = asyncio.ensure_future(source(exploration.direction))
                try:
                    page = await self._fetch
                except asyncio.CancelledError:
                    if not self.stopping or asyncio.current_task().cancelling():
                        raise
                    break
                finally:
                    self._fetch = None
            if self.stopping:
                break
            if page is None:
                return "source_exhausted"
            if isinstance(page, WaitingForUser):
                self._resume.clear()
                self._activity("collector", "WAITING_FOR_USER", reason=page.reason)
                with self._span("workflow.wait_user"):
                    await self._resume.wait()
                continue
            self._activity("collector", "collecting")
            with self._span("workflow.collect"):
                worker = asyncio.create_task(asyncio.to_thread(exploration.collect, page))
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # A thread cannot be cancelled. Settle its writes before the terminal event.
                    await worker
                    raise
            self._emit("page", saved=len(self.store.keys()), candidates=len(result.candidates),
                       action=result.action, reason=result.reason)
            for cap in result.candidates:
                if self.stopping:
                    break
                self._queued += 1
                self._peak = max(self._peak, self._queued)
                self._emit("work", capture_id=cap.id, platform=cap.key.platform,
                           work_id=cap.key.work_id)
                self._queue.put_nowait((exploration, cap.key, cap.id))
            if result.action == "stop":
                return "budget"
        return "terminated"

    async def _review(self):
        while not self.stopping:
            if self._queue.empty():
                self._activity("reviewer", "waiting")
                with self._span("workflow.wait_work"):
                    item = await self._queue.get()
            else:
                item = self._queue.get_nowait()
            if item is None or self.stopping:
                break
            owner, key, capture_id = item
            version = owner.plan.snapshot.requirement.version
            cap = next(c for c in self.store.captures(key) if c.id == capture_id)
            self._activity("reviewer", "reviewing", capture_id=capture_id)
            with self._span("workflow.review", requirement_version=version):
                row = await self.recovery.review(cap, version, trace_id=self._trace_id)
            self._queued -= 1
            self._reviewed += 1
            self._passed += int(row.decision == "通过")
            self._emit("review", capture_id=row.capture_id, platform=key.platform,
                       work_id=key.work_id, review_version=row.version, attempt=row.attempt,
                       decision=row.decision, reason=row.reason, evidence_note=row.evidence_note,
                       exhausted=row.exhausted)
            self._feedback.append((owner, capture_id))
        self._activity("reviewer", "stopped")

    async def run(self, source: PageSource, *, platforms=(), exclusions=()) -> Event:
        """Run inside the caller's TaskTrace.task() when tracing is requested."""
        if self.trace and self.trace.task_id != self.task.task_id:
            raise ValueError("Trace 与任务不匹配")
        self._trace_id = str(self.trace.trace_id) if self.trace and self.trace.trace_id else None
        self._emit("started", trace_id=self._trace_id)
        try:
            with self._span("workflow.orchestrate"):
                async with asyncio.TaskGroup() as group:
                    consumer = group.create_task(self._review())
                    reason = await self._collect(source, tuple(platforms), tuple(exclusions))
                    self._activity("collector", "stopped", reason=reason)
                    self._queue.put_nowait(None)
                    self._activity("orchestrator", "draining")
                    with self._span("workflow.wait_reviews"):
                        await consumer
        except BaseException as exc:
            self._emit("finished", reason="cancelled" if isinstance(exc, asyncio.CancelledError)
                       else "failed", **error_detail(exc))
            raise
        return self._emit("finished", reason="terminated" if self.stopping else reason)
