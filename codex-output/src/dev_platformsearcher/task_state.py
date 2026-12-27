"""Persistent, task-local requirements and unique detail visits."""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from uuid import UUID, uuid4


class BudgetExhausted(RuntimeError):
    """No new work may enter the task's visited set."""


def _text(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}不能为空")
    return value.strip()


def _limit(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("浏览上限应为非负整数，且不超过 SQLite 整数范围")
    return value


@dataclass(frozen=True, slots=True)
class WorkKey:
    platform: str
    work_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "platform", _text(self.platform, "平台").casefold())
        object.__setattr__(self, "work_id", _text(self.work_id, "作品 ID"))


@dataclass(frozen=True, slots=True)
class Requirement:
    version: int
    text: str


@dataclass(frozen=True, slots=True)
class Progress:
    task_id: str
    requirement: Requirement
    limit: int
    used: int

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


_SCHEMA = """
CREATE TABLE requirements (
    version INTEGER PRIMARY KEY,
    description TEXT NOT NULL
);
CREATE TABLE budgets (
    revision INTEGER PRIMARY KEY,
    browse_limit INTEGER NOT NULL CHECK (browse_limit >= 0),
    used_at_change INTEGER NOT NULL,
    version INTEGER NOT NULL REFERENCES requirements(version)
);
CREATE TABLE visits (
    sequence INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    work_id TEXT NOT NULL,
    version INTEGER NOT NULL REFERENCES requirements(version),
    UNIQUE(platform, work_id)
);
"""


@dataclass(frozen=True, slots=True)
class TaskState:
    """A reopenable task handle. Each operation owns its connection and transaction."""

    directory: Path

    @classmethod
    def create(cls, root: Path, requirement: str, limit: int) -> "TaskState":
        description = _text(requirement, "需求")
        limit = _limit(limit)
        task = cls(Path(root).resolve() / uuid4().hex)
        task.directory.mkdir(parents=True, mode=0o700)
        db = sqlite3.connect(task.database)
        try:
            with db:
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                db.execute("INSERT INTO requirements VALUES (1, ?)", (description,))
                db.execute("INSERT INTO budgets VALUES (1, ?, 0, 1)", (limit,))
        finally:
            db.close()
        return task

    @classmethod
    def open(cls, root: Path, task_id: str) -> "TaskState":
        if not isinstance(task_id, str) or UUID(task_id).hex != task_id:
            raise ValueError("无效任务 ID")
        task = cls(Path(root).resolve() / task_id)
        if not task.database.is_file():
            raise FileNotFoundError(task_id)
        return task

    @property
    def task_id(self) -> str:
        return self.directory.name

    @property
    def database(self) -> Path:
        return self.directory / "task.sqlite3"

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Use the same task database for related storage operations."""
        mode = "rw" if write else "ro"
        db = sqlite3.connect(f"{self.database.as_uri()}?mode={mode}", uri=True)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def _progress(self, db: sqlite3.Connection) -> Progress:
        version, text, limit, used = db.execute(
            """SELECT version, description,
                      (SELECT browse_limit FROM budgets ORDER BY revision DESC LIMIT 1),
                      (SELECT count(*) FROM visits)
               FROM requirements ORDER BY version DESC LIMIT 1"""
        ).fetchone()
        return Progress(self.task_id, Requirement(version, text), limit, used)

    def progress(self) -> Progress:
        with self.transaction() as db:
            return self._progress(db)

    def requirements(self) -> tuple[Requirement, ...]:
        with self.transaction() as db:
            rows = db.execute("SELECT version, description FROM requirements ORDER BY version")
            return tuple(Requirement(*row) for row in rows)

    def visited(self) -> tuple[WorkKey, ...]:
        with self.transaction() as db:
            rows = db.execute("SELECT platform, work_id FROM visits ORDER BY sequence")
            return tuple(WorkKey(*row) for row in rows)

    def revise(self, requirement: str) -> Progress:
        """Append a complete replacement requirement. A replay is a no-op."""
        text = _text(requirement, "需求")
        with self.transaction(write=True) as db:
            current = self._progress(db)
            if current.requirement.text == text:
                return current
            db.execute("INSERT INTO requirements(description) VALUES (?)", (text,))
            return self._progress(db)

    def change_budget(self, *, limit: int | None = None, delta: int | None = None) -> Progress:
        """Set the cap or adjust it relative to the current cap, never erase visits."""
        if (limit is None) == (delta is None):
            raise ValueError("请指定浏览上限或调整量中的一项")
        if delta is not None and type(delta) is not int:
            raise ValueError("预算调整量应为整数")
        with self.transaction(write=True) as db:
            current = self._progress(db)
            new_limit = _limit(limit if limit is not None else current.limit + delta)
            if new_limit != current.limit:
                db.execute(
                    "INSERT INTO budgets(browse_limit, used_at_change, version) VALUES (?, ?, ?)",
                    (new_limit, current.used, current.requirement.version),
                )
            return self._progress(db)

    def enter_detail(self, work: WorkKey) -> Progress:
        """Record confirmed entry only. Previews and reviews use progress().

        The caller must check remaining before opening new details. This transaction
        also serializes concurrent reports and protects the last unit of budget.
        """
        if not isinstance(work, WorkKey):
            raise TypeError("作品身份必须为 WorkKey")
        with self.transaction(write=True) as db:
            current = self._progress(db)
            identity = (work.platform, work.work_id)
            if db.execute("SELECT 1 FROM visits WHERE platform=? AND work_id=?", identity).fetchone():
                return current
            if current.remaining == 0:
                raise BudgetExhausted("浏览额度已耗尽")
            db.execute(
                "INSERT INTO visits(platform, work_id, version) VALUES (?, ?, ?)",
                (*identity, current.requirement.version),
            )
            return self._progress(db)
