"""review.py — 评审 Agent（Reviewer Agent）的判定核心。

对**已抓取作品项全集**做**逐项 AND 判定**，产出每个作品项的**筛选状态**
（未筛选 / 合格 / 不合格）与逐条**不合格理由**（详见 `.scratch/design-work-fetch/issues/05-review.md`）。

# 条件集（每轮替换）
- 本轮条件集 = 抓取参数（作者/主题/风格/色调/实体/发布时间段，即单条过滤字段）
  + 本轮补充筛选条件；**每轮替换、不跨轮累积**。`review()` 每次从当轮传入的
  `fetch_params` + `supplemental_filters` 就地重建条件集，天然不累积。
- 不筛选时（HITL 选「跳过」）：调用方传入空的 `SupplementalFilters()`
  → 条件集默认只用抓取参数。
- 平台与数量 N 为**抓取级**参数（用于派发采集，非单条过滤条件），不纳入逐项判定。

# 判定（逐项 AND）
- 任一条件不满足（False）即判「不合格」，每个不满足条件各对应一条不合格理由。
- 没有任何条件判 False，但存在**无法判定**（None，如视觉属性缺主图或无视觉模型）
  → 判「未筛选」，不仓促淘汰。
- 全部条件满足（或条件集为空）→ 判「合格」，无理由。

# 视觉属性（风格/色调/实体）
- 为画面可识别、需多模态模型提取/判断的维度；仅当对应抓取参数存在时才加入条件，
  **按需分析**。经注入的 `ReviewJudge` 读取作品项主图判定（默认 `ModelReviewJudge`
  经 #03 `agents.build_model` 加载的统一多模态模型实现）。

# 纯判定可单测
- `classify()` 与作者/发布时间段条件为纯逻辑，不依赖模型：给定逻辑输入即可断言
  输出状态与理由齐全、逐项 AND 正确。
- `topic` 有外部判定器时走语义判定（识别英文/别名），否则回退子串匹配（无模型可单测）。
- 视觉属性与自由文本补充条件经由可注入的 `ReviewJudge` 提供输入，单测可用替身。

# 语义型过滤（topic）
- 采用子串匹配中文关键词会误杀英文/别名/同义表达（如「阿拉斯加犬」 vs "Malamute"）。
  因此 `topic` 在提供 `ReviewJudge` 时交由模型做语义判定；无 judge 时回退子串匹配以保证纯判定可测。
"""
from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional, Protocol

from yuanma.models import (
    FetchParameters,
    RejectionReason,
    ReviewStatus,
    SupplementalFilters,
    WorkId,
    WorkItem,
    parse_iso_datetime,
    work_item_from_dict,
)


# --------------------------------------------------------------------------- #
# ReviewJudge：外部判定能力（视觉属性 + 自由文本补充条件）                         #
# --------------------------------------------------------------------------- #
@dataclass
class VisualProfile:
    """作品项视觉属性（画面可识别维度）：风格 / 色调 / 实体。"""

    style: str = ""
    tone: str = ""
    entity: str = ""


class ReviewJudge(Protocol):
    """外部判定能力，由统一多模态模型（#03 加载）实现；纯判定单测可注入替身。"""

    def visual_attributes(self, item: WorkItem) -> Optional[VisualProfile]:
        """读取作品项主图并提取视觉属性；缺主图/失败返回 None。"""
        ...

    def evaluate_freetext(self, condition: str, item: WorkItem) -> Optional[bool]:
        """对一条自由文本补充条件判断该作品项是否满足；无法判定返回 None。"""
        ...


# --------------------------------------------------------------------------- #
# ReviewCondition：一条可判定条件                                                #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ReviewCondition:
    """一条可判定条件。

    - `label`：人类可读条件描述，用于不合格理由。
    - `check`：给定作品项与外部判定器（judge，可为 None），返回
      True=满足 / False=不满足 / None=无法判定（缺主图或无可用于判定的能力）。
    """

    label: str
    check: Callable[[WorkItem, Optional[ReviewJudge]], Optional[bool]]


