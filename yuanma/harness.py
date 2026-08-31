"""harness.py — 统一编排「run + observe」驱动 harness（消除散落的 stream_events 冒烟循环）。

把原本散落在 `agents.smoke_test` / `monitoring.smoke_test` / `scripts/run_business.py`
三处的 `stream_events + interleave("messages","subagents")` 打印循环收拢为**唯一实现**，
并统一冒烟驱动，避免同一份打印/编造数据在多处漂移。

领域用语：主控 Agent / 采集 Agent / 评审 Agent（见 CONTEXT.md）。
"""
from __future__ import annotations

from typing import Callable, Optional

from langchain_core.utils.uuid import uuid7

from yuanma import monitoring

#: 统一的冒烟 trace 名 / session / tags（monitoring 冒烟时写入 Langfuse）。
_SMOKE_TRACE_NAME = "monitoring-smoke"
_SMOKE_SESSION_ID = "smoke"


# --------------------------------------------------------------------------- #
# 编造模拟数据（agents.smoke_test 与 monitoring.smoke_test 共用同一份）           #
# --------------------------------------------------------------------------- #
def build_smoke_payload() -> str:
    """构造一条"已采集到"的作品项派发消息（冒烟专用，喂编造模拟数据）。"""
    payload = {
        "scenario": "冒烟测试——一段已“采集到”的作品项，请按流程派发处理",
        "works": [
            {"work_id": "pinterest:mock-pin-1", "author": "编造作者A", "title": "模拟作品1"},
            {"work_id": "小红书:mock-note-1", "author": "编造作者B", "title": "模拟作品2"},
        ],
    }
    return str(payload)


# --------------------------------------------------------------------------- #
# 唯一实现：编排流循环                                                          #
# --------------------------------------------------------------------------- #
def stream_orchestrator(
    agent: object,
    message_text: str,
    trace_config: dict,
    *,
    logger: Callable[[str], None] = print,
) -> None:
    """唯一实现：`agent.stream_events` + interleave 打印主控与子代理两层信息。

    - `message_text` 会先 `str()` 归一（兼顾 dict 转字符串与纯字符串）。
    - `trace_config`：含 callbacks 的 config（接 trace 时由 `monitoring.run_with_trace`
      传入；不接 trace 时为普通 `{"configurable": {...}}`）。
    - 原先 assets print 文案（agents/monitoring/run_business 三处的循环）统一落地于此。
    """
    stream = agent.stream_events(
        {"messages": [{"role": "user", "content": str(message_text)}]},
        config=trace_config,
        version="v3",
    )
    logger("=== stream_events（interleave messages + subagents）===")
    for name, item in stream.interleave("messages", "subagents"):
        if name == "messages":
            logger(f"[coordinator] {item.text}")
        else:
            logger(f"[{item.name}] started; status={item.status}")
            for message in item.messages:
                logger(f"  [{item.name}] {message.text}")
    logger("=== 编排派发完成，无异常 ===")


# --------------------------------------------------------------------------- #
# 统一编排冒烟驱动                                                              #
# --------------------------------------------------------------------------- #
def run_orchestrator_smoke(
    root_dir: str = ".",
    *,
    observe: bool = False,
    trace_name: str = _SMOKE_TRACE_NAME,
    session_id: str = _SMOKE_SESSION_ID,
    tags: Optional[list[str]] = None,
    logger: Callable[[str], None] = print,
) -> None:
    """统一编排冒烟驱动：build_orchestrator → （可选 Langfuse trace）→ stream 派发。

    - `observe=False`：等价原 `agents.smoke_test`（不接 Langfuse，喂编造数据真调模型）。
    - `observe=True`：等价原 `monitoring.smoke_test`（写入命名 trace，可在官方 UI 查看）；
      未部署监控时自动降级运行并提示。
    """
    from yuanma.agents import build_orchestrator  # 延迟导入：避免 agents ⇄ harness 循环依赖

    agent = build_orchestrator(root_dir=root_dir)
    base_config = {"configurable": {"thread_id": str(uuid7())}}

    if not observe:
        stream_orchestrator(agent, build_smoke_payload(), base_config, logger=logger)
        return

    ready = monitoring.langfuse_ready()
    logger(f"=== orchestrator smoke: langfuse_ready = {ready} ===")

    def _run(trace_config: dict) -> None:
        stream_orchestrator(agent, build_smoke_payload(), trace_config, logger=logger)

    monitoring.run_with_trace(
        _run,
        trace_name=trace_name,
        base_config=base_config,
        session_id=session_id,
        tags=tags or ["smoke", "monitoring"],
    )
    # run_with_trace 已返回 TraceResult，此处按就绪态打印查看提示（保持原语义）。
    if ready:
        logger(f"已上报并 flush。可在官方 UI 查看本 trace：{monitoring.DEFAULT_BASE_URL}")
        logger("  Trace 列表按 Name 列搜索 monitoring-smoke（子代理交互会作为独立子树呈现）。")
    else:
        logger("Langfuse 未就绪：本次 trace 未上报。可先运行 scripts/langfuse-up.ps1 再复测。")