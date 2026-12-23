# SPDX-License-Identifier: MIT
"""列摘 v0.3 纯文字提取数据模型与基本阅读顺序拼装（保留换行、英文空格与前导零）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Any, Optional

from .ocr_engine import OcrBox

_ASCII_CLOSE_PUNCT = set(".,:;!?)]}%")
_ASCII_OPEN_PUNCT = set("([{$")


@dataclass
class TextLine:
    """按基本阅读顺序拼装后的单行纯文字及其原图包围框。"""

    text: str
    bbox: list[int]  # 原图坐标系 [x0, y0, x1, y1]
    box_count: int = 1
    avg_confidence: Optional[float] = None


@dataclass
class TextDocument:
    """面向 GUI 的可编辑纯文字结果对象，支持未保存编辑追踪与恢复原文。"""

    text: str
    lines: list[TextLine] = field(default_factory=list)
    elapsed_sec: float = 0.0
    route_used: str = "ocr_text"
    meta: dict[str, Any] = field(default_factory=dict)

    original_text: Optional[str] = None
    _saved_text_snapshot: Optional[str] = None

    def __post_init__(self) -> None:
        if self.original_text is None:
            self.original_text = self.text
        if self._saved_text_snapshot is None:
            self._saved_text_snapshot = self.text

    @property
    def is_edited(self) -> bool:
        return self.text != self.original_text

    @property
    def line_count(self) -> int:
        if not self.text:
            return 0
        return len(self.text.splitlines())

    @property
    def char_count(self) -> int:
        return len(self.text)

    def set_text(self, new_text: str) -> None:
        self.text = new_text

    def reset_text(self) -> str:
        assert self.original_text is not None
        self.text = self.original_text
        return self.text

    def mark_saved(self) -> None:
        self._saved_text_snapshot = self.text

    def has_unsaved_edits(self) -> bool:
        return self.text != self._saved_text_snapshot


class _LineCluster:
    def __init__(self, box: OcrBox) -> None:
        self.boxes: list[OcrBox] = [box]
        self.y0: float = box.y0
        self.y1: float = box.y1
        self.cy: float = box.cy
        self.h: float = max(1.0, box.y1 - box.y0)

    def add(self, box: OcrBox) -> None:
        self.boxes.append(box)
        self.y0 = float(median(b.y0 for b in self.boxes))
        self.y1 = float(median(b.y1 for b in self.boxes))
        self.cy = float(median(b.cy for b in self.boxes))
        self.h = max(1.0, self.y1 - self.y0)


def _needs_space_between(prev_text: str, next_text: str, gap: float, ref_h: float) -> bool:
    if not prev_text or not next_text:
        return False
    lc = prev_text[-1]
    rc = next_text[0]
    if lc.isspace() or rc.isspace():
        return False

    # 同一行两段文字有明显水平间距时（如键值或分栏），保留空格
    if gap >= 0.45 * ref_h:
        return True

    # 紧贴英文闭标点前不强插空格
    if rc in _ASCII_CLOSE_PUNCT and gap < 0.35 * ref_h:
        return False

    # 英文/数字/符号相邻且存在词间距，保留英文空格
    if lc.isascii() and rc.isascii():
        if (lc.isalnum() or lc in _ASCII_CLOSE_PUNCT or lc in "\"'") and (
            rc.isalnum() or rc in _ASCII_OPEN_PUNCT or rc in "\"'+-"
        ):
            if gap >= 0.08 * ref_h:
                return True

    # 中英/数字混排存在较明显间距时保留空格
    if (lc.isascii() != rc.isascii()) and gap >= 0.30 * ref_h:
        return True

    return False


def _group_lines(valid: list[OcrBox]) -> list[_LineCluster]:
    ordered = sorted(valid, key=lambda b: (b.cy, b.x0))
    clusters: list[_LineCluster] = []

    for box in ordered:
        b_h = max(1.0, box.y1 - box.y0)
        best_cluster: Optional[_LineCluster] = None
        best_dist = float("inf")
        for cl in clusters:
            overlap = min(box.y1, cl.y1) - max(box.y0, cl.y0)
            min_h = max(1.0, min(b_h, cl.h))
            max_h = max(1.0, max(b_h, cl.h))
            cy_dist = abs(box.cy - cl.cy)
            same_line = (overlap >= 0.48 * min_h and cy_dist <= 0.65 * max_h) or (
                cy_dist <= 0.40 * min_h
            )
            if same_line and cy_dist < best_dist:
                best_dist = cy_dist
                best_cluster = cl

        if best_cluster is not None:
            best_cluster.add(box)
        else:
            clusters.append(_LineCluster(box))

    clusters.sort(key=lambda cl: (cl.cy, min(b.x0 for b in cl.boxes)))
    return clusters


def _column_order(rows: list[_LineCluster]) -> list[_LineCluster]:
    """只对存在稳定中缝、两侧均有连续正文的区域分栏；不拆单个 OCR 框。"""
    if len(rows) < 3:
        return rows
    height = max(1.0, median(row.h for row in rows))
    left = min(box.x0 for row in rows for box in row.boxes)
    width = max(box.x1 for row in rows for box in row.boxes) - left
    if width < 14 * height:
        return rows
    # 标题、页脚等跨栏行作为边界。正文行不要求左右严格对齐。
    pad = max(0.58 * height, width * 0.012)
    best = None
    best_score = 0
    for pct in (50, 48, 52, 46, 54, 44, 56, 42, 58, 40, 60, 38, 62):
        mid = left + width * pct / 100
        start = 0
        first = [None, None]
        last = [-1, -1]
        counts = [0, 0]
        for i, row in enumerate(rows):
            if any(b.x0 < mid + pad and b.x1 > mid - pad for b in row.boxes):
                start = i + 1
                first = [None, None]
                last = [-1, -1]
                counts = [0, 0]
                continue
            for side in (0, 1):
                group = [b for b in row.boxes if int(b.cx >= mid) == side]
                if not group:
                    continue
                if first[side] is None:
                    first[side] = i
                last[side] = i
                # 短标签、编号或表格值不能单独构成正文证据。
                if any(b.x1 - b.x0 >= width * 0.17 and
                       sum(ch.isalpha() for ch in b.text) >= 8 for b in group):
                    counts[side] += 1
            if min(counts) < 2 or min(last) - max(first) < 2:
                continue
            score = min(counts) * 2 + sum(counts)
            if score > best_score:
                best_score = score
                best = (start, mid, first.copy())
    if best is None:
        return rows
    start, mid, first = best
    # 不把仅在一侧出现的页眉/页码卷进正文。从左右都出现的位置向两端找。
    a = max(first)
    while a > start and rows[a].cy - rows[a - 1].cy <= 1.6 * height:
        a -= 1
    end = a
    for i in range(a, len(rows)):
        if any(b.x0 < mid + pad and b.x1 > mid - pad for b in rows[i].boxes):
            break
        end = i + 1
    while end > a and len(rows[end - 1].boxes) == 1:
        tail = rows[end - 1].boxes[0].text.strip()
        if not tail or not all(ch in '0123456789 /-–第页共' for ch in tail):
            break
        end -= 1
    result = rows[:a]
    for side in (0, 1):
        column = [b for row in rows[a:end] for b in row.boxes if int(b.cx >= mid) == side]
        if len(column) < 3:
            return rows
        result.extend(_group_lines(column))
    return result + rows[end:]


def assemble_plain_text(
    ocr_items: list[OcrBox],
    *,
    bbox_offset: tuple[int, int] = (0, 0),
) -> tuple[str, list[TextLine]]:
    """将 OCR 文本框按阅读顺序（规则双栏先左后右，其余按行）拼装为纯文本与行信息。"""
    valid = [item for item in ocr_items if item.text]
    if not valid:
        return "", []

    clusters = _column_order(_group_lines(valid))

    ox, oy = bbox_offset
    lines: list[TextLine] = []
    line_texts: list[str] = []

    for cl in clusters:
        row_boxes = sorted(cl.boxes, key=lambda b: (b.x0, b.cx))
        parts: list[str] = [row_boxes[0].text]
        prev = row_boxes[0]
        for curr in row_boxes[1:]:
            gap = curr.x0 - prev.x1
            ref_h = max(1.0, 0.5 * ((prev.y1 - prev.y0) + (curr.y1 - curr.y0)))
            if _needs_space_between(prev.text, curr.text, gap, ref_h):
                parts.append(" ")
            parts.append(curr.text)
            prev = curr

        text_line = "".join(parts)
        x0 = int(round(min(b.x0 for b in row_boxes))) + ox
        y0 = int(round(min(b.y0 for b in row_boxes))) + oy
        x1 = int(round(max(b.x1 for b in row_boxes))) + ox
        y1 = int(round(max(b.y1 for b in row_boxes))) + oy
        confs = [b.confidence for b in row_boxes if b.confidence is not None]
        avg_conf = round(sum(confs) / len(confs), 4) if confs else None

        lines.append(
            TextLine(
                text=text_line,
                bbox=[x0, y0, x1, y1],
                box_count=len(row_boxes),
                avg_confidence=avg_conf,
            )
        )
        line_texts.append(text_line)

    return "\n".join(line_texts), lines