# --------------------------------------------------------------------------- #
# 纯组合逻辑：逐项 AND 判定 → 筛选状态 + 不合格理由                             #
# --------------------------------------------------------------------------- #
def classify(
    evaluations: Iterable[tuple[str, Optional[bool]]],
) -> tuple[ReviewStatus, list[RejectionReason]]:
    """逐项 AND 判定的纯组合逻辑，可脱离模型单测。

    输入：(条件名, 判定结果) 序列，结果可 True / False / None（无法判定）。
    输出：(筛选状态, 不合格理由列表)。

    - 任一 False（确定性不满足）→ 不合格，每个 False 条件各一条理由（事实淘汰优先）。
    - 否则若有 None（无法判定）→ 未筛选（注明无法判定的条件，不仓促淘汰）。
    - 否则（全部满足，含条件集为空）→ 合格（无理由）。
    """
    eval_list = list(evaluations)
    rejected = [
        RejectionReason(condition=label, detail=_REASON_REJECTED)
        for label, ok in eval_list
        if ok is False
    ]
    if rejected:
        return ReviewStatus.REJECTED, rejected

    undetermined = [
        RejectionReason(condition=label, detail=_REASON_UNDETERMINED)
        for label, ok in eval_list
        if ok is None
    ]
    if undetermined:
        return ReviewStatus.UNSCREENED, undetermined

    return ReviewStatus.QUALIFIED, []


# 各条件对应的原因文案（集中管理，避免魔法字符串散落）。
_REASON_REJECTED = "未满足筛选条件"
_REASON_UNDETERMINED = "该条件无法判定（缺主图或无可用的视觉/判定模型），暂不淘汰"


# --------------------------------------------------------------------------- #
# 条件构造                                                                      #
# --------------------------------------------------------------------------- #
_VISUAL_ATTR_ZH = {"style": "风格", "tone": "色调", "entity": "实体"}
_ATTR_BY_ZH = {v: k for k, v in _VISUAL_ATTR_ZH.items()}
_PUBLISH_TIME_KEYS = ("publish_at", "publish_time", "published_at", "created_at")


# 本地图像 data URI 的 MIME 推断（按扩展名，缺省兜底 png）。
_IMAGE_MIME_BY_SUFFIX = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                          ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}


def _guess_image_mime(path: Path) -> str:
    return _IMAGE_MIME_BY_SUFFIX.get(path.suffix.lower(), "image/png")


def _norm_naive(dt: datetime) -> datetime:
    """统一为「UTC 无时区」的 naive 时间，避免 aware/naive 混比抛 TypeError。"""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=None)


def _item_text(item: WorkItem) -> str:
    """作品项的可检索文本（作者/标题/raw 文字字段），供主题与自由文本判定使用。"""
    parts: list[str] = []
    if item.author:
        parts.append(item.author)
    if item.title:
        parts.append(item.title)
    for key in ("description", "text", "note"):
        v = item.raw.get(key)
        if isinstance(v, str):
            parts.append(v)
    return " ".join(p for p in parts if p)


def _publish_time(item: WorkItem) -> datetime:
    """作品项发布时间：优先取 raw 里的时间戳，缺省回退到抓取时间戳；统一为 UTC-naive。"""
    for key in _PUBLISH_TIME_KEYS:
        v = item.raw.get(key)
        if isinstance(v, str):
            parsed = parse_iso_datetime(v)
            if parsed is not None:
                return _norm_naive(parsed)
    return _norm_naive(item.fetched_at)


def _author_condition(expected: str) -> ReviewCondition:
    return ReviewCondition(
        f"作者包含「{expected}」",
        lambda item, judge: expected.lower() in (item.author or "").lower(),
    )


def _topic_condition(expected: str) -> ReviewCondition:
    """主题判定：有外部判定器时走语义判定（可识别英文别名/同义表达），否则回退子串匹配。"""

    def check(item: WorkItem, judge: Optional[ReviewJudge]) -> Optional[bool]:
        if judge is not None:
            return judge.evaluate_freetext(f"作品内容主题须涉及「{expected}」", item)
        return expected.lower() in _item_text(item).lower()

    return ReviewCondition(f"主题涉及「{expected}」", check)


