"""Task-scoped LangSmith tracing. Only business boundaries need explicit spans."""

import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event
from typing import Any, Literal
from uuid import UUID

from langsmith import Client, trace, tracing_context
from langsmith.run_helpers import get_current_run_tree

from .config import LangSmithConfig, load_langsmith_config


_log = logging.getLogger(__name__)
_LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,95}")
_FIELDS = {
    "task_id", "test_id", "module_id", "agent_role", "backend", "work_id",
    "requirement_version", "attempt", "skill_name", "git_commit", "experiment_id",
    "ls_provider", "ls_model_name", "ls_model_type",
}
_TOKEN_FIELDS = {
    "input_tokens", "output_tokens", "total_tokens", "prompt_tokens",
    "completion_tokens",
}


def _label(value: object) -> bool:
    return (
        isinstance(value, str)
        and _LABEL.fullmatch(value) is not None
        and not value.lower().startswith(("sk-", "lsv2_", "ls__", "bearer", "ghp_"))
    )


_SECRET_FIELD = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"authorization|cookie|password|secret|private[_-]?key|access[_-]?key|token)$", re.I
)
_SECRET_TEXT = re.compile(
    r"(?i)\b(?:sk-|lsv2_|ls__|ghp_)[a-z0-9_.-]+|"
    r"\b(?:bearer|basic)\s+[^\s,;\"']+|"
    r"""\b(?:[\w-]*api[_-]?key|access[_-]?token|password|secret|token)["']?\s*[:=]\s*["']?[^\s,;&"'}]+"""
)


def _scrub(data: Any) -> Any:
    """Scrub credentials in SDK-serialized messages without mutating agent state."""
    secrets = sorted(
        {v for k, v in os.environ.items() if v and _SECRET_FIELD.search(k)},
        key=len,
        reverse=True,
    )

    def clean(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, "[redacted]")
        return _SECRET_TEXT.sub("[redacted]", text)

    def visit(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                clean(k): "[redacted]" if _SECRET_FIELD.search(k) else visit(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [visit(v) for v in value]
        return clean(value) if isinstance(value, str) else value

    return visit(data)


def _safe_run(fields: dict[str, Any]) -> dict[str, Any]:
    # RunTree passes attachments, tool events and errors outside inputs/outputs.
    safe = {
        k: fields[k] for k in (
            "id", "trace_id", "parent_run_id", "dotted_order", "start_time",
            "end_time", "session_id", "session_name", "project_name", "status",
            "run_type", "inputs", "outputs",
        ) if k in fields
    }
    if fields.get("name") is not None:
        safe["name"] = _scrub(fields["name"]) if _label(fields["name"]) else "operation"
    if fields.get("error"):
        safe["error"] = "Execution failed (details withheld)"
    metadata = (fields.get("extra") or {}).get("metadata") or {}
    public = {
        k: v for k, v in metadata.items()
        if k in _FIELDS and (isinstance(v, int) or _label(v))
    }
    outputs = fields.get("outputs")
    if isinstance(outputs, dict):
        # Keep usage metadata for existing per-run accounting as well as full outputs.
        usage = outputs.get("usage_metadata")
        llm_output = outputs.get("llm_output")
        if not usage and isinstance(llm_output, dict):
            usage = llm_output.get("token_usage")
        if isinstance(usage, dict):
            public.update({k: v for k, v in usage.items() if k in _TOKEN_FIELDS and type(v) is int})
    if public:
        safe["extra"] = {"metadata": public}
    return safe


class _TraceClient(Client):
    """Filter both manual spans and LangChain's automatic RunTree submissions."""

    def create_run(self, name: str, inputs: dict, run_type: Any, **kwargs: Any) -> None:
        try:
            super().create_run(
                _scrub(name) if _label(name) else "operation", inputs, run_type, **_safe_run(kwargs)
            )
        except Exception as exc:
            self._invoke_tracing_error_callback(exc)

    def update_run(self, run_id: str | UUID, **kwargs: Any) -> None:
        try:
            super().update_run(run_id, **_safe_run(kwargs))
        except Exception as exc:
            self._invoke_tracing_error_callback(exc)


class TaskTrace:
    """One scope per task. IDs are correlation keys, never proof of delivery."""

    def __init__(self, task_id: str, config: LangSmithConfig | None = None, **labels: str):
        self._config = config or load_langsmith_config()
        self._labels = self._validate({"task_id": task_id, **labels})
        self._failed = Event()
        self.trace_id: UUID | None = None

    @property
    def task_id(self) -> str:
        """Expose the validated task identity for workflow ownership checks."""
        return self._labels["task_id"]

    @staticmethod
    def _validate(labels: dict[str, Any]) -> dict[str, Any]:
        for key, value in labels.items():
            if key not in _FIELDS or not (_label(value) or type(value) is int):
                raise ValueError("Trace metadata must contain only approved identifiers")
        return labels

    @property
    def status(self) -> Literal["disabled", "failed", "unverified"]:
        if not self._config.tracing:
            return "disabled"
        return "failed" if self._failed.is_set() else "unverified"

    def _report_failure(self, error: Exception) -> None:
        self._failed.set()
        _log.warning("LangSmith delivery failed (%s)", type(error).__name__)

    @contextmanager
    def task(self) -> Iterator["TaskTrace"]:
        """Open only for an approved run. Never initialize a client in disabled mode."""
        cfg = self._config
        if self.trace_id is not None:
            raise RuntimeError("Create a separate TaskTrace for each task")
        client = None
        if cfg.tracing:
            try:
                client = _TraceClient(
                    api_url=cfg.endpoint,
                    workspace_id=cfg.workspace_id,
                    # Override stale SDK environment defaults. Visibility is unconditional.
                    hide_inputs=False,
                    hide_outputs=False,
                    anonymizer=_scrub,
                    omit_traced_runtime_info=True,
                    tracing_error_callback=self._report_failure,
                )
            except Exception as exc:
                self._report_failure(exc)

        try:
            with tracing_context(
                enabled=client is not None, client=client, parent=False,
                project_name=cfg.project, metadata=self._labels,
            ):
                if client is None:
                    yield self
                else:
                    with trace("MediaPlatformScout.task") as root:
                        self.trace_id = root.trace_id
                        yield self
        finally:
            if client is not None:
                try:
                    client.flush(timeout=10)
                except Exception as exc:
                    self._report_failure(exc)
                finally:
                    try:
                        client.close(timeout=10)
                    except Exception as exc:
                        self._report_failure(exc)

    @contextmanager
    def event(self, name: str, **labels: str | int) -> Iterator[UUID | None]:
        """Add business steps only. Models and tools already emit their own runs."""
        if not _label(name) or "task_id" in labels:
            raise ValueError("Use a fixed event name and inherit the task ID")
        metadata = self._validate(labels)
        if self.trace_id is None:
            yield None
            return
        parent = get_current_run_tree()
        if parent is None or parent.trace_id != self.trace_id:
            raise RuntimeError("The event must run inside its own task scope")
        with tracing_context(metadata=metadata):
            with trace(name) as step:
                yield step.id
