"""Transport-neutral commands on the workflow owner's asyncio loop."""
import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from .deduplication import deduplicate
from .task_state import BudgetExhausted, WorkKey
from .workflow import Event, PageSource, WaitingForUser, Workflow, error_detail


@dataclass(frozen=True)
class Revision:
    requirement: str
    history: Literal["all"] | tuple[WorkKey, ...]
    platforms: tuple[str, ...]
    exclusions: tuple[str, ...]
    fields: tuple[str, ...]


def _names(values):
    if isinstance(values, str):
        raise ValueError("请提供字段或范围列表")
    items = tuple(values)
    if any(not isinstance(v, str) or not v.strip() for v in items):
        raise ValueError("字段或范围不能为空")
    return tuple(dict.fromkeys(v.strip() for v in items))


class _StoredEvidence:
    """Annotate missing requested fields in memory without altering the original."""
    def __init__(self, recovery):
        self.delegate = recovery
        self.required = ()

    async def review(self, cap, version, *, trace_id):
        gaps = tuple(f"未取得 {name}" for name in self.required
                     if cap.metadata.get(name) is None and not any(m.kind == name for m in cap.media))
        if gaps:
            cap = replace(cap, missing=tuple(dict.fromkeys(cap.missing + gaps)))
        return await self.delegate.review(cap, version, trace_id=trace_id)


