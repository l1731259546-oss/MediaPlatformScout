"""run_business.py — 真实触网端到端驱动：Orchestrator 派发 → Collector 真浏览器抓 → Reviewer 真评审。

用法：python scripts/run_business.py [root_dir]

以真实抓取参数（平台=哔哩哔哩、N=1、主题=脱口秀，其余跳过）驱动 #03 已声明的三 Agent 协同跑一遍业务逻辑：
- 主控（Orchestrator）：把抓取+评审任务派发给采集/评审子代理。
- 采集（Collector）：经 opencli 真浏览器从哔哩哔哩抓取 1 条「脱口秀」作品并落盘。
- 评审（Reviewer）：用统一多模态模型逐项 AND 判定，产出筛选状态与不合格理由。
前置条件：`.env` 已配置 `AGENT_MODEL` 与 provider 密钥（见 llm.build_model）。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 脚本位于 scripts/ 子目录：把仓库根加入 sys.path，使 `yuanma` 可导入。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yuanma.agents import build_orchestrator
from yuanma.harness import stream_orchestrator
from yuanma.html_report import generate_html_report
from yuanma.storage import list_work_items


def build_task_message() -> str:
    """按真实抓取参数构造主控收到的任务消息（数量/主题由用户给定，其余跳过）。"""
    return (
        "请执行一次完整的「抓取 + 评审」流程。\n\n"
        "抓取参数：\n"
        "  - 平台：哔哩哔哩\n"
        "  - 抓取数量 N：1（单平台，即本次共抓 1 条）\n"
        "  - 主题：脱口秀\n"
        "  - 其余参数：跳过（作者 / 风格 / 色调 / 实体 / 发布时间段均不限定）\n\n"
        "步骤：\n"
        "  1. 派发采集（Collector）：用浏览器（opencli）从哔哩哔哩抓取 1 条以「脱口秀」"
        "为主题的视频作品项，把完整信息落盘到落地目录，返回极简索引表。\n"
        "  2. 派发评审（Reviewer）：对抓取到的作品项按条件集（主题=脱口秀）逐项 AND 判定，"
        "产出每个作品项的筛选状态（未筛选/合格/不合格）与不合格理由。\n"
        "  3. 最后汇总输出本轮结果。"
    )


def main() -> None:
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    # build_orchestrator 内部 load_env + build_model，.env 缺配置时在此暴露。
    agent = build_orchestrator(root_dir=root)
    from langchain_core.utils.uuid import uuid7

    config = {"configurable": {"thread_id": str(uuid7())}}
    print("=== run_business: stream_events（orchestrator 派发 collector/reviewer）===")
    stream_orchestrator(agent, build_task_message(), config)
    print("=== run_business: 端到端完成 ===")
    report = generate_html_report(root_dir=root)
    print(f"报告已生成（可用浏览器打开核对）: {report.resolve()}")
    items = list_work_items(root)
    print(f"落地作品 JSON 数: {len(items)}（含本次抓取）")
    new_work = max(items, key=lambda w: w.fetched_at, default=None) if items else None
    if new_work is not None:
        print(f"本次最新落盘作品: {new_work.work_id} | {new_work.title}")
        print(f"  筛选状态: {new_work.review_status.value}")
        page = report.read_text(encoding="utf-8")
        if str(new_work.work_id).replace(":", "_") not in page:
            print("警告: report.html 未收录本次最新作品（可能落盘为空）。")
    else:
        print("警告: 落地目录为空，未找到任何作品。")


if __name__ == "__main__":
    main()