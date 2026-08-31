"""llm.py — 统一多模态模型装配（低位模块，无上层依赖）。

从 `agents.py` 下沉（解除 `review → agents` 的依赖倒挂）：模型构建逻辑不属于
Agent 声明层，这里作为独立的低位模块，供 agents 与 review 等模块共同引用，
形成单向依赖：`models → llm → {agents, review}`。

职责：
- `.env` 加载（模型串、各 provider 密钥均由用户自填）。
- 实例化**唯一**的统一多模态模型（文本推理 + 视觉判别）。

领域用语：统一多模态模型（Unique Multimodal Model），见 CONTEXT.md。
"""
from __future__ import annotations

import os
from typing import Any

import dotenv

ENV_MODEL_KEY = "AGENT_MODEL"  # .env 里的模型串，用户自填（provider:model 格式）
DEFAULT_MODEL = "openai:gpt-4o"  # 兜底多模态模型；真实使用请以 .env 覆盖


def load_env(path: str | os.PathLike[str] | None = None) -> None:
    """加载环境变量（模型串、各 provider 密钥均由用户自填）。

    配置文件路径解析优先级：显式 `path` → 环境变量 `AGENT_DOTENV_FILE` → 默认 `.env`。
    `override=True`：配置文件是用户配置的最终真相，必须覆盖环境中可能残留的同名变量
    （如 `BASE_URL` 等在 shell 里已被预置为占位值的情况）。
    """
    env_file: str | os.PathLike[str] = path or os.environ.get("AGENT_DOTENV_FILE") or ".env"
    dotenv.load_dotenv(env_file, override=True)


def build_model(
    model: str | None = None,
    *,
    env_key: str = ENV_MODEL_KEY,
    default: str = DEFAULT_MODEL,
) -> Any:
    """实例化唯一的统一多模态模型（承担文本推理与视觉判别）。

    两种来源（可被显式传入 `model` 覆盖）：
    1. **标准格式**：`.env` 的 `AGENT_MODEL`（provider:model 格式），走 `init_chat_model`。
    2. **自定义 OpenAI 兼容端点**（如火山方舟 Ark）：`.env` 的 `API_KEY`+`BASE_URL`+`MODEL_NAME`，
       走 `ChatOpenAI`（含工具调用与多模态能力）。
    构建 Agent / 判定器时即解析模型，因此调用方需先配置好对应 provider 的密钥。
    """
    load_env()
    model_str = model or os.environ.get(env_key)
    if model_str is None and os.environ.get("API_KEY") and os.environ.get("BASE_URL") and os.environ.get("MODEL_NAME"):
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=os.environ["MODEL_NAME"],
            api_key=os.environ["API_KEY"],
            base_url=os.environ["BASE_URL"],
        )
    from langchain.chat_models import init_chat_model

    return init_chat_model(model_str or default)