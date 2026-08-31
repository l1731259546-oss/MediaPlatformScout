"""storage.py — 作品项落盘 + 极简索引表（落地目录）。

**What to build（#06）：** 把采集 Agent（Collector Agent）抓取到的作品项
**完整信息与主图**落盘到 FilesystemBackend 真实工作目录（而非纯内存），并构建
**极简索引表**（每个作品项一行：id/平台/作者/标题/链接）供返回给主控 Agent
（Orchestrator Agent）。抓取、评审、HTML 三处都能读真实文件（与 #07 配合）。

# 落地目录布局（相对 backend root = 项目根）
    collected_works/
        <run_id>/                                # 每次运行独立子目录（运行隔离，缺省则直接落在 collected_works/）
            assets/  <sanitize_key(work_id)>.<ext>   # 主图（HTML 以 assets/ 相对路径引用）
            <sanitize_key(work_id)>.json             # 作品项完整信息
            report.html                              # 单页自包含 HTML（#07 生成于此）

- `work_id` 形如 `platform:platform_id`，含 Windows 路径不安全字符（`:`），
  落盘统一经 `sanitize_key` 编码为文件名安全键（冒号→下划线，沿用
  `.scratch/smoke-test/works` 既有 `pinterest_mock-pin-1.json` 约定）。
- 本模块为**低位纯 I/O 模块**，不调用模型；也不依赖 FilesystemBackend 对象本身，
  仅以 `root_dir` 下的真实路径落盘（FilesystemBackend 的根目录即 `root_dir`，
  见 #03 `agents.build_backend`），使采集/评审/HTML 都能经真实文件交互。

数量与份额、抓取与视觉分析等语义见 spec 与 CONTEXT.md；字段结构与 #01 models.py 同一套。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from yuanma.models import (
    IndexRow,
    MinimalIndexTable,
    WorkId,
    WorkItem,
    work_item_from_dict,
    work_item_to_dict,
)


# 落地目录（相对 backend root = 项目根）与输出报告文件名。
LANDS_DIR_NAME = "collected_works"
ASSETS_DIR_NAME = "assets"
REPORT_FILENAME = "report.html"

# 文件名不安全字符：Windows 路径/保留字符与空白一律转下划线。
_UNSAFE_RE = re.compile(r'[\\/:*?"<>|\s]+')

# 1×1 PNG（冒烟测试造数据用；storage / html_report 复用，避免跨模块重复）。
ONE_PIXEL_PNG = (
    b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0dIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x00\x03\x00\x01\x87\x34\x22\x96\x00\x00\x00\x00IEND\xaeB`\x82"
)


def sanitize_key(work_id: WorkId) -> str:
    """把作品项唯一标识编码为**文件名安全**键（冒号→下划线，沿用既有约定）。

    `pinterest:mock-pin-1` → `pinterest_mock-pin-1`；非 ASCII（如「小红书」）保留。
    """
    platform = _UNSAFE_RE.sub("_", work_id.platform).strip("._")
    platform_id = _UNSAFE_RE.sub("_", work_id.platform_id).strip("._")
    return f"{platform}_{platform_id}"


def landing_root(root_dir: str | Path = ".", run_id: str | None = None) -> Path:
    """落地目录绝对路径（相对 backend root = 项目根）。

    - `run_id` 非空时落到运行隔离子目录 `collected_works/<run_id>/`，使每次运行的
      落盘/评审/报告互不污染（历史或冒烟作品不会被新一轮评审误读）；
    - `run_id` 为 None 时保持旧布局 `collected_works/`（冒烟测试沿用）。
    """
    base = Path(root_dir) / LANDS_DIR_NAME
    return base / run_id if run_id else base


def assets_dir(root_dir: str | Path = ".", run_id: str | None = None) -> Path:
    """主图目录（落地目录下 `assets/`），HTML 以其相对路径引用。"""
    return landing_root(root_dir, run_id) / ASSETS_DIR_NAME


def item_json_path(
    root_dir: str | Path, work_id: WorkId, run_id: str | None = None
) -> Path:
    """某个作品项完整信息 JSON 的绝对路径。"""
    return landing_root(root_dir, run_id) / f"{sanitize_key(work_id)}.json"


# --------------------------------------------------------------------------- #
# 落盘 / 读取                                                                #
# --------------------------------------------------------------------------- #
def save_work_item(
    root_dir: str | Path, item: WorkItem, run_id: str | None = None
) -> Path:
    """把作品项**完整信息**落盘（含筛选状态与不合格理由）。

    返回写入的 JSON 绝对路径。每次覆盖写：重筛（Review 重判）或补主图后重存即刷新。
    """
    path = item_json_path(root_dir, item.work_id, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(work_item_to_dict(item), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def save_main_image(
    root_dir: str | Path,
    work_id: WorkId,
    data: bytes,
    suffix: str = "jpg",
    run_id: str | None = None,
) -> str:
    """把作品项**主图二进制**落盘到 `assets/`，返回供 HTML 引用的**相对路径**。

    返回形如 `assets/<sanitize_key>.<suffix>`（相对落地目录，离线可用，
    #07 据此生成单页自包含 HTML）。主图源在采集/评审时按需读取。
    """
    dir_ = assets_dir(root_dir, run_id)
    dir_.mkdir(parents=True, exist_ok=True)
    name = f"{sanitize_key(work_id)}.{suffix.lstrip('.')}"
    (dir_ / name).write_bytes(data)
    return f"{ASSETS_DIR_NAME}/{name}"


def save_work_item_with_image(
    root_dir: str | Path,
    item: WorkItem,
    data: bytes,
    suffix: str = "jpg",
    run_id: str | None = None,
) -> Path:
    """落盘主图并把 `assets/` 相对路径回写进 `item.main_image`，再落盘完整信息。

    保证 #06 默认落盘路径下重建的作品项 `main_image` 即 #07 可直接引用的
    `assets/...` 相对路径，消除「主图已落盘但 JSON 未回写」的联动断裂。
    """
    item.main_image = save_main_image(root_dir, item.work_id, data, suffix, run_id)
    return save_work_item(root_dir, item, run_id)


def load_work_item(
    root_dir: str | Path, work_id: WorkId, run_id: str | None = None
) -> Optional[WorkItem]:
    """按唯一标识读取某个作品项的完整信息；未落盘返回 None。"""
    path = item_json_path(root_dir, work_id, run_id)
    if not path.exists():
        return None
    return work_item_from_dict(json.loads(path.read_text(encoding="utf-8")))


def list_work_items(root_dir: str | Path, run_id: str | None = None) -> list[WorkItem]:
    """列出落地目录下**全部已落盘作品项**（完整信息）。

    只扫落地目录顶层 `*.json`（`assets/` 仅存主图不参与，报告 `report.html` 等
    非 `.json` 文件也不误读）。`run_id` 非空时只扫该次运行的隔离子目录，从而
    评审/报告只针对本次运行作品。按文件名排序，结果稳定。
    """
    landing = landing_root(root_dir, run_id)
    if not landing.exists():
        return []
    items: list[WorkItem] = []
    for path in sorted(landing.glob("*.json")):
        items.append(work_item_from_dict(json.loads(path.read_text(encoding="utf-8"))))
    return items


def landing_abs_path(
    root_dir: str | Path, rel_to_landing: str, run_id: str | None = None
) -> Optional[Path]:
    """把相对落地目录的子路径（如 `assets/pinterest_mock-pin-1.jpg`）解析为绝对路径。

    供评审读取主图、HTML 拷贝主图时使用；非本地文件（URL / 绝对外文件）返回 None。
    仅接受落地目录内的相对路径，防目录穿越。
    """
    if not rel_to_landing:
        return None
    root = landing_root(root_dir, run_id).resolve()
    candidate = (root / rel_to_landing).resolve()
    if not candidate.is_file() or root not in candidate.parents:
        return None
    return candidate


# --------------------------------------------------------------------------- #
# 极简索引表（Minimal Index Table）                                            #
# --------------------------------------------------------------------------- #
def build_index_table(root_dir: str | Path, run_id: str | None = None) -> MinimalIndexTable:
    """从落地目录已落盘作品项构建**极简索引表**（每作一行：id/平台/作者/标题/链接）。

    采集 Agent 只把此表返回给主控 Agent（Orchestrator Agent），完整信息留在落地目录。
    """
    rows = [
        IndexRow(
            work_id=item.work_id,
            platform=item.platform,
            author=item.author,
            title=item.title,
            url=item.url,
        )
        for item in list_work_items(root_dir, run_id)
    ]
    return MinimalIndexTable(rows=rows)


# --------------------------------------------------------------------------- #
# 造数据冒烟（不调模型）：喂编造数据，验证落盘与索引返回过程/结果正常               #
# --------------------------------------------------------------------------- #
def _fabricate_work(index: int, platform: str, pid: str, author: str, title: str) -> WorkItem:
    return WorkItem(
        work_id=WorkId(platform=platform, platform_id=pid),
        url=f"https://example.com/{platform}/{pid}",
        author=author,
        title=title,
        fetched_at=datetime(2025, 1, 15, 10, index),
        raw={"note": f"编造模拟作品{index}（storage 冒烟用，无真实图片）。"},
    )


def smoke_test(root_dir: str | Path = ".") -> None:
    """冒烟测试：把编造模拟数据落盘 + 保存主图 + 构建极简索引表并打印。

    本模块不调用模型，故不触网；验证「落盘 / 主图 assets 相对路径 / 索引表」
    的过程与结果正常（#06）。与 #03 采集 Agent 的真实触网集成冒烟见 `agents.smoke_test`。
    """
    landing = landing_root(root_dir)
    mocks = [
        _fabricate_work(1, "pinterest", "mock-pin-1", "编造作者A", "模拟作品1"),
        _fabricate_work(2, "小红书", "mock-note-1", "编造作者B", "模拟作品2"),
    ]

    print("=== storage smoke: 编造数据落盘 + 主图 + 极简索引表（不调模型）===")

    # 无主图作品：基本落盘路径。
    save_work_item(root_dir, mocks[1])
    print(f"落盘(无主图): {item_json_path(root_dir, mocks[1].work_id)}")

    # 有主图作品：联动落盘，主图 assets/ 相对路径回写 main_image。
    save_work_item_with_image(root_dir, mocks[0], ONE_PIXEL_PNG, suffix="png")
    rel = mocks[0].main_image
    assert rel == "assets/pinterest_mock-pin-1.png"
    print(f"落盘(含主图): {rel}（绝对: {landing_abs_path(root_dir, rel)}）")
    print(f"落地目录: {landing}")

    table = build_index_table(root_dir)
    print("--- 极简索引表（id/平台/作者/标题/链接）---")
    for row in table.rows:
        print(f"  {row.work_id} | {row.platform} | {row.author} | {row.title} | {row.url}")

    # 回读校验：主图路径已回写；无主图作品仍为空。
    loaded = load_work_item(root_dir, mocks[0].work_id)
    assert loaded is not None and loaded.url == mocks[0].url
    assert loaded.main_image == rel
    loaded_noimg = load_work_item(root_dir, mocks[1].work_id)
    assert loaded_noimg is not None and loaded_noimg.main_image is None
    print("=== storage smoke: 落盘与索引构建完成，无异常 ===")


if __name__ == "__main__":
    import sys

    root = sys.argv[1] if len(sys.argv) > 1 else "."
    smoke_test(root_dir=root)