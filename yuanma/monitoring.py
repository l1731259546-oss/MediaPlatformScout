"""monitoring.py — Langfuse 监控接线（v4 SDK）+ 一键启动脚本入口。

本模块提供让用户在**自托管官方 Web UI（localhost:3000）**本地看 trace 的接线（详见
`docs/langfuse-monitoring.md`），并把 #08 的脚本资产一并说明：

- **非 `.py` 一键资产**（由本项目 cockpit 使用，不占"一 ticket 一模块"）：
  - `docker-compose.yml`：官方自托管栈（web+worker+postgres+clickhouse+redis+minio）。
  - `scripts/langfuse-up.ps1`：校验 docker → 生成 `.env.langfuse` → `compose up` →
    轮询健康 → 把 `LANGFUSE_BASE_URL/PUBLIC_KEY/SECRET_KEY` 写入项目 `.env`。

- **`.py` 接线**（本模块，SDK v4）：
  - `build_langfuse_handler()`：官方 `CallbackHandler`，自动追踪主 Agent + 子代理交互。
  - `trace_scope()`：`propagate_attributes()` 为整条 trace 命名/打 tag/user/session。
  - `step_scope()`：`start_as_current_observation()` 手动标记 HITL/middleware 等
    非 LangChain 步骤并并入同一条 trace。
  - `get_trace_config()`：把 handler 注入 `config={"callbacks":[...]}`。
  - `flush()`：短命 CLI 末尾必须调用，否则异步队列可能丢 trace。
  - `run_with_trace()`：便捷封装（trace 作用域内执行 `runner(trace_config)` + 末尾 flush），
    返回 `TraceResult`（含 UI 查看提示）。
  - `check_env_contract()`：校验 `scripts/langfuse-up.ps1` 写入 `.env` 的监控契约
    （跨语言 seam 测试点），可经 `--check-contract` 运行。
  - `smoke_test()`：依托统一 harness 冒烟跑一次，验证 trace 产生并可在官方 UI 查看。
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from langfuse import get_client, propagate_attributes
from langfuse.langchain import CallbackHandler

# SDK v4 读取的三把钥匙；由 scripts/langfuse-up.ps1 写入项目根 .env。
LANGFUSE_ENV_KEYS: tuple[str, ...] = (
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_BASE_URL",
)
DEFAULT_BASE_URL = "http://localhost:3000"  # 自托管本地 Web UI


# --------------------------------------------------------------------------- #
# 可用性检查                                                                   #
# --------------------------------------------------------------------------- #
def load_env() -> None:
    """延迟加载 .env（模型与 Langfuse 配置同源），幂等。"""
    from yuanma.llm import load_env as _load_env

    _load_env()


def langfuse_ready(*, auth_check: bool = True) -> bool:
    """是否已配置且可连通自托管 Langfuse。

    三种失败：三把钥匙缺失、/或 `auth_check()` 未通过。返回 False 时调用方应
    降级运行（trace 可选、不抛错），如监控尚未部署。
    """
    load_env()
    missing = [key for key in LANGFUSE_ENV_KEYS if not os.environ.get(key)]
    if missing:
        return False
    os.environ.setdefault("LANGFUSE_BASE_URL", DEFAULT_BASE_URL)
    if not auth_check:
        return True
    try:
        return bool(get_client().auth_check())
    except Exception:
        return False


def build_langfuse_handler() -> CallbackHandler:
    """构建 v4 官方 CallbackHandler（自动追踪主 Agent + 子代理交互，无需自定义 callback）。

    需在已开启活动父 span 的作用域内调用（`run_with_trace` 在 `trace_scope` 内再套
    `step_scope`）：根 LangChain run 会检测到该父 span 并嵌套进去，多次 `invoke` 因而
    并入同一条 trace_id。
    """
    return CallbackHandler()


# --------------------------------------------------------------------------- #
# trace / observation 作用域                                                   #
# --------------------------------------------------------------------------- #
@contextmanager
def trace_scope(
    trace_name: str,
    *,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    tags: Optional[list[str]] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> Iterator[None]:
    """传播 trace 级属性（v4 `propagate_attributes`）。

    注意：它**只**把 trace 属性（name/user/session/tags/metadata）写进 OTel context、
    拷贝到上下文内每个 observation，**并不创建 span**。v4（OTel 模型）的 trace 身份由
    活动 span context 决定，因此要让多次独立调用并入同一条 trace，还需在其内部开一个
    包裹全程的父 span（见 `run_with_trace` 用 `step_scope`）；仅靠本作用域，多个根 run
    仍会各自新建根 span、拆成多条 trace（但同名同 session）。
    """
    with propagate_attributes(
        trace_name=trace_name,
        user_id=user_id,
        session_id=session_id,
        tags=tags,
        metadata=metadata,
    ):
        yield


@contextmanager
def step_scope(name: str, *, as_type: str = "span") -> Iterator[Any]:
    """手动标记一个非 LangChain 步骤（HITL 暂停 / middleware 等）。

    v4 用 `start_as_current_observation`；`span` 表示操作、`generation` 表示 LLM 生成。
    """
    with get_client().start_as_current_observation(as_type=as_type, name=name) as span:
        yield span


# --------------------------------------------------------------------------- #
# handler 注入 + flush                                                         #
# --------------------------------------------------------------------------- #
def get_trace_config(
    handler: CallbackHandler,
    base_config: Optional[dict] = None,
) -> dict:
    """返回注入 callbacks 的 config，供 `agent.invoke/stream_events(..., config=...)` 使用。

    内部织入手段：由 `run_with_trace` 调用；调用方无需自行组包。
    """
    config = dict(base_config or {})
    config["callbacks"] = [*config.get("callbacks", []), handler]
    return config


def flush() -> None:
    """把异步队列中的 trace 落盘上报（短命 CLI 末尾必须调用）。"""
    get_client().flush()


@dataclass
class TraceResult:
    """`run_with_trace` 的类型化返回值：runner 输出 + 查看 trace 所需的最小信息。

    因 v4 无 `get_trace_id()`/`get_observation_id()` accessor，「查看入口」只能落到
    「UI base_url + 按 Name 搜索」层级，无法生成 `trace/{id}` 硬链接。
    """

    output: Any  # runner 的返回值
    trace_name: str  # 本 trace 的名称（供 UI 按 Name 搜索）
    base_url: str  # 自托管 UI 地址（DEFAULT_BASE_URL 或环境值）
    reported: bool  # 是否已就绪并上报（= langfuse_ready() 结果）
    _ready_hint: Optional[str] = field(default=None, repr=False)

    @classmethod
    def _build(cls, output, trace_name, reported) -> "TraceResult":
        base_url = os.environ.get("LANGFUSE_BASE_URL", DEFAULT_BASE_URL)
        return cls(output=output, trace_name=trace_name, base_url=base_url, reported=reported)

    def ui_hint(self) -> str:
        """可打印的查看提示；未就绪时给出降级指引。"""
        if not self.reported:
            return "Langfuse 未就绪：本次 trace 未上报。可先运行 scripts/langfuse-up.ps1 再复测。"
        return (
            f"已上报并 flush。打开 {self.base_url}，在 Trace 列表按 Name 列搜索 "
            f"{self.trace_name}（子代理交互会作为独立子树呈现）。"
        )


def run_with_trace(
    runner: Callable[[dict], Any],
    *,
    trace_name: str = "jingguan-searcher",
    base_config: Optional[dict] = None,
    session_id: Optional[str] = None,
    tags: Optional[list[str]] = None,
    metadata: Optional[dict[str, Any]] = None,
    do_flush: bool = True,
) -> TraceResult:
    """便捷封装：在命名 trace 作用域内执行 `runner(trace_config)`，返回 `TraceResult`。

    - `runner` 只接收已织入 handler 的 `trace_config`（不再泄漏 `handler` 本身），
      用它调用自己 `invoke/stream_events` 的 config。
    - 返回 `TraceResult`，含 runner 输出 + 查看 trace 的 UI 提示。
    """
    reported = langfuse_ready()
    with trace_scope(
        trace_name,
        session_id=session_id,
        tags=tags,
        metadata=metadata,
    ):
        # 显式开一个包裹全程的父 observation span：v4（OTel 模型）里 trace 身份由
        # 活动 span context 决定。`propagate_attributes` 只传播属性、不开 span，若缺少
        # 这个父 span，runner 内多次独立的顶层 `agent.invoke()`（如采集/审查）会各自
        # 新建根 span → 拆成多条 trace。父 span 让它们嵌套进同一条 trace_id。
        with step_scope(trace_name):
            handler = build_langfuse_handler()
            trace_config = get_trace_config(handler, base_config)
            output = runner(trace_config)
    if do_flush:
        flush()
    return TraceResult._build(output, trace_name, reported)


# --------------------------------------------------------------------------- #
# env 契约校验（PowerShell ⇄ Python 的跨语言 seam 测试点）                      #
# --------------------------------------------------------------------------- #
@dataclass
class EnvContractReport:
    """`scripts/langfuse-up.ps1` 与 Python`monitoring` 之间 env 契约的校验结果。"""

    ok: bool  # missing 与 invalid 均为空
    missing: list[str] = field(default_factory=list)  # 应存在却缺失的键名
    invalid: dict[str, str] = field(default_factory=dict)  # 键名存在但格式非法 → 原因


def check_env_contract(
    env_file: str | os.PathLike[str] = ".env",
    expected_keys: tuple[str, ...] = LANGFUSE_ENV_KEYS,
) -> EnvContractReport:
    """校验 ps1 写入 `.env` 的监控契约。

    直接读目标文件文本（解析 `KEY=VALUE` 行，而非读 `os.environ`），专测「文件里写进了
    什么」——若 ps1 改了键名或前缀，这里会响亮失败，而非静默使用错误配置。

    规则：
    - `expected_keys`（LANGFUSE_ENV_KEYS）须全部出现在文件中（缺失记入 `missing`）。
    - 值非空；`LANGFUSE_PUBLIC_KEY` 前缀 `pk-lf-`、`LANGFUSE_SECRET_KEY` 前缀 `sk-lf-`、
      `LANGFUSE_BASE_URL` 以 `http://`/`https://` 开头（违规记入 `invalid`）。
    """
    missing = [k for k in expected_keys]
    invalid: dict[str, str] = {}
    present: dict[str, str] = {}

    path = Path(os.fspath(env_file)) if not isinstance(env_file, Path) else env_file
    if not path.exists():
        missing_reason = {k: "文件不存在" for k in missing}
        return EnvContractReport(ok=False, missing=[], invalid=missing_reason)

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in missing:
            missing.remove(key)
            present[key] = value.strip()

    for key in expected_keys:
        if key not in present:
            continue
        value = present[key]
        if not value:
            invalid[key] = "值为空"
        elif key == "LANGFUSE_PUBLIC_KEY" and not value.startswith("pk-lf-"):
            invalid[key] = f"应以 pk-lf- 开头，实际前 8 字符 '{value[:8]}'"
        elif key == "LANGFUSE_SECRET_KEY" and not value.startswith("sk-lf-"):
            invalid[key] = f"应以 sk-lf- 开头，实际前 8 字符 '{value[:8]}'"
        elif key == "LANGFUSE_BASE_URL" and not value.startswith(("http://", "https://")):
            invalid[key] = f"应以 http:// 或 https:// 开头，实际 '{value[:40]}'"

    return EnvContractReport(ok=not missing and not invalid, missing=missing, invalid=invalid)


# --------------------------------------------------------------------------- #
# 真实触网冒烟（依托 #03，验证 trace 产生并可在官方 UI 查看）                        #
# --------------------------------------------------------------------------- #
def smoke_test(root_dir: str | os.PathLike[str] = ".") -> None:
    """冒烟测试：真发模型请求 + 编造模拟数据，验证 trace 产生并可在官方 UI 查看。

    复用统一编排冒烟驱动（`harness.run_orchestrator_smoke(observe=True)`）。
    前置条件：`.env` 已配置 `AGENT_MODEL` 与 provider 密钥；`langfuse_ready()`
    成立（可先在 `scripts/langfuse-up.ps1` 拉起官方 UI）。即使未部署监控也会降级运行。
    """
    from yuanma.harness import run_orchestrator_smoke

    run_orchestrator_smoke(root_dir=root_dir, observe=True)


if __name__ == "__main__":
    import sys

    if "--check-contract" in sys.argv:
        idx = sys.argv.index("--check-contract")
        env_file = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else ".env"
        report = check_env_contract(env_file)
        print(f"=== env 契约校验  {env_file} ===")
        print(f"ok={report.ok}")
        if report.missing:
            print(f"缺失键: {', '.join(report.missing)}")
        if report.invalid:
            for key, reason in report.invalid.items():
                print(f"非法 {key}: {reason}")
        if report.ok:
            print("契约通过：键齐全且格式符合（pk-lf- / sk-lf- / http(s)。")
        sys.exit(0 if report.ok else 1)
    elif "--smoke" in sys.argv:
        idx = sys.argv.index("--smoke")
        root = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else "."
        smoke_test(root_dir=root)
    else:
        print("monitoring.py 已声明。用法：")
        print("  python -m yuanma.monitoring --smoke [root_dir]       # 冒烟（trace 可查 UI）")
        print("  python -m yuanma.monitoring --check-contract [.env]  # 校验 env 契约")