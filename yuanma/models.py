"""models.py — 领域数据结构（纯数据定义模块，无任何外部调用）。

作为本项目的根基模块，供其后所有模块（问卷、Agent、评审、存储、HTML）复用。
只定义数据结构与约束，不涉及 I/O、浏览器或模型调用。
领域用语遵循根目录 CONTEXT.md 词汇表。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


def parse_iso_datetime(value: object) -> Optional[datetime]:
    """解析 ISO 8601 时间字符串为 `datetime`；非字符串或格式无效返回 None。

    兼容带 `Z` 后缀（RFC 3339 的 UTC 缩写，Python 3.11 之前不识别）的时间戳：
    先替换为 `+00:00` 再交给 `datetime.fromisoformat`。
    作为 review / agents 共用的**单一 ISO 解析入口**（避免各模块重复实现）。
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


class ReviewStatus(enum.Enum):
    """筛选状态（Review Status）：作品项在 Review 阶段的标记。

    取值：未筛选 / 合格 / 不合格。
    """

    UNSCREENED = "未筛选"
    QUALIFIED = "合格"
    REJECTED = "不合格"


@dataclass(frozen=True)
class WorkId:
    """作品项唯一标识：平台 + 平台内 ID 复合，跨平台稳定且可溯源。"""

    platform: str
    platform_id: str

    def __str__(self) -> str:
        return f"{self.platform}:{self.platform_id}"


@dataclass(frozen=True)
class RejectionReason:
    """不合格理由（Rejection Reason）。

    评审按逐项 AND 判定，每个未满足的条件各对应一条理由。
    """

    condition: str = ""
    detail: str = ""


@dataclass(frozen=True)
class FetchParameters:
    """抓取参数（Fetch Parameters）：CLI 问卷收集的抓取输入。

    平台、抓取数量 N 为必填；N 为各平台合计总量，平台间份额由主控 Agent 自行分配。
    """

    platforms: tuple[str, ...] = ()
    n: int = 0
    author: Optional[str] = None
    topic: Optional[str] = None
    style: Optional[str] = None
    tone: Optional[str] = None
    entity: Optional[str] = None
    publish_period: Optional[tuple[Optional[datetime], Optional[datetime]]] = None


@dataclass(frozen=True)
class SupplementalFilters:
    """补充筛选条件（Supplemental Filters）。

    评审门控选择「进行」后、本次全量判定前追加、与抓取参数并列为本轮条件集；
    供本次判定使用（每次对话至多一次全量判定，不跨轮累积）。
    """

    conditions: tuple[str, ...] = ()


@dataclass
class WorkItem:
    """作品项（Work Item）：从设计平台单次抓取到的一条内容项。

    不做单图拆分（小红书一篇多图笔记算一个作品项），不采集互动数。
    """

    work_id: WorkId
    url: str
    main_image: Optional[str] = None  # 主视觉图（路径或地址）
    author: Optional[str] = None
    title: Optional[str] = None  # 标题/文案摘录
    fetched_at: datetime = field(default_factory=datetime.now)
    raw: dict[str, Any] = field(default_factory=dict)  # 原始抓取详情
    review_status: ReviewStatus = ReviewStatus.UNSCREENED
    rejection_reasons: list[RejectionReason] = field(default_factory=list)

    @property
    def platform(self) -> str:
        """作品项所属平台，由唯一标识派生。"""
        return self.work_id.platform


@dataclass(frozen=True)
class IndexRow:
    """极简索引表（Minimal Index Table）的一行：每个作品项一行。"""

    work_id: WorkId
    platform: str
    author: Optional[str]
    title: Optional[str]
    url: str


@dataclass
class MinimalIndexTable:
    """极简索引表：采集 Agent 只返回此表给主控 Agent，完整信息留在落地目录。"""

    rows: list[IndexRow] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# WorkItem ↔ 记录字典（单一序列化来源，供 storage 落盘 / review 模拟加载复用）   #
# --------------------------------------------------------------------------- #
def work_item_to_dict(item: WorkItem) -> dict:
    """作品项 → 落盘记录字典（含筛选状态与不合格理由）。"""
    return {
        "work_id": str(item.work_id),
        "platform": item.work_id.platform,
        "platform_id": item.work_id.platform_id,
        "url": item.url,
        "author": item.author,
        "title": item.title,
        "main_image": item.main_image,
        "fetched_at": item.fetched_at.isoformat(),
        "raw": item.raw,
        "review_status": item.review_status.value,
        "rejection_reasons": [
            {"condition": r.condition, "detail": r.detail}
            for r in item.rejection_reasons
        ],
    }


def work_item_from_dict(d: dict) -> WorkItem:
    """记录字典 → 作品项（与 `work_item_to_dict` 互逆）。

    缺 `review_status` / `rejection_reasons` 时按「未筛选 + 无理由」兜底，
    与旧版 review 的模拟加载行为一致（`.scratch/smoke-test/works` 无筛选字段）。
    """
    status_raw = d.get("review_status") or ReviewStatus.UNSCREENED.value
    try:
        status = ReviewStatus(status_raw)
    except ValueError:
        status = ReviewStatus.UNSCREENED
    reasons = [
        RejectionReason(condition=r.get("condition", ""), detail=r.get("detail", ""))
        for r in d.get("rejection_reasons") or []
        if isinstance(r, dict)
    ]
    fetched = d.get("fetched_at")
    parsed = parse_iso_datetime(fetched) if isinstance(fetched, str) else None
    raw = d.get("raw")
    raw = dict(raw) if isinstance(raw, dict) else {}
    return WorkItem(
        work_id=WorkId(platform=d["platform"], platform_id=d["platform_id"]),
        url=d["url"],
        main_image=d.get("main_image"),
        author=d.get("author"),
        title=d.get("title"),
        fetched_at=parsed if parsed is not None else datetime.now(),
        raw=raw,
        review_status=status,
        rejection_reasons=reasons,
    )