def _publish_period_condition(period: tuple[Optional[datetime], Optional[datetime]]) -> ReviewCondition:
    start = _norm_naive(period[0]) if period[0] is not None else None
    end = _norm_naive(period[1]) if period[1] is not None else None

    def check(item: WorkItem, judge: Optional[ReviewJudge]) -> Optional[bool]:
        ts = _publish_time(item)
        if start is not None and ts < start:
            return False
        if end is not None and ts > end:
            return False
        return True

    return ReviewCondition("发布时间段", check)


def _visual_condition(attr: str, expected: str) -> ReviewCondition:
    return ReviewCondition(
        f"{_VISUAL_ATTR_ZH[attr]}符合「{expected}」",
        lambda item, judge: _check_visual(attr, expected, item, judge),
    )


def _check_visual(attr: str, expected: str, item: WorkItem, judge: Optional[ReviewJudge]) -> Optional[bool]:
    if judge is None:
        return None
    profile = judge.visual_attributes(item)
    if profile is None:
        return None
    actual = getattr(profile, attr, "")
    return expected.lower() in actual.lower()


def _supplemental_condition(text: str) -> ReviewCondition:
    def check(item: WorkItem, judge: Optional[ReviewJudge]) -> Optional[bool]:
        if judge is None:
            return None
        return judge.evaluate_freetext(text, item)

    return ReviewCondition(text, check)


def _has_judge_requiring(
    fetch_params: FetchParameters,
    supplemental_filters: SupplementalFilters,
) -> bool:
    """当轮条件集是否含需判定器（judge）驱动才能判定的条件。

    视觉属性（风格/色调/实体）与补充筛选自由文本必须经 judge 输出输入；
    topic 在 judge 缺失时回退子串匹配（`_topic_condition`），故不视为 judge 必需。
    """
    if any((fetch_params.style, fetch_params.tone, fetch_params.entity)):
        return True
    return any(s.strip() for s in supplemental_filters.conditions)


def build_review_conditions(
    fetch_params: FetchParameters,
    supplemental_filters: SupplementalFilters = SupplementalFilters(),
) -> list[ReviewCondition]:
    """构建本轮条件集 = 抓取参数（单条过滤字段）+ 本轮补充筛选条件（每轮替换）。

    平台与数量 N 为抓取级参数（用于派发采集），不纳入逐项判定。
    """
    conditions: list[ReviewCondition] = []
    if fetch_params.author:
        conditions.append(_author_condition(fetch_params.author))
    if fetch_params.topic:
        conditions.append(_topic_condition(fetch_params.topic))
    for attr, expected in (
        ("style", fetch_params.style),
        ("tone", fetch_params.tone),
        ("entity", fetch_params.entity),
    ):
        if expected:
            conditions.append(_visual_condition(attr, expected))
    if fetch_params.publish_period is not None and any(fetch_params.publish_period):
        conditions.append(_publish_period_condition(fetch_params.publish_period))
    for text in supplemental_filters.conditions:
        if text.strip():
            conditions.append(_supplemental_condition(text.strip()))
    return conditions


# --------------------------------------------------------------------------- #
# 评审结论与主入口                                                              #
# --------------------------------------------------------------------------- #
@dataclass
class ReviewVerdict:
    """单条作品项的评审结论。"""

    work_id: WorkId
    review_status: ReviewStatus
    rejection_reasons: list[RejectionReason] = field(default_factory=list)

    def to_tuple(self) -> tuple[WorkId, ReviewStatus, list[RejectionReason]]:
        """与 spec 测试约定的返回形状一致：`(work_item_id, status, reasons[])`。"""
        return (self.work_id, self.review_status, self.rejection_reasons)


