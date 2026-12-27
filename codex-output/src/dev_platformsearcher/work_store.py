"""Task-local original captures, relative media references and review history."""

import hashlib
import io
import json
import os
import re
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Literal
from uuid import uuid4

from .task_state import TaskState, WorkKey

Decision = Literal["通过", "不通过"]
MAX_ATTEMPTS = 3

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS captures (
        id INTEGER PRIMARY KEY, platform TEXT NOT NULL, work_id TEXT NOT NULL,
        source TEXT NOT NULL, metadata TEXT NOT NULL, missing TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(id, platform, work_id)
    )""",
    "CREATE INDEX IF NOT EXISTS capture_key ON captures(platform, work_id, id)",
    """CREATE TABLE IF NOT EXISTS media (
        ref TEXT PRIMARY KEY, capture_id INTEGER NOT NULL REFERENCES captures(id),
        position INTEGER NOT NULL, kind TEXT NOT NULL, mime TEXT NOT NULL,
        size INTEGER NOT NULL, sha256 TEXT NOT NULL,
        UNIQUE(capture_id, position)
    )""",
    """CREATE TABLE IF NOT EXISTS review_attempts (
        platform TEXT NOT NULL, work_id TEXT NOT NULL,
        version INTEGER NOT NULL REFERENCES requirements(version),
        attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3),
        capture_id INTEGER NOT NULL, decision TEXT, reason TEXT NOT NULL,
        evidence_note TEXT NOT NULL, error TEXT, trace_id TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(platform, work_id, version, attempt),
        FOREIGN KEY(capture_id, platform, work_id) REFERENCES captures(id, platform, work_id),
        CHECK((decision IS NULL AND error IS NOT NULL) OR
              (decision IS NOT NULL AND decision IN ('通过','不通过') AND error IS NULL))
    )""",
)


@dataclass(frozen=True, slots=True)
class MediaInput:
    kind: str
    mime: str
    content: bytes | BinaryIO  # caller retains ownership of any stream


@dataclass(frozen=True, slots=True)
class MediaRef:
    ref: str
    kind: str
    mime: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class Capture:
    id: int
    key: WorkKey
    source: str
    metadata: dict
    missing: tuple[str, ...]
    media: tuple[MediaRef, ...]


@dataclass(frozen=True, slots=True)
class ReviewAttempt:
    version: int
    attempt: int
    capture_id: int
    decision: Decision | None
    reason: str
    evidence_note: str
    error: str | None
    trace_id: str | None

    @property
    def exhausted(self) -> bool:
        return self.error is not None and self.attempt == MAX_ATTEMPTS


def _required(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}不能为空")
    return value.strip()


class WorkStore:
    """Append originals and review events independently within one task."""

    def __init__(self, task: TaskState):
        self.task = task
        with task.transaction(write=True) as db:
            for statement in _SCHEMA:
                db.execute(statement)

    def _path(self, ref: str) -> Path:
        if not isinstance(ref, str) or not re.fullmatch(r"media/[0-9a-f]{32}", ref):
            raise ValueError("无效媒体引用")
        path = self.task.directory / ref
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("媒体路径不能为符号链接")
        return path

    def _write(self, item: MediaInput, cleanup: ExitStack) -> MediaRef:
        kind = _required(item.kind, "媒体类型")
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", item.mime, re.ASCII):
            raise ValueError("无效媒体 MIME 类型")
        ref = f"media/{uuid4().hex}"
        path = self._path(ref)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        stream = io.BytesIO(item.content) if isinstance(item.content, bytes) else item.content
        digest = hashlib.sha256()
        with path.open("xb") as output:
            cleanup.callback(path.unlink, missing_ok=True)
            while chunk := stream.read(1024 * 1024):
                output.write(chunk)
                digest.update(chunk)
            size = output.tell()
            if not size:
                raise ValueError("空媒体应记录为缺失材料")
            output.flush()
            os.fsync(output.fileno())
        return MediaRef(ref, kind, item.mime, size, digest.hexdigest())

    def save(self, key: WorkKey, source: str, *, metadata: dict | None = None,
             missing: Iterable[str] = (), media: Iterable[MediaInput] = ()) -> Capture:
        """Append a capture, retaining earlier evidence even for the same work."""
        source = _required(source, "来源")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("元数据必须是 JSON 对象")
        if isinstance(missing, str):
            raise ValueError("缺失信息应为字符串序列")
        gaps = tuple(_required(item, "缺失信息") for item in missing)
        encoded = json.dumps(metadata or {}, ensure_ascii=False, allow_nan=False)
        # Copy large files before taking the SQLite writer lock. Expose only
        # committed references. A failed write removes only its own new files.
        with ExitStack() as cleanup:
            refs = tuple(self._write(item, cleanup) for item in media)
            with self.task.transaction(write=True) as db:
                capture_id = db.execute(
                    "INSERT INTO captures(platform,work_id,source,metadata,missing) VALUES (?,?,?,?,?)",
                    (key.platform, key.work_id, source, encoded, json.dumps(gaps)),
                ).lastrowid
                db.executemany(
                    "INSERT INTO media(ref,capture_id,position,kind,mime,size,sha256) VALUES (?,?,?,?,?,?,?)",
                    ((m.ref, capture_id, i, m.kind, m.mime, m.size, m.sha256)
                     for i, m in enumerate(refs)),
                )
            cleanup.pop_all()
        return Capture(capture_id, key, source, json.loads(encoded), gaps, refs)

    def captures(self, key: WorkKey) -> tuple[Capture, ...]:
        with self.task.transaction() as db:
            rows = db.execute(
                "SELECT id,source,metadata,missing FROM captures WHERE platform=? AND work_id=? ORDER BY id",
                (key.platform, key.work_id),
            )
            result = []
            for capture_id, source, metadata, missing in rows:
                media = db.execute(
                    "SELECT ref,kind,mime,size,sha256 FROM media WHERE capture_id=? ORDER BY position",
                    (capture_id,),
                )
                result.append(Capture(capture_id, key, source, json.loads(metadata),
                                      tuple(json.loads(missing)), tuple(MediaRef(*m) for m in media)))
            return tuple(result)

    def keys(self) -> tuple[WorkKey, ...]:
        with self.task.transaction() as db:
            rows = db.execute("SELECT platform,work_id FROM captures GROUP BY platform,work_id ORDER BY min(id)")
            return tuple(WorkKey(*row) for row in rows)

    def open_media(self, ref: str) -> BinaryIO:
        """Open a registered file for streaming. The caller closes the returned handle."""
        path = self._path(ref)
        with self.task.transaction() as db:
            row = db.execute("SELECT size FROM media WHERE ref=?", (ref,)).fetchone()
        if row is None:
            raise FileNotFoundError(ref)
        stream = path.open("rb")
        if os.fstat(stream.fileno()).st_size != row[0]:
            stream.close()
            raise OSError("媒体大小与记录不符")
        return stream

    def record_review(self, key: WorkKey, version: int, *, capture_id: int,
                      decision: Decision | None = None, reason: str = "",
                      evidence_note: str = "", error: str | None = None,
                      trace_id: str | None = None) -> ReviewAttempt:
        """Append a decision or sanitized technical failure, never both."""
        if type(version) is not int or version < 1 or type(capture_id) is not int or capture_id < 1:
            raise ValueError("版本和材料编号应为正整数")
        if not isinstance(evidence_note, str) or not isinstance(reason, str):
            raise ValueError("审核理由及证据提示应为文本")
        if trace_id is not None:
            trace_id = _required(trace_id, "Trace ID")
        if error is None:
            if decision not in ("通过", "不通过"):
                raise ValueError("审核结论应为通过或不通过")
            reason = _required(reason, "审核理由")
        else:
            error = _required(error, "技术异常")
            if decision is not None or reason:
                raise ValueError("技术异常不能同时记录业务判定")
        identity = (key.platform, key.work_id, version)
        with self.task.transaction(write=True) as db:
            previous = db.execute(
                """SELECT attempt,decision FROM review_attempts
                   WHERE platform=? AND work_id=? AND version=? ORDER BY attempt DESC LIMIT 1""",
                identity,
            ).fetchone()
            if previous and (previous[1] is not None or previous[0] >= MAX_ATTEMPTS):
                raise ValueError("该作品在此版本已判定或已耗尽尝试次数")
            attempt = previous[0] + 1 if previous else 1
            db.execute(
                """INSERT INTO review_attempts(platform,work_id,version,attempt,capture_id,
                   decision,reason,evidence_note,error,trace_id) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (*identity, attempt, capture_id, decision, reason, evidence_note, error, trace_id),
            )
        return ReviewAttempt(version, attempt, capture_id, decision, reason, evidence_note, error, trace_id)

    def reviews(self, key: WorkKey, version: int | None = None) -> tuple[ReviewAttempt, ...]:
        sql = """SELECT version,attempt,capture_id,decision,reason,evidence_note,error,trace_id
                 FROM review_attempts WHERE platform=? AND work_id=?"""
        args = (key.platform, key.work_id)
        if version is not None:
            sql += " AND version=?"
            args += (version,)
        with self.task.transaction() as db:
            rows = db.execute(sql + " ORDER BY version,attempt", args)
            return tuple(ReviewAttempt(*row) for row in rows)
