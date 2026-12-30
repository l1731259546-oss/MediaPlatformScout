"""Role-specific LangChain chat models and local, content-free usage records."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Literal, get_args
from uuid import UUID

from langchain.chat_models import init_chat_model
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import LLMResult

from .config import ConfigError, ModelConfig

Role = Literal["orchestrator", "collector", "reviewer"]


@dataclass(frozen=True, slots=True)
class ModelCall:
    """Correlate with the SDK's model run. Unknown counts stay distinct from zero."""

    run_id: UUID
    role: Role
    configured_model: str
    duration_ms: float
    success: bool
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


def _token_counts(response: LLMResult) -> tuple[int | None, int | None, int | None]:
    # A chat call may return several candidate generations sharing one usage bill.
    usage: Mapping[str, Any] = {}
    if response.generations and response.generations[0]:
        message = getattr(response.generations[0][0], "message", None)
        usage = getattr(message, "usage_metadata", None) or {}
    raw = response.llm_output or {}
    fallback = raw.get("token_usage") or raw.get("usage") or {}

    def count(*keys: str) -> int | None:
        for source in (usage, fallback):
            if isinstance(source, Mapping):
                for key in keys:
                    value = source.get(key)
                    if type(value) is int and value >= 0:
                        return value
        return None

    return (
        count("input_tokens", "prompt_tokens"),
        count("output_tokens", "completion_tokens"),
        count("total_tokens"),
    )


class _UsageObserver(BaseCallbackHandler):
    """Observe native model callbacks without submitting a second LangSmith run."""

    run_inline = True

    def __init__(self, role: Role, model: str, emit: Callable[[ModelCall], None]):
        self._role = role
        self._model = model
        self._emit = emit
        self._started: dict[UUID, float] = {}

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        self._started[run_id] = perf_counter()

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, response)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, None)

    def _finish(self, run_id: UUID, response: LLMResult | None) -> None:
        start = self._started.pop(run_id, None)
        if start is None:
            return
        elapsed = (perf_counter() - start) * 1000
        counts = _token_counts(response) if response is not None else (None, None, None)
        self._emit(ModelCall(run_id, self._role, self._model, elapsed, response is not None, *counts))


def create_model(
    role: Role,
    models: ModelConfig,
    *,
    on_call: Callable[[ModelCall], None] | None = None,
) -> BaseChatModel:
    """Build only the requested role. Invoke inside TaskTrace.task() for tracing.

    Provider SDKs obtain authentication from their environment. The optional
    per-call observer should be fast and non-blocking, including for async calls.
    """
    if role not in get_args(Role):
        raise ConfigError("模型角色应为 orchestrator、collector 或 reviewer")
    selected = getattr(models, role)
    provider, model_id = selected.split(":", 1)
    callbacks = [_UsageObserver(role, selected, on_call)] if on_call is not None else []
    from .quota import clients
    options = clients(provider,role)
    if (selected == "openai:qwen3.6-flash" and role in ("orchestrator", "reviewer")
            and not models.qwen_flash_thinking):
        # Do not cap the answer or alter Collector tool selection.
        options["extra_body"] = {"enable_thinking": False}
    variable = f"MPS_{role.upper()}_MODEL"
    try:
        return init_chat_model(
            model_id,
            model_provider=provider,
            metadata={"agent_role": role},
            callbacks=callbacks,
            **options,
        )
    except ImportError:
        raise ConfigError(f"{variable} 对应的模型适配包缺失或不兼容，请检查 uv 依赖") from None
    except Exception:
        raise ConfigError(
            f"{variable} 初始化失败，请检查 codex-output/.env 中的供应商、模型 ID 和认证配置"
        ) from None
