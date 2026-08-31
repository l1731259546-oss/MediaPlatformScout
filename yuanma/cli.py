"""cli.py — 交互式 CLI 问卷 → 抓取参数。

启动时以交互式问答收集抓取参数（平台必填、抓取数量 N 必填、作者/主题/风格/色调/实体/发布时间段可选），
产出可被主控 Agent 直接消费的 FetchParameters（复用 models.py）。
用户无需编写任何命令行语法即可发起一次抓取。

解析逻辑通过 prompt 回调注入，与真实 I/O 解耦，可脱离模型单独冒烟测试。
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

from yuanma.models import FetchParameters

_PUBLISH_SEPS = ("~", "至")


# --------------------------------------------------------------------------- #
# 解析函数：纯逻辑，无 I/O，可单独测试                                          #
# --------------------------------------------------------------------------- #
def parse_platforms(raw: str) -> tuple[str, ...]:
    """解析平台（必填）：逗号分隔，去空白，丢弃空段。"""
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def parse_n(raw: str) -> Optional[int]:
    """解析抓取数量 N（必填，各平台合计）：正整数，非法返回 None。"""
    raw = raw.strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        return None
    return n if n > 0 else None


def parse_optional(raw: str) -> Optional[str]:
    """解析可选文本字段：空白或空串视为缺省 None。"""
    raw = raw.strip()
    return raw or None


def _parse_date(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.strip())
    except ValueError:
        return None


def parse_publish_period(
    raw: str,
) -> Optional[tuple[Optional[datetime], Optional[datetime]]]:
    """解析发布时间段（可选）：`开始~结束` 或 `开始至结束`，ISO 日期。

    留空返回 None；允许单侧（只有开始或只有结束）作为开放区间。
    """
    raw = raw.strip()
    if not raw:
        return None
    sep = next((s for s in _PUBLISH_SEPS if s in raw), None)
    if sep is None:
        start, end = raw, ""
    else:
        start, end = (part.strip() for part in raw.split(sep, 1))
    return (_parse_date(start), _parse_date(end))


# --------------------------------------------------------------------------- #
# 问卷主流程：prompt 回调可注入（默认为 input），方便测试                         #
# --------------------------------------------------------------------------- #
def run_cli_questionnaire(prompt: Callable[[str], str] = input) -> FetchParameters:
    """运行交互式问卷并返回采集到的抓取参数。"""
    # 平台（必填，可多平台）
    while True:
        raw = prompt("平台（必填，多个用逗号分隔，如 pinterest,小红书）：").strip()
        platforms = parse_platforms(raw)
        if platforms:
            break
        print("平台不能为空，请重新输入。")

    # 抓取数量 N（必填，各平台合计）
    while True:
        raw = prompt("抓取数量 N（必填，各平台合计数量）：").strip()
        n = parse_n(raw)
        if n is not None:
            break
        print("抓取数量必须是正整数，请重新输入。")

    # 可选字段：留空即为缺省
    author = parse_optional(prompt("作者（可选，留空跳过）："))
    topic = parse_optional(prompt("主题（可选，留空跳过）："))
    style = parse_optional(prompt("风格（可选，留空跳过）："))
    tone = parse_optional(prompt("色调（可选，留空跳过）："))
    entity = parse_optional(prompt("实体（可选，留空跳过）："))
    publish_period = parse_publish_period(
        prompt("发布时间段（可选，`开始~结束`，如 2024-01-01~2024-06-30，留空跳过）：")
    )

    return FetchParameters(
        platforms=platforms,
        n=n,
        author=author,
        topic=topic,
        style=style,
        tone=tone,
        entity=entity,
        publish_period=publish_period,
    )


if __name__ == "__main__":
    params = run_cli_questionnaire()
    print("采集到的抓取参数：")
    print(params)