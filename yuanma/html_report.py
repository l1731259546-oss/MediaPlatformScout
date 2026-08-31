"""html_report.py — 单页自包含 HTML（结果输出层）。

**What to build（#07）：** 把已抓取作品（无论是否通过筛选）汇总成**单页自包含 HTML**：
- **平台分节**（Pinterest / 小红书 …），易于浏览。
- 作品主图以 `assets/` **相对路径**引用（离线可用、可直接打开；对应 #06 落盘）。
- **未通过筛选的作品也展示**，并展示**多条不合格理由**（来自 #05）。
- 通过与未通过的在同一页面呈现：既见全量又见淘汰项及原因。

本模块**不调用模型、不依靠 agent 能力**，用造数据直接生成 HTML 即可验证
（不需真实触网冒烟测）。CSS 全部内联，除本地 `assets/` 主图外无任何外部资源。

# 输出位置
- `generate_html_report()` 把 `report.html` 写到**落地目录**（`collected_works/`）顶层，
  主图已在 #06 落盘到 `assets/`，故 `report.html` 直接以相对路径 `assets/<key>.<ext>`
  引用即可离线使用。若主图未落盘（如测试造数据的图片为空）则以占位块显示。
"""
from __future__ import annotations

import html
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from yuanma.models import RejectionReason, ReviewStatus, WorkId, WorkItem
from yuanma import storage
from yuanma.storage import ONE_PIXEL_PNG, REPORT_FILENAME

# 筛选状态 → 徽标样式类名（内联，满足自包含）。
_STATUS_CLASS = {
    ReviewStatus.QUALIFIED: "status-qualified",
    ReviewStatus.REJECTED: "status-rejected",
    ReviewStatus.UNSCREENED: "status-unscreened",
}


def _img_src(item: WorkItem, root_dir: str | Path, run_id: str | None = None) -> Optional[str]:
    """返回 HTML 中应嵌入的主图地址（相对落地目录的 `assets/...` 或 URL）。

    - 远程/ data URL → 原样保留（此类无法完全离线）；
    - 本地文件（`assets/...` 相对路径或落地目录内绝对路径）→ 转为相对落地目录路径；
    - 其余（缺失/不存在）→ None，模板以占位块渲染。

    `run_id` 非空时在运行隔离子目录 `collected_works/<run_id>/` 内解析主图。
    """
    mi = (item.main_image or "").strip()
    if not mi:
        return None
    if mi.startswith(("http://", "https://", "data:")):
        return mi
    abs_path = storage.landing_abs_path(root_dir, mi, run_id)
    if abs_path is None:
        return None
    landing = storage.landing_root(root_dir, run_id).resolve()
    return os.path.relpath(abs_path, landing).replace(os.sep, "/")


def _card_html(item: WorkItem, root_dir: str | Path, run_id: str | None = None) -> str:
    """单个作品项卡片（含主图、状态徽标、字段、多条不合格理由）。"""
    status_zh = item.review_status.value
    img = _img_src(item, root_dir, run_id)
    img_html = (
        f'<img src="{html.escape(img)}" alt="{html.escape(item.title or item.work_id.platform_id)}">'
        if img is not None
        else '<div class="img-missing">无主图（未落盘）</div>'
    )
    url_html = (
        f'<a href="{html.escape(item.url)}" target="_blank" rel="noopener">{html.escape(item.url)}</a>'
        if item.url
        else ""
    )
    title_html = html.escape(item.title) if item.title else "（无标题）"
    author_html = html.escape(item.author) if item.author else "（未知作者）"

    reasons = ""
    if item.review_status is ReviewStatus.REJECTED and item.rejection_reasons:
        lines = "".join(
            f"<li><b>{html.escape(r.condition)}</b> — {html.escape(r.detail)}</li>"
            for r in item.rejection_reasons
        )
        reasons = f'<ul class="reasons">{lines}</ul>'

    return f"""<article class="card">
  <div class="thumb">{img_html}</div>
  <div class="meta">
    <div class="head"><span class="badge {_STATUS_CLASS[item.review_status]}">{status_zh}</span>
      <span class="vid">{html.escape(str(item.work_id))}</span></div>
    <h3>{title_html}</h3>
    <div class="row">作者：{author_html}</div>
    <div class="row">{url_html}</div>
    {reasons}
  </div>
</article>"""


