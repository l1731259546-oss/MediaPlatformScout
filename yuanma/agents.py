"""agents.py — 声明主控/采集/评审三个 Deep Agent（模块入口）。

本模块承担下列全部接线（详见 `.scratch/design-work-fetch/issues/03-agents.md`）：

- **`.env` 加载 + 统一多模态模型实例化**：一个模型承担文本推理与视觉判别，不设独立 config 模块。
- **FilesystemBackend 真实工作目录**：作为存储后端，使抓取/评审/HTML 三处都能读真实文件（与 #06 配合）。
- **主控 Agent（Orchestrator Agent）**：顶层编排，派发任务、按需读取落地完整信息、汇总输出。
- **采集 Agent（Collector Agent）**：SubAgent（Dictionary），经 OpenCLI 平台适配抓取作品项，
  完整信息落盘、只把极简索引表返回给主控；opencli `skills` 参数透传（路径为用户手动导入的 skill 文件夹，预留空对象）。
- **评审 Agent（Reviewer Agent）**：SubAgent（Dictionary），逐项 AND 判定 + 不合格理由；
  HITL 门控助手（进行/跳过 + 补充筛选条件收集），并装配 checkpointer 使图具备 HITL 可恢复能力。
- **去重守卫**：作品项唯一标识；单次运行内多轮命中即拦截跳过；跨运行（re-run）仅校验并报告、**不拦截抓取**。
- **平台扩展点**：内置平台 + 为 `opencli-adapter-author` 预留现场适配位。

> 提示词（#04）、存储（#06）为后续模块；本模块先用 stub 常量占位并标注“待 #04 填充”。
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from langchain.agents.middleware import ShellToolMiddleware
from langchain_core.tools import tool
from langchain_core.utils.uuid import uuid7
from langgraph.checkpoint.memory import MemorySaver

from yuanma.llm import build_model, load_env
from yuanma.models import (
    FetchParameters,
    SupplementalFilters,
    WorkId,
    WorkItem,
    parse_iso_datetime,
)
from yuanma.prompts import (
    COLLECTOR_SYSTEM_PROMPT,
    ORCHESTRATOR_SYSTEM_PROMPT,
    REVIEWER_SYSTEM_PROMPT,
)
from yuanma.review import (
    ModelReviewJudge,
    ReviewJudge,
    review as review_core,
    work_item_from_dict,
)
from yuanma.storage import item_json_path, save_work_item, save_work_item_with_image

# --------------------------------------------------------------------------- #
# 统一多模态模型（低位模块 llm.py）：本模块复用其装配函数，不再自行定义。         #
# 参见 yuanma/llm.py 的 load_env / build_model（ENV_MODEL_KEY / DEFAULT_MODEL）。 #
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# FilesystemBackend 真实工作目录                                                #
# --------------------------------------------------------------------------- #
def build_backend(root_dir: str | Path = ".") -> FilesystemBackend:
    """创建 FilesystemBackend 真实工作目录存储后端。

    `virtual_mode=True` 启用基于路径的访问限制（拦截根目录之外的 `..`/绝对路径），
    使主控/采集/评审/HTML 共用同一真实目录（与 #06 配合）。
    """
    return FilesystemBackend(root_dir=str(root_dir), virtual_mode=True)


# --------------------------------------------------------------------------- #
# 提示词（#04）：集中定义于 prompts.py，按 Agent 分注入。                        #
# 参见 yuanma/prompts.py 的 ORCHESTRATOR / COLLECTOR / REVIEWER_SYSTEM_PROMPT。  #
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 采集 Agent：opencli skills 接线 + shell 执行工具                              #
# --------------------------------------------------------------------------- #
# opencli skill 源根目录（确定性安装位置，非预留参数）：项目根 `collector-skills/`。
# 该路径是相对 backend root（=项目根目录）的 POSIX 路径，目录下每个子目录即一个
# 含 SKILL.md 的 skill（opencli-browser / opencli-usage / opencli-adapter-author /
#  opencli-autofix / opencli-browser-sitemap / opencli-sitemap-author）。
OPENCLI_SKILLS_DIR: str = "collector-skills"

# ShellToolMiddleware 默认用 /bin/bash 完成命令标记协议；本机构建环境使用 Git for
# Windows 自带 bash 作为替代（见 `where bash`）。collector 需自身挂 shell 工具才能
# 执行 `opencli`（subagent 的 middleware 不继承主 agent，仅挂 main 无法让它跑 opencli）。
GIT_BASH: str = "C:\\Program Files\\Git\\bin\\bash.exe"

# opencli 是 npm 安装的 `.CMD`（C:\Users\Admin1\AppData\Roaming\npm\opencli.CMD），
# Git bash 无法直接解析；仓库内 `bin/opencli` 是 bash 垫片（经 node 跑其 main.js）。
# collector 的 shell 会话启动后需把 `bin/` 加进 PATH 并赋可执行位，opencli 才能在其
# bash 会话中被直接调用（`opencli <args>`）。
OPENCLI_STARTUP_COMMAND: str = (
    'export PATH="$PWD/bin:$PATH"; chmod +x bin/opencli 2>/dev/null || true'
)


def _download_bytes(url: str, timeout: int = 15) -> Optional[bytes]:
    """从 URL 下载主图字节；失败/无网返回 None（不阻塞落盘）。"""
    if not (url or "").startswith(("http://", "https://")):
        return None
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 jingguan-searcher3"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def _download_suffix(url: str) -> str:
    """从主图 URL 推断后缀（path 扩展名），缺省 jpg（html_report 兜底 png）。"""
    try:
        path = urllib.parse.urlparse(url).path
        suffix = Path(path).suffix.lstrip(".")
        if suffix.lower() in {"jpg", "jpeg", "png", "webp", "gif", "bmp"}:
            return suffix.lower()
    except Exception:
        pass
    return "jpg"


def _build_persist_work_tool(
    root_dir: str | Path = ".", run_id: str | None = None
) -> Callable:
    """构造采集落盘工具：把一条刚抓取的作品项落盘到落地目录 `collected_works/`。

    由代码保证落盘**格式与路径**（`collected_works/<sanitize>.json`，主图下载进
    `assets/` 并以相对路径回写），取代采集 Agent 用 backend/shell 自由写文件——
    消除「LLM 自定义布局/盘符被当相对路径」导致的落盘错位（真实端到端已暴露）。

    `run_id` 非空时落进运行隔离子目录 `collected_works/<run_id>/`（`root_dir` 仍为
    项目根，仅用于 storage 定位，与 agent 文件系统 backend / shell 工作区解耦）。
    """
    root = Path(root_dir)

    @tool
    def persist_work_item(work: dict) -> str:
        """把一条刚抓取的**作品项**完整信息落盘到落地目录，返回落盘路径。

        入参 `work` 必备字段：`platform`、`platform_id`、`url`；可选：
        `author`、`title`、`main_image`（主图 URL，存 assets 并回写相对路径）、
        `raw`（原始抓取字典）。抓取每个作品项后都应调用本工具落盘。
        """
        item = WorkItem(
            work_id=WorkId(
                platform=str(work["platform"]), platform_id=str(work["platform_id"])
            ),
            url=str(work["url"]),
            author=work.get("author"),
            title=work.get("title"),
            raw=dict(work.get("raw") or {}),
        )
        image_url = (work.get("main_image") or "").strip()
        if image_url:
            data = _download_bytes(image_url)
            if data is not None:
                save_work_item_with_image(root, item, data, suffix=_download_suffix(image_url), run_id=run_id)
            else:
                item.main_image = image_url  # 下载失败则留 URL，评审 VLM 按需读图
                save_work_item(root, item, run_id=run_id)
        else:
            save_work_item(root, item, run_id=run_id)
        return str(item_json_path(root, item.work_id, run_id))

    return persist_work_item


def build_collector_subagent(
    root_dir: str | Path = ".", run_id: str | None = None
) -> dict:
    """构建采集 Agent（Collector Agent）SubAgent（Dictionary-based）。

    - `skills` 确定性地安装为 `OPENCLI_SKILLS_DIR`（`collector-skills`，
      相对 backend root 的 POSIX 路径），不再由上层透传/预留。
    - 给 collector 挂 `ShellToolMiddleware`（shell 命令用 Git bash，并注入把 `bin/`
      加入 PATH 的启动命令，使 opencli 可在其 bash 会话中被调用）；
      `workspace_root` 指向 backend 根目录，保证 shell 在项目根下运行。
    - `run_id` 仅用于落盘隔离（storage），不影响 shell/backend 工作区。
    """
    return {
        "name": "collector",
        "description": (
            "负责经浏览器（OpenCLI 平台适配）从设计平台抓取设计作品，把完整信息落盘，"
            "只向主控返回极简索引表（每作一行：id/平台/作者/标题/链接）。"
        ),
        "system_prompt": COLLECTOR_SYSTEM_PROMPT,
        "skills": [OPENCLI_SKILLS_DIR],
        "tools": [_build_persist_work_tool(root_dir, run_id)],
        "middleware": [
            ShellToolMiddleware(
                shell_command=(GIT_BASH,),
                workspace_root=root_dir,
                startup_commands=OPENCLI_STARTUP_COMMAND,
            ),
        ],
    }


# --------------------------------------------------------------------------- #
# 评审 Agent + HITL（Human-in-the-loop）门控                                    #
# --------------------------------------------------------------------------- #
@dataclass
class ReviewConsent:
    """评审前的一次性 HITL 决策结果（每次对话至多一次全量评审）。"""

    proceed: bool  # True=进行一次筛选；False=跳过（零次评审，仅用抓取参数）
    supplemental_filters: SupplementalFilters = field(default_factory=SupplementalFilters)


def review_consent(prompt: Callable[[str], str] = input) -> ReviewConsent:
    """评审前的 HITL 门控：先问是否进行筛选，再进行时收集补充筛选条件。

    - 输入「进行 / 跳过」决定是否进行一次筛选；跳过则默认只用抓取参数作为条件集（零次评审）。
    - 选择进行后，填入的补充筛选条件供本次单次全量判定使用（不再跨轮/多轮累积）。
    """
    while True:
        raw = prompt("本轮是否进行筛选？（进行/跳过）：").strip()
        if raw in ("进行", "是", "y", "Y", "yes"):
            proceed = True
            break
        if raw in ("跳过", "否", "不", "n", "N", "no"):
            return ReviewConsent(proceed=False)
        print("请输入「进行」或「跳过」。")

    conditions = [
        part.strip()
        for part in prompt("补充筛选条件（可选，多个用逗号分隔，留空则仅用抓取参数）：").split(",")
        if part.strip()
    ]
    return ReviewConsent(proceed=True, supplemental_filters=SupplementalFilters(tuple(conditions)))


def _ensure_work_item_keys(d: dict) -> dict:
    """把模型可能只给的极简 dict 规约成 `work_item_from_dict` 可解析的完整键。

    模型出于「极简交接」习惯可能只传 `work_id`（"平台:平台内ID" 或 {platform, platform_id}）
    而缺 `platform`/`platform_id`/`url`。这里统一兜底：能由 `work_id` 推导的字段一律补齐，
    无法推导的用空值，避免 `work_item_from_dict` 因缺键 KeyError（评审工具稳健性）。
    """
    out = dict(d)
    if out.get("platform_id"):
        return out
    w = out.get("work_id")
    platform = platform_id = None
    if isinstance(w, dict):
        platform = w.get("platform")
        platform_id = w.get("platform_id")
    elif isinstance(w, str) and ":" in w:
        platform, _, platform_id = w.partition(":")
    if platform_id:
        out.setdefault("platform", platform)
        out["platform_id"] = platform_id
    out.setdefault("platform", "")
    out.setdefault("platform_id", "")
    out.setdefault("url", "")
    return out


def _build_review_works_tool(
    judge: Optional[ReviewJudge],
    root_dir: str | Path = ".",
    run_id: str | None = None,
) -> Callable:
    """构造评审工具（judge 注入 seam）。

    c1：原为模块级 `@tool` 直接定义，无法注入替身；改为**工具工厂**，
    使 `build_reviewer_subagent(judge=...)` 可注入默认 `ModelReviewJudge` 或测试替身，
    供纯逻辑单测不实发模型。
    `root_dir` 非空时，判定结果会同步**回写**落地目录（覆盖原 review_status/rejection_reasons），
    使 report.html 读盘时展示真实评审状态。
    `run_id` 非空时回写进运行隔离子目录（与采集落盘同一子目录）。
    """
    root = Path(root_dir)

    @tool
    def review_works(
        work_items: list[dict],
        fetch_params: dict,
        supplemental_filters: list[str] | None = None,
    ) -> str:
        """对被评审的作品项全集做逐项 AND 判定，产出每个作品项的筛选状态与不合格理由。

        - `work_items`：待评审作品项全集，每项为含 `platform`/`platform_id`/`url`/
          `author`/`title`/`raw`/`main_image` 的字典（完整信息来自落地目录）。
        - `fetch_params`：本轮抓取参数（含作者/主题/风格/色调/实体等单条过滤字段，
          平台与数量 N 为抓取级字段不参与逐项判定）。
        - `supplemental_filters`：本轮补充筛选条件（每轮替换，多个用列表给出；为空则仅用抓取参数）。
        判定完成后会把结果回写落地目录。
        返回 JSON：每项含 `work_id`、`review_status`（未筛选/合格/不合格）、`rejection_reasons[]`。
        """
        params = FetchParameters(
            platforms=tuple(fetch_params.get("platforms") or ()),
            n=fetch_params.get("n") or 0,
            author=fetch_params.get("author"),
            topic=fetch_params.get("topic"),
            style=fetch_params.get("style"),
            tone=fetch_params.get("tone"),
            entity=fetch_params.get("entity"),
            publish_period=_parse_period(fetch_params.get("publish_period")),
        )
        supp = SupplementalFilters(tuple(supplemental_filters or ()))
        items = [work_item_from_dict(_ensure_work_item_keys(d)) for d in work_items]
        verdicts = review_core(params, supp, items, judge=judge)
        # 回写落地：把本轮判定同步到落地 JSON，供 report.html 读盘展示真实状态。
        for item, v in zip(items, verdicts):
            item.review_status = v.review_status
            item.rejection_reasons = v.rejection_reasons
            save_work_item(root, item, run_id=run_id)
        return json.dumps(
            [
                {
                    "work_id": str(v.work_id),
                    "review_status": v.review_status.value,
                    "rejection_reasons": [
                        {"condition": r.condition, "detail": r.detail} for r in v.rejection_reasons
                    ],
                }
                for v in verdicts
            ],
            ensure_ascii=False,
        )

    return review_works


def _parse_period(value: object):
    """把 review_works 工具入参里的 publish_period（[start,end] ISO 字符串）解析为 datetime 对。

    与 review 共用 `models.parse_iso_datetime` 收敛 ISO 解析（c5）。
    """
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    parsed = []
    for part in value:
        if not part:
            parsed.append(None)
            continue
        parsed.append(parse_iso_datetime(str(part)))
    return (parsed[0], parsed[1]) if any(parsed) else None


def build_reviewer_subagent(
    judge: Optional[ReviewJudge] = None,
    root_dir: str | Path = ".",
    run_id: str | None = None,
) -> dict:
    """构建评审 Agent（Reviewer Agent）SubAgent（Dictionary-based）。

    评审逐项判定由 #05 review.py 的判定核心实现（逐项 AND + 逐条理由 + 视觉属性按需分析）；
    本模块经 `_build_review_works_tool` 把它接线为 `review_works` 工具挂到评审 Agent。

    `judge`（c1 seam）：缺省用 `ModelReviewJudge`（惰性加载模型，仅实际判定时才建）；
    测试可注入替身避免实发模型。
    `run_id` 仅用于评审结果回写的落盘隔离（与采集落盘同一子目录）。
    图装配为 HITL 可恢复；interrupt_on 由主控按下轮 HITL 门控补充。
    """
    actual_judge = judge if judge is not None else ModelReviewJudge()
    return {
        "name": "reviewer",
        "description": (
            "对已抓取作品全集做逐项 AND 判定，产出每个作品项的筛选状态（未筛选/合格/不合格）"
            "与不合格理由；需要视觉属性（风格/色调/实体）时按需读取该条完整信息分析。"
        ),
        "system_prompt": REVIEWER_SYSTEM_PROMPT,
        "tools": [_build_review_works_tool(actual_judge, root_dir=root_dir, run_id=run_id)],
    }


# --------------------------------------------------------------------------- #
# 去重守卫（作品项唯一标识：平台+平台内 ID）                                      #
# --------------------------------------------------------------------------- #
class InRunDedupGuard:
    """单次运行内的去重守卫：多轮命中即跳过（拦截、省 token）。

    记忆本轮已抓取的唯一标识，返回 `is_seen` 供抓取前校验拦截。
    注：真实「唯一标识落盘」由 #06 storage.py 完成，本守卫负责运行内语义。
    """

    def __init__(self) -> None:
        self._seen: set[str] = set()

    def remember(self, work_id: WorkId) -> None:
        self._seen.add(str(work_id))

    def is_seen(self, work_id: WorkId) -> bool:
        return str(work_id) in self._seen

    def seen_ids(self) -> set[str]:
        """本次会话已记忆（已抓取）的全部唯一标识，供采集前提示词注入防重抓。"""
        return set(self._seen)


# --------------------------------------------------------------------------- #
# 平台扩展点：opencli-adapter-author 现场适配                                     #
# --------------------------------------------------------------------------- #
# 内置平台：值为预留适配器占位（None），待 opencli-adapter-author 按平台现场适配后填入。
BUILTIN_PLATFORMS: tuple[str, ...] = ("pinterest", "小红书")

PLATFORM_ADAPTERS: dict[str, Optional[Callable[..., object]]] = {
    platform: None for platform in BUILTIN_PLATFORMS
}


def register_platform_adapter(platform: str, adapter: Callable[..., object]) -> None:
    """为非内置平台注册现场适配器（opencli-adapter-author 扩展点）。

    Python 调用方（如 main/CLI）在获得现场适配器后调用本函数挂载；
    采集 Agent 经 `platform_adapter()` 取用。
    """
    PLATFORM_ADAPTERS[platform] = adapter


def platform_adapter(platform: str) -> Optional[Callable[..., object]]:
    """按平台名取用已注册适配器；未注册/未适配返回 None。"""
    return PLATFORM_ADAPTERS.get(platform)


# --------------------------------------------------------------------------- #
# 主控 Agent（Orchestrator Agent）                                              #
# --------------------------------------------------------------------------- #
def build_orchestrator(
    *,
    root_dir: str | Path = ".",
    model=None,
    checkpointer=None,
    run_id: str | None = None,
) -> object:
    """构建主控 Agent（Orchestrator Agent）：顶层 `create_deep_agent`。

    - `backend`：FilesystemBackend 真实工作目录（agent 文件系统/CLI 工作区，用项目根，
      不随 run_id 变化）。
    - `subagents`：采集/评审两个 Dictionary-based SubAgent，落盘/回写经 `run_id`
      隔离到 `collected_works/<run_id>/`。
    - `checkpointer`：MemorySaver，使图具备 HITL 可中断/恢复能力（评审门控用）。
    - `model`：统一多模态模型实例；缺省由 `.env` 加载。
    """
    load_env()
    model_instance = model if model is not None else build_model()
    agent = create_deep_agent(
        model=model_instance,
        backend=build_backend(root_dir),
        subagents=[
            build_collector_subagent(root_dir=root_dir, run_id=run_id),
            build_reviewer_subagent(root_dir=root_dir, run_id=run_id),
        ],
        system_prompt=ORCHESTRATOR_SYSTEM_PROMPT,
        checkpointer=checkpointer or MemorySaver(),
        name="orchestrator",
    )
    return agent


# --------------------------------------------------------------------------- #
# 真实触网冒烟（验证声明与派发过程/结果正常）                                        #
# --------------------------------------------------------------------------- #
def smoke_test(root_dir: str | Path = ".") -> None:
    """冒烟测试：真发模型请求，喂编造模拟数据，验证三 Agent 声明与派发正常。

    委托统一编排冒烟驱动（`harness.run_orchestrator_smoke(observe=False)`）：
    流循环与编造数据均在 harness.py 唯一实现，此处去重。
    前置条件：`.env` 已配置 `AGENT_MODEL` 与对应 provider 密钥（见 `build_model`）。
    """
    from yuanma.harness import run_orchestrator_smoke

    run_orchestrator_smoke(root_dir=root_dir, observe=False)


if __name__ == "__main__":
    import sys

    if "--smoke" in sys.argv:
        root = sys.argv[sys.argv.index("--smoke") + 1] if len(sys.argv) > sys.argv.index("--smoke") + 1 else "."
        smoke_test(root_dir=root)
    else:
        print("agents.py 已声明。用法：python -m yuanma.agents --smoke [root_dir]")