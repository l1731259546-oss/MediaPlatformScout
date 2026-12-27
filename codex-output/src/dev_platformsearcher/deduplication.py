"""Deterministic, non-destructive grouping of captures for a single task."""

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache

from .task_state import WorkKey
from .work_store import Capture, MediaRef, WorkStore


@dataclass(frozen=True, slots=True)
class Match:
    key: WorkKey
    reason: str
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Group:
    representative: Capture
    members: tuple[Match, ...]


@dataclass(frozen=True, slots=True)
class Hint:
    left: WorkKey
    right: WorkKey
    reason: str


@dataclass(frozen=True, slots=True)
class Result:
    groups: tuple[Group, ...]
    hints: tuple[Hint, ...]
    unavailable: tuple[WorkKey, ...]


@dataclass(frozen=True, slots=True)
class _Pixels:
    width: int
    height: int
    rgba: bytes

    def samples(self) -> bytes:
        # Small comparison grid for hints only. Never merge on sampled pixels.
        grid = bytearray()
        for y in range(16):
            row = ((2*y + 1)*self.height // 32)*self.width
            for x in range(16):
                i = 4 * (row + (2*x + 1)*self.width // 32)
                grid.extend(self.rgba[i:i+4])
        return bytes(grid)

    def center(self) -> bytes:
        # A crop retaining at least 60% of the area necessarily retains this strip.
        offset = 4 * ((self.height // 2)*self.width + self.width*9 // 20)
        return self.rgba[offset:offset + 4*max(1, self.width // 10)]


@dataclass(frozen=True, slots=True)
class _ImageIndex:
    item: MediaRef
    width: int
    height: int
    grid: bytes
    center: bytes

    def may_contain_crop(self, current: _Pixels) -> bool:
        w, h = self.width, self.height
        a, b = w*h, current.width*current.height
        if min(a,b) < 0.6 * max(a,b) or min(w,h,current.width,current.height) < 32:
            return False
        return ((w <= current.width and h <= current.height)
                or (w >= current.width and h >= current.height)) and self.center in current.rgba


def _decode(store: WorkStore, item: MediaRef) -> _Pixels | None:
    """Optional bounded single-image decoding, with no URLs or shell arguments."""
    codec = {"image/png": "png", "image/jpeg": "mjpeg"}.get(item.mime.lower())
    binary = shutil.which("ffmpeg")
    if not codec or not binary or item.size > 32 * 1024 * 1024:
        return None
    try:
        with store.open_media(item.ref) as stream:
            data = stream.read()
        if hashlib.sha256(data).hexdigest() != item.sha256:
            return None
        if codec == "png" and b"acTL" in data.partition(b"IDAT")[0]:
            return None  # Do not compare animations by their first frame.
        raw = subprocess.run(
            [binary, "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
             "-f", "image2pipe", "-c:v", codec, "-threads", "1", "-max_pixels", "4194304",
             "-i", "pipe:0", "-frames:v", "1", "-pix_fmt", "rgba", "-c:v", "pam",
             "-threads", "1", "-f", "image2pipe", "pipe:1"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
            timeout=5, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    header, _, pixels = raw.partition(b"ENDHDR\n")
    dims = re.search(rb"WIDTH (\d+)\nHEIGHT (\d+)\nDEPTH 4\n", header)
    if dims:
        w, h = map(int, dims.groups())
        if 0 < w * h <= 4194304 and len(pixels) == w * h * 4:
            return _Pixels(w, h, pixels)
    return None


def _is_crop(small: _Pixels, large: _Pixels) -> bool:
    """Require a full, contiguous, pixel-exact rectangle, not just common patches."""
    w, h = small.width, small.height
    if (min(w, h) < 32 or w > large.width or h > large.height
            or w*h < 0.6*large.width*large.height or w*h == large.width*large.height):
        return False
    # Avoid flat or repeated backgrounds, where placement is ambiguous.
    stride = 4*w
    row = h // 2
    anchor = small.rgba[row*stride:(row+1)*stride]
    if len(set(anchor)) < 16:
        return False
    pos = large.rgba.find(anchor)
    if pos < 0 or pos % 4 or large.rgba.find(anchor, pos+1) >= 0:
        return False
    y, x = divmod(pos // 4, large.width)
    top = y - row
    if top < 0 or top+h > large.height or x+w > large.width:
        return False
    for i in range(h):
        start = 4*((top+i)*large.width+x)
        if small.rgba[i*stride:(i+1)*stride] != large.rgba[start:start+stride]:
            return False
    return True


def _signature(capture: Capture) -> tuple:
    # Covers, frames and subtitles alone never establish video identity.
    primary = [m for m in capture.media if m.kind in ("image", "video")]
    if (capture.missing or not primary
            or any(m.kind not in ("image", "video", "frame", "cover", "subtitle") for m in capture.media)
            or (len(primary) != len(capture.media) and not any(m.kind == "video" for m in primary))):
        return ()
    return tuple(sorted((m.kind, m.size, m.sha256) for m in primary))


def _field(capture: Capture, name: str) -> str:
    value = capture.metadata.get(name)
    return value.strip() if isinstance(value, str) else ""


def _near(a: bytes, b: bytes) -> bool:
    if not a or not b or len(set(a)) < 16 or len(set(b)) < 16:
        return False
    return sum(abs(x-y) <= 6 for x, y in zip(a, b)) >= 0.94*len(a)


def deduplicate(store: WorkStore, *, version: int | None = None,
                by_project: bool = False, compare_images: bool = True) -> Result:
    """Group candidates, or only approved captures if a requirement version is supplied.

    The input remains intact. Rebuilding from saved captures also reproduces the
    hints after reopening a task under the same decoder and policy.
    """
    if version is not None and (type(version) is not int or
                                version not in {r.version for r in store.task.requirements()}):
        raise ValueError("未知需求版本")
    if type(by_project) is not bool or type(compare_images) is not bool:
        raise TypeError("查重选项必须为布尔值")

    @lru_cache(maxsize=2)
    def pixels(item: MediaRef) -> _Pixels | None:
        return _decode(store, item)

    groups: list[list[Match]] = []
    representatives: list[Capture] = []
    hints: list[Hint] = []
    unavailable: list[WorkKey] = []
    exact: dict[tuple, int] = {}
    projects: dict[tuple[str, str], int] = {}
    images: dict[int, _ImageIndex] = {}
    for key in store.keys():
        history = store.captures(key)
        if version is None:
            chosen = next((c for c in reversed(history) if c.media), history[-1])
        else:
            reviews = store.reviews(key, version)
            if not reviews or reviews[-1].decision != "通过":
                continue
            chosen = next(c for c in history if c.id == reviews[-1].capture_id)
        sources = tuple(dict.fromkeys(c.source for c in history))
        signature = _signature(chosen)
        project = _field(chosen, "project_id") if by_project else ""
        group = exact.get(signature)
        reason = "相同原始媒体"
        if group is None and project:
            group = projects.get((key.platform, project))
            reason = "同平台同项目 ID"

        image = None
        pending = []
        if (group is None and compare_images and signature and len(chosen.media) == 1
                and chosen.media[0].kind == "image"):
            item = chosen.media[0]
            current = pixels(item)
            if current is None:
                unavailable.append(key)
            else:
                samples = current.samples()
                image = _ImageIndex(item, current.width, current.height, samples, current.center())
                for index, prior in images.items():
                    same_size = (prior.width, prior.height) == (current.width, current.height)
                    if same_size and samples != prior.grid:
                        if _near(samples, prior.grid):
                            pending.append(Hint(representatives[index].key, key, "图像局部差异，可能含水印"))
                        continue
                    if not same_size and not prior.may_contain_crop(current):
                        if _near(samples, prior.grid):
                            pending.append(Hint(representatives[index].key, key, "图像近似，需人工确认"))
                        continue
                    other = pixels(prior.item)
                    if other is not None and (current == other or _is_crop(current, other)
                                              or _is_crop(other, current)):
                        group = index
                        reason = "相同像素" if same_size else "已核实裁剪"
                        break
                    if _near(samples, prior.grid):
                        pending.append(Hint(representatives[index].key, key, "图像近似，需人工确认"))

        if group is None:
            group = len(groups)
            reason = "首次收录"
            groups.append([])
            if image is not None:
                images[group] = image
            already_reported = {h.left for h in pending}
            title = _field(chosen, "title")
            hashes = {m.sha256 for m in chosen.media}
            for previous in representatives:
                if previous.key in already_reported:
                    continue
                if any(m.sha256 in hashes for m in previous.media):
                    pending.append(Hint(previous.key, key, "部分材料相同，无法确认整件重复"))
                elif title and title == _field(previous, "title"):
                    pending.append(Hint(previous.key, key, "同标题，内容待确认"))
            hints.extend(pending)
            representatives.append(chosen)
        groups[group].append(Match(key, reason, sources))
        if signature:
            exact.setdefault(signature, group)
        if project:
            projects.setdefault((key.platform, project), group)

    return Result(tuple(Group(c, tuple(m)) for c, m in zip(representatives, groups, strict=True)),
                  tuple(hints), tuple(unavailable))