class Intervention(Workflow):
    """Create via Intervention.create. Commands return events, never read a terminal."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.recovery = _StoredEvidence(self.recovery)
        self._running = self._terminated = False
        self._pending_change = None
        self._history = ()
        self._platforms = self._exclusions = self._fields = ()
        self._blocked = None

    def query(self) -> dict:
        progress = self.task.progress()
        return dict(task_id=progress.task_id, version=progress.requirement.version,
                    requirement=progress.requirement.text, used=progress.used, limit=progress.limit,
                    remaining=progress.remaining, saved=len(self.store.keys()), pending=self._queued,
                    reviewed=self._reviewed, passed=self._passed, running=self._running,
                    terminating=self._terminated, changing=self._pending_change is not None,
                    waiting=self._blocked.reason if self._blocked else None)

    def _active(self):
        if not self._running or self._terminated:
            raise RuntimeError("任务未运行或已请求终止")

    def change_budget(self, *, limit=None, delta=None) -> Event:
        self._active()
        progress = self.task.change_budget(limit=limit, delta=delta)
        if not progress.remaining:
            self._resume.set()
            if self._fetch:
                self._fetch.cancel()
        return self._emit("budget_changed", remaining=progress.remaining)

    def revise(self, requirement: str, *, history: Literal["all"] | Iterable[WorkKey],
               platforms=None, exclusions=None, fields=()) -> Event:
        """Submit a complete replacement. A caller chooses which stored works to revisit."""
        self._active()
        if self._pending_change:
            raise RuntimeError("上一项修改尚未生效")
        if not isinstance(requirement, str) or not requirement.strip():
            raise ValueError("请提供完整需求")
        if history != "all":
            if isinstance(history, str):
                raise ValueError("复审范围应为 all 或作品身份列表")
            history = tuple(dict.fromkeys(history))
            if history and not set(history).issubset(self.store.keys()):
                raise ValueError("复审作品未落盘")
        change = Revision(requirement.strip(), history,
                          self._platforms if platforms is None else _names(platforms),
                          self._exclusions if exclusions is None else _names(exclusions),
                          _names(fields))
        if change.requirement == self.task.progress().requirement.text:
            if (change.platforms, change.exclusions, change.fields) != (
                    self._platforms, self._exclusions, self._fields):
                raise ValueError("变更范围或字段时请同步更新完整需求")
            return self._emit("unchanged")
        event = self._emit("change_requested", history="all" if history=="all" else len(history))
        self._pending_change = (event.sequence, change)
        # Interrupt the current phase, not the task. An in-flight review retains its version.
        super().request_stop()
        return event

    def terminate(self) -> Event:
        self._active()
        self._terminated = True
        self._pending_change = None
        super().request_stop()
        return self._emit("termination_requested")

    def request_stop(self):
        self.terminate()

    def resume(self):
        self._active()
        self._blocked = None
        super().resume()

    def _apply(self):
        request, change = self._pending_change
        previous = self.task.progress()
        current = self.task.revise(change.requirement)
        self._platforms, self._exclusions = change.platforms, change.exclusions
        self._fields, self._history = change.fields, change.history
        self._pending_change = None
        self.stopping = False
        abandoned = self._queued
        self._queue = asyncio.Queue()
        self._feedback.clear()
        self._queued = self._reviewed = self._passed = 0
        self._emit("requirement_changed", request=request, previous=previous.requirement.version,
                   remaining=current.remaining, previous_pending=abandoned)

    async def _plan(self, platforms, exclusions):
        owner = await super()._plan(platforms, exclusions)
        common = {"platform","work_id","source","metadata","title","description","missing"}
        self.recovery.required = tuple(sorted((set(owner.plan.fields)-common) | set(self._fields)))
        if self._history and not self.stopping:
            selected, self._history = self._history, ()
            keys = None if selected=="all" else set(selected)
            with self._span("workflow.history"):
                groups = (await asyncio.to_thread(deduplicate, self.store)).groups
                for group in groups:
                    if self.stopping:
                        break
                    cap = group.representative
                    if keys is not None:
                        member = next((m for m in group.members if m.key in keys), None)
                        if member is None:
                            continue
                        if member.key != cap.key:
                            cap = self.store.captures(member.key)[-1]
                    self._queued += 1
                    self._peak = max(self._peak, self._queued)
                    self._emit("work", capture_id=cap.id, platform=cap.key.platform,
                               work_id=cap.key.work_id, historical=True)
                    self._queue.put_nowait((owner,cap.key,cap.id))
                    await asyncio.sleep(0)
        return owner

    async def _phase(self, source):
        async def fetch(direction):
            if not self._blocked:
                page = await source(direction)
                if isinstance(page, WaitingForUser):
                    self._blocked = page
                return page
            return self._blocked

        async with asyncio.TaskGroup() as group:
            consumer = group.create_task(self._review())
            try:
                if self._history and not self.task.progress().remaining:
                    await self._plan(self._platforms, self._exclusions)
                reason = await self._collect(fetch, self._platforms, self._exclusions)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or self.task.progress().remaining:
                    raise
                reason = "budget"
            except BudgetExhausted:
                reason = "budget"
            if not self.task.progress().remaining and not self.stopping:
                reason = "budget"
            self._activity("collector","stopped",reason="changing" if self._pending_change else reason)
            self._queue.put_nowait(None)
            self._activity("orchestrator","draining")
            with self._span("workflow.wait_reviews"):
                await consumer
        return reason

    async def run(self, source: PageSource, *, platforms=(), exclusions=()) -> Event:
        if self._running or (self.trace and self.trace.task_id != self.task.task_id):
            raise RuntimeError("重复运行或 Trace 任务不匹配")
        self._platforms, self._exclusions = _names(platforms), _names(exclusions)
        self._trace_id = str(self.trace.trace_id) if self.trace and self.trace.trace_id else None
        from .quota import denied, exhausted as model_limit
        self._emit("started", trace_id=self._trace_id)
        self._running = True
        try:
            with self._span("workflow.orchestrate"):
                while True:
                    reason = await self._phase(source)
                    if self._terminated:
                        reason = "terminated"
                        break
                    if self._pending_change:
                        self._apply()
                    elif reason != "budget" or not self.task.progress().remaining:
                        break
                    # A budget increase during drain may reopen collection.
        except BaseException as exc:
            if denied.is_set() and isinstance(exc,Exception):
                return self._emit("finished", reason="model_limit")
            self._emit("finished",reason="cancelled" if isinstance(exc,asyncio.CancelledError)
                       else "failed",**error_detail(exc))
            raise
        finally:
            self._running = False
        return self._emit("finished",reason="model_limit" if model_limit.is_set() else reason)