def review(
    fetch_params: FetchParameters,
    supplemental_filters: SupplementalFilters,
    work_items: Iterable[WorkItem],
    *,
    judge: Optional[ReviewJudge] = None,
) -> list[ReviewVerdict]:
    """对已抓取**作品项全集**做**逐项 AND 判定**，产出筛选状态与不合格理由。

    - 条件集就地重建：每次调用从传入参数重建，补充条件不跨次累积。
    - 作用于全集、单次判定：对同一全集以不同 `supplemental_filters` 独立调用各自判定。
    - 不筛选时：传空 `SupplementalFilters()` → 条件集仅用抓取参数。

    `judge` 契约（c4）：`judge` 缺省 None。当轮条件集**不含**需判定器驱动的条件时
    （纯逻辑：作者/发布时间段/topic 回退子串），仍能产出有效判定。
    **含**需判定器驱动条件（风格/色调/实体的视觉属性，或补充筛选自由文本）而 `judge`
    为 None 时，这些条件按「无法判定」处理并判为未筛选——这是 spec 允许的
    「无视觉模型 → 未筛选」路径，故不报错，但会发出显式告警，避免调用方误以为已真实判定；
    生产环境应注入 `ModelReviewJudge` 以获得有效判定。
    """
    provided = {item.work_id.platform for item in work_items}
    expected = set(fetch_params.platforms or ())
    if expected and not provided.issubset(expected):
        extra = provided - expected
        warnings.warn(
            f"存在非本轮抓取平台的作品（{sorted(extra)}，本轮为 {sorted(expected)}），将被照常判定，请确认数据正确",
            stacklevel=2,
        )

    conditions = build_review_conditions(fetch_params, supplemental_filters)
    if judge is None and _has_judge_requiring(fetch_params, supplemental_filters):
        warnings.warn(
            "本轮条件集含需判定器驱动的条件（风格/色调/实体，或补充筛选自由文本），"
            "但未提供 judge：这些条件将按「无法判定」判为未筛选（spec 允许的无视觉模型路径）。"
            "生产环境请注入 ModelReviewJudge 以获得有效判定。",
            stacklevel=2,
        )

    verdicts: list[ReviewVerdict] = []
    for item in work_items:
        evaluations = [(c.label, c.check(item, judge)) for c in conditions]
        status, reasons = classify(evaluations)
        verdicts.append(ReviewVerdict(item.work_id, status, reasons))
    return verdicts


# --------------------------------------------------------------------------- #
# 模型判定器：经统一多模态模型（#03 加载）实现的 ReviewJudge                     #
# --------------------------------------------------------------------------- #
class ModelReviewJudge:
    """经统一多模态模型（低位模块 `llm.build_model` 加载）实现的评审判定器。

    - 视觉属性：读取作品项主图（URL / 本地路径）问模型提取 风格/色调/实体；缺图返回 None。
    - 自由文本补充条件：把条件文本与作品项文本信息交给模型判定是否满足（不依赖图像）。
    - 模型**懒加载**：仅当实际调用判定（有主图或自由文本条件）时才构建，纯逻辑/无视觉
      场景不触发真实模型，契合「按需分析、省 token」约定（ADR-0001:11）。
    """

    _VISUAL_PROMPT = (
        "请阅读这张作品的视觉内容，用简短中文回答以下三项，各自一行、格式为"
        "「风格: …」「色调: …」「实体: …」（实体为画面可识别物体，逗号分隔）。"
    )

    def __init__(self, model=None):
        self._model = model  # 显式传入则用之；否则首次判定时经 llm.build_model 懒构建
        self._lazy_model = None

    def _model_instance(self):
        if self._model is not None:
            return self._model
        if self._lazy_model is None:
            from yuanma.llm import build_model

            self._lazy_model = build_model()
        return self._lazy_model

    # -- 工具：把消息内容规整为文本（content 可能是 str 或 block 列表） ------------- #
    @staticmethod
    def _to_text(content: object) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(b.get("text", "")) for b in content if isinstance(b, dict)
            )
        return str(content)

    # -- 视觉属性 ------------------------------------------------------------- #
    def visual_attributes(self, item: WorkItem) -> Optional[VisualProfile]:
        image = (item.main_image or "").strip()
        if not image:
            return None

        from langchain_core.messages import HumanMessage

        content: list[dict] = [{"type": "text", "text": self._VISUAL_PROMPT}]
        if image.startswith(("http://", "https://", "data:")):
            content.append({"type": "image_url", "image_url": {"url": image}})
        else:
            import base64

            path = Path(image)
            if not path.exists():
                return None
            mime = _guess_image_mime(path)
            data = base64.b64encode(path.read_bytes()).decode("utf-8")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{data}"},
                }
            )

        try:
            resp = self._model_instance().invoke([HumanMessage(content=content)])
        except Exception:
            return None

        parsed: dict[str, str] = {}
        for line in self._to_text(getattr(resp, "content", "")).splitlines():
            line = line.strip()
            for zh, attr in _ATTR_BY_ZH.items():
                if line.startswith(zh):
                    parsed[attr] = line.split(":", 1)[-1].strip()
        # 白名单：仅保留已知视觉维度，避免模型多余键导致构造失败。
        return VisualProfile(**{k: parsed.get(k, "") for k in _VISUAL_ATTR_ZH})

    # -- 自由文本补充条件 ------------------------------------------------------ #
    def evaluate_freetext(self, condition: str, item: WorkItem) -> Optional[bool]:
        from langchain_core.messages import HumanMessage

        summary = _item_text(item)
        if not summary:
            return None
        text = (
            "请判断下列作品项是否满足给出的筛选条件。只回答三个词之一：满足 / 不满足 / 无法判断。\n"
            f"筛选条件：{condition}\n作品项：\n{summary}\n"
        )
        try:
            resp = self._model_instance().invoke([HumanMessage(content=text)])
        except Exception:
            return None
        ans = self._to_text(getattr(resp, "content", ""))
        if "不满足" in ans:
            return False
        if "满足" in ans:
            return True
        return None


