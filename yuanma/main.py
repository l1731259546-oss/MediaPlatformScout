"""main.py — CLI 编排入口 + 抓取 Loop 刹车（#09）。

**What to build（#09）：** 最终编排入口，串联整条端到端流程（用户视角一次完整使用）：

1. 启动 → CLI 问卷收集抓取参数（复用 `cli.run_cli_questionnaire`，#02）。
2. 主控 Agent（#03）经浏览器派发采集 Agent 批量收集作品项，完整信息落盘、
   返回极简索引表（#06），填满目标 N；配**抓取 Loop 刹车**。
3. 评审 Review 经 HITL 门控（进行/跳过）对已抓取全集做逐项 AND 判定，
   产出不合格理由（#05），每次对话至多一次全量判定（用户可选零次或一次评审）。
4. 输出单页自包含 HTML（平台分节、assets 相对路径、多条不合格理由）（#07）。
5. 全程经 Langfuse（#08）观测 trace 用于 debug（含 flush）。

# 抓取 Loop 刹车
- **目标 N 闸**：已采集（单次运行内净新增）≥ 目标 N 即停。
- **单轮无新增守卫**：本轮结束后净新增为 0 即停（省 token，防空转）。
- **最大派发轮次上限**：`DEFAULT_MAX_DISPATCH_ROUNDS`。
- **token/预算闸**：`MAX_COLLECTED_CAP` 采集总条数硬顶（防御性，配合 N 与最大轮次）。
- 配合 #03 的 `InRunDedupGuard` 做**单次运行内去重**（跨轮命中即不重复计新增）。

# 注入 seam（供冒烟/测试）
- 问卷 `prompt`：`run_cli_questionnaire` 已支持回调注入（#02）。
- HITL `consent_provider`：评审前「进行/跳过」门控的可替换输入点（用户可选零次或一次评审，评审至多一轮全量）。
- `session_guard`（`InRunDedupGuard`）：进程内多轮任务共享的去重守卫；缺省时每轮新建，可注入复用。
- `dispatch`：把消息交给主控 Agent 的可替换闭包；`deep_dispatch` 走真实模型，
  冒烟可注入假调度（不实触浏览器）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from langchain_core.utils.uuid import uuid7

from yuanma import monitoring, storage
from yuanma.agents import (
    InRunDedupGuard,
    ReviewConsent,
    build_orchestrator,
    review_consent,
)
from yuanma.cli import run_cli_questionnaire
from yuanma.html_report import generate_html_report
from yuanma.models import (
    FetchParameters,
    ReviewStatus,
    SupplementalFilters,
    WorkId,
    WorkItem,
    work_item_to_dict,
)

# --------------------------------------------------------------------------- #
# 抓取 Loop 刹车默认参数                                                      #
# --------------------------------------------------------------------------- #
# 最大派发轮次上限：主控 Agent 每轮派发一次采集，超过则停止。
DEFAULT_MAX_DISPATCH_ROUNDS = 3
# token/预算闸：单次运行内采集总条数硬顶（防御性；配合目标 N 与最大轮次约束 token）。
MAX_COLLECTED_CAP = 50


def new_run_id() -> str:
    """生成本次运行的隔离子目录标识（文件系统安全）。

    形如 `20260828-153012`（本地时间），作为落地目录 `collected_works/<run_id>/`
    的子目录名，使每次运行的落盘/评审/报告互不污染。
    """
    return datetime.now().strftime("%Y%m%d-%H%M%S")

# 停止原因 → 中文说明（CLI 向用户报告用）。
_STOP_REASONS = {
    "target_n": "已达到目标数量 N",
    "max_rounds": "达到最大派发轮次上限",
    "no_new": "本轮无新增（单轮无新增守卫）",
    "budget": "达到采集总条数预算硬顶",
    "smoke": "冒烟：跳过真实浏览器抓取",
}


# --------------------------------------------------------------------------- #
# 消息构造（采集 / 评审）                                                     #
# --------------------------------------------------------------------------- #
def _params_dict(p: FetchParameters) -> dict:
    """抓取参数 → 可 JSON 化字典（publish_period 转 ISO 字符串对，供 LLM 消费）。"""
    period = None
    if p.publish_period is not None:
        period = []
        for dt in p.publish_period:
            period.append(dt.isoformat() if dt is not None else None)
    return {
        "platforms": list(p.platforms),
        "n": p.n,
        "author": p.author,
        "topic": p.topic,
        "style": p.style,
        "tone": p.tone,
        "entity": p.entity,
        "publish_period": period,
    }


def _construct_collect_message(
    p: FetchParameters,
    remaining: int,
    round_no: int,
    seen_ids: set[str] = frozenset(),
) -> str:
    """构造派发采集的主控消息：让 Collector 本期再采集 `remaining` 条并落盘、回极简索引表。

    `seen_ids` 为本次会话已抓取作品标识清单，注入提示词让 Collector **抓取前**校验、
    命中即跳过（避免与前轮重复抓取、省 token）。空集表示本轮为首轮或单轮无历史。
    """
    seen_block = ""
    if seen_ids:
        seen_block = (
            "\n本次会话已抓取到以下作品标识，采集前请先校验唯一标识，命中者**不要再抓取**"
            "（已存在，跳过即可）：\n"
            f"{json.dumps(sorted(seen_ids), ensure_ascii=False)}"
        )
    return (
        f"请派发采集 Agent（Collector）抓取设计作品。抓取参数："
        f"{json.dumps(_params_dict(p), ensure_ascii=False)}。\n"
        f"本轮（第 {round_no} 轮）请继续采集，使各平台合计再新增 {remaining} 条作品项，"
        f"可多轮分批。每抓取一条作品项就用 persist_work_item 落盘，完成后返回极简索引表。"
        f"{seen_block}"
    )


def _construct_review_message(
    p: FetchParameters,
    supp: SupplementalFilters,
    items: list[WorkItem],
) -> str:
    """构造派发评审的主控消息：对已抓取全集做逐项 AND 判定，产出不合格理由。"""
    return (
        "请派发评审 Agent（Reviewer）对已抓取作品项全集做逐项 AND 判定，"
        "输出每个作品项的筛选状态（未筛选/合格/不合格）并附不合格理由（逐条）。\n"
        f"抓取参数：{json.dumps(_params_dict(p), ensure_ascii=False)}\n"
        f"本轮补充筛选条件：{json.dumps(list(supp.conditions), ensure_ascii=False)}\n"
        f"待评审作品项全集（完整信息）："
        f"{json.dumps([work_item_to_dict(i) for i in items], ensure_ascii=False)}"
    )


# --------------------------------------------------------------------------- #
# 派发封装                                                                    #
# --------------------------------------------------------------------------- #
def _final_text(state: dict) -> str:
    """从 agent.invoke 的最终状态里提取主控 Agent 的最后一条 AI 回复文本。"""
    for m in reversed(state.get("messages", [])):
        if getattr(m, "type", "") == "ai":
            content = getattr(m, "content", "")
            if isinstance(content, str) and content.strip():
                return content
    return ""


def deep_dispatch(agent: object, config: dict) -> Callable[[str], str]:
    """真实派发：把消息交给主控 Agent（invoke），返回其最终回复文本。"""
    def invoke(message: str) -> str:
        state = agent.invoke(
            {"messages": [{"role": "user", "content": message}]},
            config=config,
        )
        return _final_text(state)
    return invoke


# --------------------------------------------------------------------------- #
# 采集驱动 loop（含抓取 Loop 刹车）                                           #
# --------------------------------------------------------------------------- #
@dataclass
class CollectionResult:
    """一次采集驱动的结果：净新增数、用掉的轮次、停止原因。"""

    collected: int
    rounds_used: int
    stop_reason: str


def run_collection(
    params: FetchParameters,
    root_dir: str | Path = ".",
    *,
    dispatch: Callable[[str], str],
    smoke: bool = False,
    max_rounds: int = DEFAULT_MAX_DISPATCH_ROUNDS,
    logger: Callable[[str], None] = print,
    run_id: str | None = None,
    session_guard: InRunDedupGuard | None = None,
) -> CollectionResult:
    """采集驱动 loop：多轮派发采集，配合 #03 `InRunDedupGuard` 施加抓取 Loop 刹车。

    - `smoke=True`：跳过真实浏览器/模型派发，把落地目录既有（种子）作品作为本轮结果
      （用于冒烟验证下游评审 + HTML，不实触浏览器）。
    - `run_id`：非空时只在运行隔离子目录 `collected_works/<run_id>/` 内统计本轮新增，
      不与历史/冒烟作品混淆。
    - `session_guard`：进程内多轮任务共享的去重守卫；传入后跨轮复用同一记忆，
      后轮命中整个会话已抓唯一标识即跳过（避免与前轮重复抓取）。缺省时每轮新建
      （单轮/冒烟场景语义不变）。
    """
    guard = session_guard if session_guard is not None else InRunDedupGuard()

    if smoke:
        seeded = storage.list_work_items(root_dir, run_id)
        for item in seeded:
            guard.remember(item.work_id)
        logger("[采集] 冒烟：跳过真实浏览器抓取，用已种子落盘作品作为本轮结果。")
        return CollectionResult(collected=len(seeded), rounds_used=0, stop_reason="smoke")

    total_new = 0
    round_no = 0
    stop_reason = "max_rounds"

    while round_no < max_rounds:
        # token/预算闸：防御性硬顶，防止异常膨胀。
        if total_new >= MAX_COLLECTED_CAP:
            stop_reason = "budget"
            logger(f"[刹车] {_STOP_REASONS['budget']}。")
            break
        # 目标 N 闸：已采集净新增达到目标即停。
        remaining = params.n - total_new
        if remaining <= 0:
            stop_reason = "target_n"
            break

        round_no += 1
        logger(f"[采集] 第 {round_no} 轮派发，目标剩余 {remaining} 条。")
        reply = dispatch(
            _construct_collect_message(params, remaining, round_no, guard.seen_ids())
        )
        if reply:
            logger(f"  主控回复：{reply[:300]}")

        # 本轮净新增：用 InRunDedupGuard 计单次运行内未见过的新作品（跨轮不去重计数）。
        new_items: list[WorkItem] = []
        for item in storage.list_work_items(root_dir, run_id):
            if not guard.is_seen(item.work_id):
                guard.remember(item.work_id)
                new_items.append(item)

        # 单轮无新增守卫：本轮无净新增即停，防空转浪费 token。
        if not new_items:
            stop_reason = "no_new"
            logger(f"[刹车] {_STOP_REASONS['no_new']}。")
            break

        total_new += len(new_items)
        logger(f"  本轮新增 {len(new_items)} 条，累计 {total_new}/{params.n}。")

    return CollectionResult(collected=total_new, rounds_used=round_no, stop_reason=stop_reason)


# --------------------------------------------------------------------------- #
# 评审 HITL 轮询                                                              #
# --------------------------------------------------------------------------- #
def _status_counts(root_dir: str | Path, run_id: str | None = None) -> dict[str, int]:
    """落地目录作品的筛选状态计数（供 CLI 汇总展示）。"""
    counts = {s.value: 0 for s in ReviewStatus}
    for item in storage.list_work_items(root_dir, run_id):
        counts[item.review_status.value] += 1
    return counts


def run_review(
    params: FetchParameters,
    root_dir: str | Path = ".",
    *,
    dispatch: Callable[[str], str],
    consent_provider: Callable[[], ReviewConsent] = review_consent,
    logger: Callable[[str], None] = print,
    run_id: str | None = None,
) -> None:
    """评审 HITL 门控 → 至多一次全量判定。

    - `consent_provider`：评审前的进行/跳过决策（用户可选**零次或一次**评审，
      默认交互式 `agents.review_consent`）。
    - 选择「进行」则对已抓取全集执行**一次**逐项 AND 判定（补充筛选条件随本次判定使用，
      每次对话至多一次全量判定、不再多轮）；选择「跳过」则本轮零次评审。
    - `run_id`：非空时只读取/统计运行隔离子目录内的作品（与采集同一子目录）。
    """
    consent = consent_provider()
    if not consent.proceed:
        logger("[评审] 用户选择跳过：本轮零次评审。")
        return
    supp = consent.supplemental_filters

    items = storage.list_work_items(root_dir, run_id)
    if not items:
        logger("[评审] 落地目录暂无作品项，跳过评审。")
        return
    logger(f"[评审] 派发一次全量 AND 判定，参与作品项 {len(items)} 条，"
           f"补充条件 {len(supp.conditions)} 条。")
    reply = dispatch(_construct_review_message(params, supp, items))
    if reply:
        logger(f"  主控回复：{reply[:300]}")

    counts = _status_counts(root_dir, run_id)
    logger("[评审] 判定汇总：" + " ".join(f"{k} {v}" for k, v in counts.items()))


# --------------------------------------------------------------------------- #
# 整条流程（采集 → 评审 → HTML）                                              #
# --------------------------------------------------------------------------- #
def run_flow(
    params: FetchParameters,
    root_dir: str | Path = ".",
    *,
    dispatch: Callable[[str], str],
    consent_provider: Callable[[], ReviewConsent] = review_consent,
    smoke: bool = False,
    max_rounds: int = DEFAULT_MAX_DISPATCH_ROUNDS,
    logger: Callable[[str], None] = print,
    run_id: str | None = None,
    session_guard: InRunDedupGuard | None = None,
) -> Path:
    """串联 采集(带刹车) → 评审(HITL 至多一轮) → 单页自包含 HTML。返回 report.html 绝对路径。

    `run_id` 非空时，采集落盘统计、评审读取/回写、报告输出都限定在运行隔离子目录
    `collected_works/<run_id>/`，三阶段共享同一子目录、与历史/冒烟作品隔离。
    `session_guard` 透传给采集：进程内多轮任务共享同一去重守卫，后轮不重复抓取。
    """
    coll = run_collection(
        params,
        root_dir,
        dispatch=dispatch,
        smoke=smoke,
        max_rounds=max_rounds,
        logger=logger,
        run_id=run_id,
        session_guard=session_guard,
    )
    logger(f"[刹车] 采集结束：净新增 {coll.collected} 条，轮次 {coll.rounds_used}，"
           f"停止原因 {_STOP_REASONS[coll.stop_reason]}。")

    run_review(
        params,
        root_dir,
        dispatch=dispatch,
        consent_provider=consent_provider,
        logger=logger,
        run_id=run_id,
    )

    report = generate_html_report(root_dir=root_dir, run_id=run_id)
    logger(f"[输出] 单页自包含 HTML 已生成：{report}")
    return report


# --------------------------------------------------------------------------- #
# CLI 主入口（Langfuse 闭环）                                                 #
# --------------------------------------------------------------------------- #
def main(root_dir: str | Path = ".") -> Optional[Path]:
    """CLI 主入口：任务级多轮循环（问卷 → 采集 → 评审 → HTML），全程经 Langfuse 观测。

    一次运行（进程）是一个交互会话，可执行**多轮任务**：每轮 HTML 交付后进程不退出，
    用户可选择开始新一轮（**重新走问卷**）或结束。进程内各轮共享同一会话落地目录
    `collected_works/<run_id>/` 与去重守卫（后轮命中已抓唯一标识即跳过、不与前轮重复抓取）；
    `run_id` 在会话开始时生成一次，跨轮复用（跨运行/新进程才各自隔离）。
    """
    run_id = new_run_id()
    print(f"[运行] 本次会话隔离目录：collected_works/{run_id}/")
    agent = build_orchestrator(root_dir=root_dir, run_id=run_id)
    guard = InRunDedupGuard()  # 进程内多轮任务共享的去重守卫

    last_report: Optional[Path] = None
    while True:
        # 每轮独立 thread_id：任务级多轮各轮对话互不累积，避免上轮历史无界喂给下轮主控。
        base_config = {"configurable": {"thread_id": str(uuid7())}}
        params = run_cli_questionnaire()

        def _submit(trace_config: dict):
            return run_flow(
                params,
                root_dir,
                dispatch=deep_dispatch(agent, trace_config),
                logger=print,
                run_id=run_id,
                session_guard=guard,
            )

        res = monitoring.run_with_trace(
            _submit,
            trace_name="jingguan-searcher",
            base_config=base_config,
            session_id="cli",
            tags=["fetch"],
        )
        # res 为 TraceResult：runner 输出即 report 绝对路径；ui_hint 给出 trace 查看入口。
        print(f"最终结果：{res.output}")
        print(res.ui_hint())
        last_report = res.output

        # 任务级多轮：HTML 交付后询问是否开始新一轮；新一轮重走问卷。
        try:
            choice = input("本轮任务已完成。开始新一轮任务？（继续/结束）").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if choice.lower() in {"结束", "否", "不", "n", "no", "quit", "exit", "q", ""}:
            break
        print("—— 开始新一轮任务（重新填写问卷）——")

    print("[运行] 会话结束。")
    return last_report


# --------------------------------------------------------------------------- #
# 真实触网冒烟（喂编造数据跑完整流程，验证过程/结果无异常）                        #
# --------------------------------------------------------------------------- #
def _seed_mock_works(target_root: str | Path, source_root: str | Path = ".") -> int:
    """把仓库根 `.scratch/smoke-test/works` 的编造作品种子落盘到 `target_root` 落地目录。

    返回成功落盘条数（冒烟种子造数用，评审/HTML 据此产出）。
    """
    from yuanma.models import work_item_from_dict

    mock_dir = Path(source_root) / ".scratch" / "smoke-test" / "works"
    if not mock_dir.exists():
        return 0
    count = 0
    for path in sorted(mock_dir.glob("*.json")):
        item = work_item_from_dict(json.loads(path.read_text(encoding="utf-8")))
        storage.save_work_item(target_root, item)
        count += 1
    return count


def _fake_noop_dispatch(message: str) -> str:
    """假调度：不真实调用模型/浏览器，返回空回复（用于刹车纯逻辑自检）。"""
    return ""


def smoke_test(root_dir: str | Path = ".") -> None:
    """真实触网冒烟：喂编造模拟数据，跳过真实浏览器抓取，但评审/HTML 正常产出。

    - 评审部分真发模型请求（Reviewer 逐项 AND 判定）。
    - 验证：编排流程能跑通、最终生成单页自包含 HTML、抓取 Loop 刹车逻辑触发正确。
    前置条件：`.env` 已配置 `AGENT_MODEL` 或 `API_KEY`+`BASE_URL`+`MODEL_NAME`。
    """
    tmp = Path(root_dir) / ".scratch" / "smoke-main"
    tmp.mkdir(parents=True, exist_ok=True)
    seeded = _seed_mock_works(target_root=tmp, source_root=root_dir)
    print(f"已落盘 {seeded} 条编造作品种子（source={root_dir}/.scratch/smoke-test/works）。")

    params = FetchParameters(
        platforms=("pinterest", "小红书"),
        n=3,
        author="编造",
        topic="模拟",
        tone="暖色调",
    )

    # 注入非交互 HITL：评审前「进行」一次 + 一条补充条件；只跑一次全量评审。
    def _consent_provider() -> ReviewConsent:
        return ReviewConsent(
            proceed=True,
            supplemental_filters=SupplementalFilters(("作者为编造作者A",)),
        )

    print("=== main smoke: 真实调模型 + 编造模拟数据跑完整流程（跳过真实浏览器抓取）===")
    agent = build_orchestrator(root_dir=tmp)
    config = {"configurable": {"thread_id": str(uuid7())}}
    report = run_flow(
        params,
        tmp,
        dispatch=deep_dispatch(agent, config),
        consent_provider=_consent_provider,
        smoke=True,
        logger=print,
    )
    assert report.exists() and report.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    print(f"=== main smoke: 编排流程完成，HTML 生成于 {report}，无异常 ===")

    # 刹车纯逻辑自检（不调模型）：单轮无新增守卫应正确触发。
    print("\n--- 抓取 Loop 刹车自检（假调度，不调模型）---")
    fake_params = FetchParameters(platforms=("pinterest",), n=10)
    empty = Path(root_dir) / ".scratch" / "smoke-brakes"
    empty.mkdir(parents=True, exist_ok=True)
    res = run_collection(
        fake_params,
        empty,
        dispatch=_fake_noop_dispatch,
        max_rounds=3,
        logger=print,
    )
    assert res.collected == 0 and res.stop_reason == "no_new", res
    print(f"自检通过：空落地无新增 → 停止原因 = {res.stop_reason}（{_STOP_REASONS[res.stop_reason]}）")

    if monitoring.langfuse_ready():
        monitoring.flush()
        print("Langfuse 已就绪：本次 trace 已上报，可在 localhost:3000 查看。")


if __name__ == "__main__":
    import sys

    if "--smoke" in sys.argv:
        idx = sys.argv.index("--smoke")
        _root = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else "."
        smoke_test(root_dir=_root)
    else:
        main()