def _count_statuses(items: list[WorkItem]) -> dict[ReviewStatus, int]:
    """按筛选状态统计数量（平台分节与全局汇总共用，避免重复计数逻辑）。"""
    counts = {ReviewStatus.QUALIFIED: 0, ReviewStatus.REJECTED: 0, ReviewStatus.UNSCREENED: 0}
    for it in items:
        counts[it.review_status] += 1
    return counts


def _section_html(platform: str, items: list[WorkItem], root_dir: str | Path, run_id: str | None = None) -> str:
    """某个平台的整节：标题 + 通过/淘汰计数 + 全部作品卡片。"""
    n = _count_statuses(items)
    summary = (
        f'<span class="pill q">{n[ReviewStatus.QUALIFIED]} 合格</span> '
        f'<span class="pill r">{n[ReviewStatus.REJECTED]} 不合格</span> '
        f'<span class="pill u">{n[ReviewStatus.UNSCREENED]} 未筛选</span>'
    )
    cards = "".join(_card_html(it, root_dir, run_id) for it in items)
    return (
        f'<section class="platform"><h2>{html.escape(platform)}</h2>'
        f'<div class="summary">{summary}</div><div class="grid">{cards}</div></section>'
    )


def generate_html_report(
    root_dir: str | Path = ".",
    items: Optional[list[WorkItem]] = None,
    run_id: str | None = None,
) -> Path:
    """生成单页自包含 HTML（平台分节；通过 + 未通过并表）并落盘到落地目录。

    - `items` 缺省从落地目录读取全部已落盘作品项（含评审后的筛选状态与理由）。
    - `run_id` 非空时只读取并写入运行隔离子目录 `collected_works/<run_id>/report.html`，
      使报告只含本次运行作品。
    - 返回 `report.html` 的绝对路径。
    """
    root = Path(root_dir)
    items = items if items is not None else storage.list_work_items(root, run_id)
    items = list(items)

    # 平台分节：按首次出现顺序分组（Pinterest / 小红书 …）。
    grouped: dict[str, list[WorkItem]] = {}
    for it in items:
        grouped.setdefault(it.platform, []).append(it)

    body = "".join(
        _section_html(platform, group, root, run_id) for platform, group in grouped.items()
    )
    total = _count_statuses(items)
    summary_line = (
        f"共 {len(items)} 个作品项（"
        f"合格 {total[ReviewStatus.QUALIFIED]} · 不合格 {total[ReviewStatus.REJECTED]} · "
        f"未筛选 {total[ReviewStatus.UNSCREENED]}）"
    )

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>设计作品抓取 · 筛选汇总</title>
<style>
  :root {{
    --ok:#2e7d32; --bad:#c62828; --none:#8a8a8a; --line:#e0e0e0; --bg:#f5f6f8;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif;
          background:var(--bg); color:#222; }}
  header {{ background:#1c2b3a; color:#fff; padding:1.2rem 1.6rem; }}
  header h1 {{ margin:0 0 .3rem; font-size:1.4rem; }}
  header .sub {{ color:#bcd; font-size:.85rem; }}
  main {{ max-width:1200px; margin:1.2rem auto; padding:0 1.2rem; }}
  .platform {{ background:#fff; border:1px solid var(--line); border-radius:10px;
               margin-bottom:1.2rem; padding:1rem 1.2rem; }}
  .platform h2 {{ margin:0 0 .6rem; font-size:1.15rem; border-bottom:2px solid var(--line);
                  padding-bottom:.4rem; }}
  .summary {{ margin-bottom:.8rem; font-size:.85rem; }}
  .pill {{ display:inline-block; padding:.1rem .6rem; border-radius:999px; color:#fff; margin-right:.4rem; }}
  .pill.q {{ background:var(--ok); }} .pill.r {{ background:var(--bad); }} .pill.u {{ background:var(--none); }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(300px,1fr)); gap:.9rem; }}
  .card {{ border:1px solid var(--line); border-radius:8px; overflow:hidden; background:#fff;
           display:flex; flex-direction:column; }}
  .thumb {{ aspect-ratio:4/3; background:#ececec; display:flex; align-items:center; justify-content:center; }}
  .thumb img {{ width:100%; height:100%; object-fit:cover; display:block; }}
  .img-missing {{ color:#999; font-size:.8rem; }}
  .meta {{ padding:.7rem .9rem .9rem; }}
  .head {{ display:flex; align-items:center; gap:.5rem; margin-bottom:.4rem; }}
  .badge {{ padding:.12rem .55rem; border-radius:4px; color:#fff; font-size:.75rem; }}
  .status-qualified {{ background:var(--ok); }} .status-rejected {{ background:var(--bad); }}
  .status-unscreened {{ background:var(--none); }}
  .vid {{ color:#999; font-size:.72rem; font-family:monospace; }}
  .meta h3 {{ margin:.2rem 0 .35rem; font-size:.98rem; line-height:1.35; }}
  .row {{ font-size:.83rem; color:#555; margin:.12rem 0; word-break:break-all; }}
  .row a {{ color:#1565c0; }}
  .reasons {{ margin:.4rem 0 0; padding-left:1.1rem; font-size:.8rem; color:var(--bad); }}
  .reasons li {{ margin:.15rem 0; }}
</style>
</head>
<body>
<header>
  <h1>设计作品抓取 · 筛选汇总</h1>
  <div class="sub">{html.escape(summary_line)} · 生成时间 {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</div>
</header>
<main>
  {body}
</main>
</body>
</html>"""

    out = storage.landing_root(root, run_id) / REPORT_FILENAME
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    return out.resolve()


# --------------------------------------------------------------------------- #
# 造数据冒烟（不调模型、不触网）：直接生成 HTML 验证输出                          #
# --------------------------------------------------------------------------- #
def smoke_test(root_dir: str | Path = ".") -> None:
    """冒烟测试：喂编造数据（含合格/不合格/未筛选 + 多条理由）落盘后生成 HTML。

    - 全部作品项经 storage 落盘，走默认读盘路径并表展示（验证 #06→#07 联动）；
    - 一个作品项经 `storage.save_work_item_with_image` 落盘主图，
      验证 `assets/` 相对路径引用（离线可用）；
    - 其余主图为空 → 验证占位块与多条不合格理由展示。
    """
    pin = WorkItem(
        work_id=WorkId(platform="pinterest", platform_id="mock-pin-1"),
        url="https://www.pinterest.com/pin/mock-pin-1",
        author="编造作者A",
        title="现代简约风客厅",
        fetched_at=datetime(2025, 1, 15, 10, 1),
        review_status=ReviewStatus.QUALIFIED,
    )
    note = WorkItem(
        work_id=WorkId(platform="小红书", platform_id="mock-note-1"),
        url="https://www.xiaohongshu.com/discovery/item/mock-note-1",
        author="编造作者B",
        title="北欧卧室（淘汰样例）",
        fetched_at=datetime(2025, 1, 15, 10, 2),
        review_status=ReviewStatus.REJECTED,
        rejection_reasons=[
            RejectionReason(condition="色调符合「冷色调」", detail="未满足筛选条件"),
            RejectionReason(condition="主题涉及「侘寂风」", detail="未满足筛选条件"),
        ],
    )
    note2 = WorkItem(
        work_id=WorkId(platform="小红书", platform_id="mock-note-2"),
        url="https://www.xiaohongshu.com/discovery/item/mock-note-2",
        author="编造作者C",
        title="校园插画（补充条件无法判定）",
        fetched_at=datetime(2025, 1, 15, 10, 3),
        review_status=ReviewStatus.UNSCREENED,
        rejection_reasons=[
            RejectionReason(condition="该条件无法判定（缺主图或无可用的视觉/判定模型）", detail="暂不淘汰"),
        ],
    )

    print("=== html_report smoke: 造数据落盘后生成单页自包含 HTML（不调模型/不触网）===")
    storage.save_work_item(root_dir, note)
    storage.save_work_item(root_dir, note2)
    storage.save_work_item_with_image(root_dir, pin, ONE_PIXEL_PNG, suffix="png")

    out = generate_html_report(root_dir=root_dir)  # 默认读盘路径（验证 #06→#07 并表）
    page = out.read_text(encoding="utf-8")
    assert out.exists() and page.startswith("<!DOCTYPE html>")
    assert 'src="assets/pinterest_mock-pin-1.png"' in page  # 主图 assets/ 相对路径引用
    print(f"生成: {out}")
    print(f"落地目录: {storage.landing_root(root_dir)}")
    print("平台分节 + 通过/未通过并表 + 多条不合格理由，请用浏览器直接打开核对。")
    print("=== html_report smoke: 生成完成，无异常 ===")


if __name__ == "__main__":
    import sys

    root = sys.argv[1] if len(sys.argv) > 1 else "."
    smoke_test(root_dir=root)