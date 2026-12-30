"""Read runtime settings from the process or an isolated test mapping.

The source launcher loads project .env defaults. SDKs read credentials from the environment;
no returned object retains the environment or a credential.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class ConfigError(ValueError):
    """A configuration error safe to display in the CLI."""


def _error(name: str, message: str) -> ConfigError:
    return ConfigError(f"{name}（环境变量或 codex-output/.env）{message}")


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise _error(name, "缺失或为空")
    return value


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    if name not in env:
        return default
    value = env[name].strip().lower()
    if value not in {"true", "false"}:
        raise _error(name, "应为 true 或 false")
    return value == "true"


def _limit(env: Mapping[str, str], name: str, default: int) -> int:
    if name not in env:
        return default
    value = env[name].strip()
    if not value.isascii() or not value.isdecimal():
        raise _error(name, "应为正整数")
    try:
        number = int(value)
    except ValueError:
        raise _error(name, "超出整数范围") from None
    if number < 1:
        raise _error(name, "应为正整数")
    return number


@dataclass(frozen=True, slots=True)
class LangSmithConfig:
    tracing: bool
    project: str | None = field(repr=False)
    endpoint: str | None = field(repr=False)
    workspace_id: str | None = field(repr=False)


def load_langsmith_config(env: Mapping[str, str] | None = None) -> LangSmithConfig:
    """Validate tracing independently of the three model providers."""
    source = os.environ if env is None else env
    tracing = _flag(source, "LANGSMITH_TRACING", False)
    for alias in ("LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
        if alias in source and _flag(source, alias, False) != tracing:
            raise _error(alias, "与 LANGSMITH_TRACING 冲突，请统一追踪开关")
    if tracing:
        _required(source, "LANGSMITH_API_KEY")

    endpoint = source.get("LANGSMITH_ENDPOINT", "").strip() or None
    if endpoint:
        try:
            url = urlsplit(endpoint)
            valid = (
                url.scheme in {"http", "https"}
                and bool(url.hostname)
                and url.port != 0
                and url.username is None
                and not url.query
                and not url.fragment
                and not any(c.isspace() for c in endpoint)
            )
        except ValueError:
            valid = False
        if not valid:
            raise _error("LANGSMITH_ENDPOINT", "应为无凭据、查询参数和片段的 HTTP(S) API 地址")

    return LangSmithConfig(
        tracing=tracing,
        project=source.get("LANGSMITH_PROJECT", "").strip() or None,
        endpoint=endpoint,
        workspace_id=source.get("LANGSMITH_WORKSPACE_ID", "").strip() or None,
    )


@dataclass(frozen=True, slots=True)
class ModelConfig:
    orchestrator: str = field(repr=False)
    collector: str = field(repr=False)
    reviewer: str = field(repr=False)
    qwen_flash_thinking: bool = False


def _model(env: Mapping[str, str], name: str) -> str:
    value = _required(env, name)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+:[^\s:][^\s]*", value):
        raise _error(name, "应使用 provider:model_id 格式")
    return value


@dataclass(frozen=True, slots=True)
class BrowserConfig:
    profile_dir: Path = field(repr=False)
    max_tabs: int
    headed: bool = True


def _browser(env: Mapping[str, str]) -> BrowserConfig:
    profile = env.get("MPS_BROWSER_PROFILE", "default").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", profile):
        raise _error("MPS_BROWSER_PROFILE", "专属配置名只允许英文字母、数字、下划线和连字符")
    if profile.upper() in {"CON","PRN","AUX","NUL",*(f"{p}{i}" for p in ("COM","LPT") for i in range(1,10))}:
        raise _error("MPS_BROWSER_PROFILE","请避开 Windows 保留设备名")
    tabs = _limit(env, "MPS_BROWSER_MAX_TABS", 2)
    if tabs > 2:
        raise _error("MPS_BROWSER_MAX_TABS", "最多允许两个活动标签页")
    return BrowserConfig(Path(env.get("MPS_HOME") or Path.home()/".mediaplatformscout").expanduser().resolve() / "profiles" / profile, tabs)


@dataclass(frozen=True, slots=True)
class MediaBudget:
    max_visuals: int
    max_text_chars: int
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class ReviewBudget:
    image: MediaBudget
    video: MediaBudget
    max_reason_chars: int
    max_attempts: int = 3


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    models: ModelConfig
    langsmith: LangSmithConfig
    browser: BrowserConfig
    review: ReviewBudget


def load_config(env: Mapping[str, str] | None = None) -> RuntimeConfig:
    """Parse settings without initializing SDKs, opening files or starting a browser."""
    source = os.environ if env is None else env
    models = ModelConfig(
        orchestrator=_model(source, "MPS_ORCHESTRATOR_MODEL"),
        collector=_model(source, "MPS_COLLECTOR_MODEL"),
        reviewer=_model(source, "MPS_REVIEWER_MODEL"),
        qwen_flash_thinking=_flag(source, "MPS_QWEN_FLASH_THINKING", False),
    )
    review = ReviewBudget(
        image=MediaBudget(
            _limit(source, "MPS_REVIEW_MAX_IMAGES", 10),
            _limit(source, "MPS_REVIEW_IMAGE_TEXT_CHARS", 3000),
            _limit(source, "MPS_REVIEW_IMAGE_TIMEOUT_SECONDS", 15),
        ),
        video=MediaBudget(
            _limit(source, "MPS_REVIEW_MAX_FRAMES", 12),
            _limit(source, "MPS_REVIEW_VIDEO_TEXT_CHARS", 5000),
            _limit(source, "MPS_REVIEW_VIDEO_TIMEOUT_SECONDS", 30),
        ),
        max_reason_chars=_limit(source, "MPS_REVIEW_REASON_CHARS", 50),
    )
    return RuntimeConfig(models, load_langsmith_config(source), _browser(source), review)