# --------------------------------------------------------------------------- #
# 模拟数据加载 + 真实触网冒烟                                                   #
# --------------------------------------------------------------------------- #
def _default_mock_works(root_dir: str | Path) -> list[WorkItem]:
    mock_dir = Path(root_dir) / ".scratch" / "smoke-test" / "works"
    files = sorted(mock_dir.glob("*.json"))
    return [work_item_from_dict(json.loads(p.read_text(encoding="utf-8"))) for p in files]


def smoke_test(
    root_dir: str | Path = ".",
    works: Optional[list[WorkItem]] = None,
    judge: Optional[ReviewJudge] = None,
) -> None:
    """真实触网冒烟：喂编造模拟数据，验证筛选状态与不合格理由合理。

    用统一多模态模型（#03 加载）作为 judge，对编造作品全集做逐项 AND 判定。
    - `works` 缺省读 `.scratch/smoke-test/works` 下两条模拟作品（主图为空）。
    - `judge` 缺省用 `ModelReviewJudge`（真发模型请求；自由文本补充条件会真实调模型）。
    前置条件：`.env` 已配置模型（`AGENT_MODEL` 或 `API_KEY`+`BASE_URL`+`MODEL_NAME`）。
    """
    works = works if works is not None else _default_mock_works(root_dir)
    judge = judge or ModelReviewJudge()

    params = FetchParameters(
        platforms=("pinterest", "小红书"),
        n=3,
        author="编造",  # 两条都能中
        topic="模拟",  # 两条都能中
        tone="暖色调",  # 视觉属性：主图为空 → 无法判定（按需分析路径）
    )
    supp = SupplementalFilters(("作者为编造作者A",))  # 自由文本：经多模态模型判定

    print("=== review smoke: 逐项 AND 判定（真实调模型 + 编造模拟数据）===")
    print("本轮条件集 = 抓取参数(作者=编造, 主题=模拟, 色调=暖色调) + 补充[作者为编造作者A]")
    for v in review(params, supp, works, judge=judge):
        print(f"[{v.work_id}] 状态={v.review_status.value}")
        for r in v.rejection_reasons:
            print(f"    理由: {r.condition} — {r.detail}")
    print("=== review smoke: 判定完成，无异常 ===")

    print("\n--- 纯逻辑自检（不调模型）: 每轮替换 + 不筛选仅用抓取参数 ---")
    no_filter = review(params, SupplementalFilters(), works)  # 都无图像 + 色调 → 未筛选
    print("不筛选（跳过）→ 条件集仅抓取参数：",
          {str(v.work_id): v.review_status.value for v in no_filter})
    text_only = review(
        FetchParameters(platforms=("pinterest", "小红书"), n=3, author="编造不同"),
        SupplementalFilters(),
        works,
    )
    print("替换条件后（作者改为不匹配）→ ",
          {str(v.work_id): v.review_status.value for v in text_only})


if __name__ == "__main__":
    import sys

    root = sys.argv[1] if len(sys.argv) > 1 else "."
    smoke_test(root_dir=root)