# SPDX-License-Identifier: MIT
"""有线表格网格拓扑检测、缺边恢复、内部断线防护与全页独立结构校验。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

import cv2
import numpy as np

from ..ocr_engine import OcrBox, OfflineOcrEngine, clean_cell_text
from .types import TableCell

_DECLARED_COUNT_RE = re.compile(r"(?:共|合计|总计|总数[：:]?|人数[：:]?)\s*(\d{1,4})\s*(?:人|名|条|项)")
_FOOTER_PREFIX_RE = re.compile(
    r"^(?:注\s*[：:]|说明\s*[：:]|备注\s*[：:]|提示\s*[：:]|制表|填报单位|审核人?|复核|打印日期|日期\s*[：:]|第\s*\d+\s*页)"
)
_HEADER_KEYWORDS = {"姓名", "序号", "学号", "编号", "工号", "性别", "班级", "部门", "课程编号", "课程名称", "组别", "项目"}


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def cluster_1d_peaks(indices: np.ndarray, min_gap: int = 12) -> list[int]:
    if len(indices) == 0:
        return []
    groups: list[list[int]] = [[int(indices[0])]]
    for idx in indices[1:]:
        v = int(idx)
        if v - groups[-1][-1] <= min_gap:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [int(round(sum(g) / len(g))) for g in groups]


def extract_line_masks(bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """提取水平与垂直表格线二值掩码（对浅阴影和斜向浅灰水印具备抗干扰性）。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape[:2]
    bin_inv = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 14
    )
    hk = max(32, w // 18)
    vk = max(32, h // 22)
    h_mask = cv2.morphologyEx(bin_inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (hk, 1)))
    v_mask = cv2.morphologyEx(bin_inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, vk)))
    h_mask = cv2.morphologyEx(h_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (11, 1)))
    v_mask = cv2.morphologyEx(v_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 11)))
    return bin_inv, h_mask, v_mask


def box_is_faint_watermark(bgr: np.ndarray, box: OcrBox) -> bool:
    """判断宽大浅灰框是否为背景水印（绝不误过滤窄单字单元格如 '1'、'男'）。"""
    h, w = bgr.shape[:2]
    x0, y0 = max(0, int(box.x0)), max(0, int(box.y0))
    x1, y1 = min(w, int(box.x1)), min(h, int(box.y1))
    bw, bh = x1 - x0, y1 - y0
    if bw < 48 or bh < 18:
        return False
    ix0, iy0 = min(x1 - 1, x0 + 2), min(y1 - 1, y0 + 2)
    ix1, iy1 = max(ix0 + 1, x1 - 2), max(iy0 + 1, y1 - 2)
    crop = cv2.cvtColor(bgr[iy0:iy1, ix0:ix1], cv2.COLOR_BGR2GRAY)
    dark_ratio = float(np.count_nonzero(crop < 130)) / float(max(crop.size, 1))
    p15 = float(np.percentile(crop, 15))
    return dark_ratio < 0.025 and p15 > 165.0


@dataclass
class WiredGridTopology:
    table_bbox: list[int]
    raw_component_bbox: list[int]
    xs: list[int]
    ys: list[int]
    cells: list[tuple[int, int, int, int]]  # (r0, c0, r1, c1) 含端点
    merges: list[tuple[int, int, int, int]]
    h_mask: np.ndarray
    v_mask: np.ndarray
    recovery_warnings: list[str] = field(default_factory=list)
    structural_errors: list[str] = field(default_factory=list)


def _build_wired_topology(
    bgr: np.ndarray,
    comp_bbox: list[int],
    h_mask: np.ndarray,
    v_mask: np.ndarray,
    ocr_items: list[OcrBox],
) -> Optional[WiredGridTopology]:
    h, w = bgr.shape[:2]
    tx0, ty0, tx1, ty1 = comp_bbox
    tw, th = tx1 - tx0, ty1 - ty0
    sub_h = h_mask[ty0:ty1, tx0:tx1]
    sub_v = v_mask[ty0:ty1, tx0:tx1]

    h_idx = np.where(np.count_nonzero(sub_h, axis=1) >= max(24, int(tw * 0.22)))[0]
    v_idx = np.where(np.count_nonzero(sub_v, axis=0) >= max(24, int(th * 0.14)))[0]

    ys_rel = cluster_1d_peaks(h_idx, min_gap=14)
    xs_rel = cluster_1d_peaks(v_idx, min_gap=14)
    if len(ys_rel) < 2 or len(xs_rel) < 2:
        return None

    ys = [ty0 + y for y in ys_rel]
    xs = [tx0 + x for x in xs_rel]
    ys = [y for i, y in enumerate(ys) if i == 0 or y - ys[i - 1] >= 14]
    xs = [x for i, x in enumerate(xs) if i == 0 or x - xs[i - 1] >= 14]
    if len(ys) < 2 or len(xs) < 2:
        return None

    med_rh = float(np.median(np.diff(ys)))
    med_cw = float(np.median(np.diff(xs)))
    recovery_warnings: list[str] = []
    struct_errors: list[str] = []

    v_tol = cv2.dilate(v_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 1)))
    h_tol = cv2.dilate(h_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 7)))

    # 1. 底部缺横线恢复与裁切检测
    ext_bottom = ty1 - ys[-1]
    if 0.35 * med_rh <= ext_bottom <= 1.85 * med_rh:
        walls = sum(
            1
            for xl in xs
            if (seg := v_tol[min(h - 1, ys[-1] + 4) : min(h, ty1), max(0, xl - 1) : min(w, xl + 2)]).shape[0] > 4
            and float(np.count_nonzero(np.any(seg > 0, axis=1))) / seg.shape[0] >= 0.45
        )
        if walls >= 2:
            ys.append(ty1)
            recovery_warnings.append(f"recovered_missing_bottom_border(ext_px={ext_bottom},walls={walls})")
            if ty1 >= h - 4:
                boxes_ext = [
                    b for b in ocr_items
                    if xs[0] - 6 <= b.cx <= xs[-1] + 6 and ys[-2] <= b.cy <= ty1 + 4
                ]
                if ext_bottom < 0.72 * med_rh or any((h - b.y1) <= 6.0 for b in boxes_ext):
                    struct_errors.append(f"bottom_edge_cropped_near_text(ext_px={ext_bottom},med_rh={med_rh:.1f})")

    # 2. 顶部缺横线恢复
    ext_top = ys[0] - ty0
    if 0.35 * med_rh <= ext_top <= 1.85 * med_rh:
        walls = sum(
            1
            for xl in xs
            if (seg := v_tol[max(0, ty0) : max(1, ys[0] - 4), max(0, xl - 1) : min(w, xl + 2)]).shape[0] > 4
            and float(np.count_nonzero(np.any(seg > 0, axis=1))) / seg.shape[0] >= 0.45
        )
        if walls >= 2:
            ys.insert(0, ty0)
            recovery_warnings.append(f"recovered_missing_top_border(ext_px={ext_top},walls={walls})")
            if ty0 <= 4 and ext_top < 0.72 * med_rh:
                struct_errors.append(f"top_edge_cropped_near_text(ext_px={ext_top},med_rh={med_rh:.1f})")

    # 3. 左侧缺竖线恢复
    ext_left = xs[0] - tx0
    if 0.35 * med_cw <= ext_left <= 2.4 * med_cw:
        lines = sum(
            1
            for yl in ys
            if (seg := h_tol[max(0, yl - 1) : min(h, yl + 2), max(0, tx0) : max(1, xs[0] - 4)]).shape[1] > 4
            and float(np.count_nonzero(np.any(seg > 0, axis=0))) / seg.shape[1] >= 0.45
        )
        if lines >= 2:
            xs.insert(0, tx0)
            recovery_warnings.append(f"recovered_missing_left_border(ext_px={ext_left},lines={lines})")

    # 4. 右侧缺竖线恢复
    ext_right = tx1 - xs[-1]
    if 0.35 * med_cw <= ext_right <= 2.4 * med_cw:
        lines = sum(
            1
            for yl in ys
            if (seg := h_tol[max(0, yl - 1) : min(h, yl + 2), min(w - 1, xs[-1] + 4) : min(w, tx1)]).shape[1] > 4
            and float(np.count_nonzero(np.any(seg > 0, axis=0))) / seg.shape[1] >= 0.45
        )
        if lines >= 2:
            xs.append(tx1)
            recovery_warnings.append(f"recovered_missing_right_border(ext_px={ext_right},lines={lines})")

    if len(ys) < 3 or len(xs) < 3:
        return None

    # 5. 检测超大行内多列堆叠文字（防 70% 内部断线静默合行）
    med_rh_curr = float(np.median(np.diff(ys)))
    new_ys = [ys[0]]
    for r_idx in range(len(ys) - 1):
        ry0, ry1 = ys[r_idx], ys[r_idx + 1]
        if (ry1 - ry0) >= max(42.0, med_rh_curr * 1.65):
            band_boxes = [
                b for b in ocr_items
                if xs[0] - 4 <= b.cx <= xs[-1] + 4 and ry0 + 2 <= b.cy <= ry1 - 2 and not box_is_faint_watermark(bgr, b)
            ]
            if len(band_boxes) >= 4:
                med_bh = float(np.median([max(8.0, b.y1 - b.y0) for b in band_boxes]))
                band_boxes.sort(key=lambda b: b.cy)
                sub_rows: list[list[OcrBox]] = []
                for b in band_boxes:
                    if sub_rows and abs(b.cy - float(np.mean([x.cy for x in sub_rows[-1]]))) <= max(10.0, med_bh * 0.6):
                        sub_rows[-1].append(b)
                    else:
                        sub_rows.append([b])
                multi_col = [
                    sr for sr in sub_rows
                    if len({next((c for c in range(len(xs) - 1) if xs[c] <= b.cx <= xs[c + 1]), -1) for b in sr} - {-1}) >= 2
                ]
                if len(multi_col) >= 2:
                    for k in range(len(multi_col) - 1):
                        g_top = int(max(b.y1 for b in multi_col[k]))
                        g_bot = int(min(b.y0 for b in multi_col[k + 1]))
                        s_y0, s_y1 = max(ry0 + 12, g_top - 4), min(ry1 - 12, g_bot + 4)
                        if s_y1 > s_y0:
                            stub_proj = np.count_nonzero(h_mask[s_y0:s_y1, xs[0]:xs[-1]], axis=1)
                            max_stub = int(stub_proj.max()) if len(stub_proj) else 0
                            if max_stub >= 12:
                                y_split = s_y0 + int(np.argmax(stub_proj))
                                new_ys.append(y_split)
                                recovery_warnings.append(f"recovered_broken_internal_hline(y={y_split},stub_px={max_stub})")
                            else:
                                struct_errors.append(
                                    f"oversized_row_with_stacked_rows_possible_missing_hline(y={ry0}..{ry1},subrows={len(multi_col)})"
                                )
        new_ys.append(ry1)
    ys = sorted(set(new_ys))

    refined_bbox = [xs[0], ys[0], xs[-1], ys[-1]]
    rows_n, cols_n = len(ys) - 1, len(xs) - 1

    elem_boxes: dict[tuple[int, int], list[OcrBox]] = {}
    for item in ocr_items:
        if not (refined_bbox[0] - 2 <= item.cx <= refined_bbox[2] + 2 and refined_bbox[1] - 2 <= item.cy <= refined_bbox[3] + 2):
            continue
        if box_is_faint_watermark(bgr, item):
            continue
        rh = next((r for r in range(rows_n) if ys[r] <= item.cy <= ys[r + 1]), -1)
        ch = next((c for c in range(cols_n) if xs[c] <= item.cx <= xs[c + 1]), -1)
        if rh >= 0 and ch >= 0:
            elem_boxes.setdefault((rh, ch), []).append(item)

    # 6. Union-Find 还原真实合并单元格（同时防护内部断线误合并）
    parent = {(r, c): (r, c) for r in range(rows_n) for c in range(cols_n)}

    def find(a: tuple[int, int]) -> tuple[int, int]:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: tuple[int, int], b: tuple[int, int]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    broken_v = 0
    broken_h = 0

    for r in range(rows_n):
        ry0, ry1 = min(ys[r] + 4, ys[r + 1] - 1), max(ys[r] + 5, ys[r + 1] - 4)
        seg_len = max(1, ry1 - ry0)
        for c in range(cols_n - 1):
            x_div = xs[c + 1]
            col_slice = v_tol[ry0:ry1, max(0, x_div - 1) : min(w, x_div + 2)]
            cov = float(np.count_nonzero(np.any(col_slice > 0, axis=1))) / seg_len
            if cov < 0.38:
                lbs, rbs = elem_boxes.get((r, c), []), elem_boxes.get((r, c + 1), [])
                both_sep = bool(lbs) and bool(rbs) and max(b.x1 for b in lbs) <= x_div + 4 and min(b.x0 for b in rbs) >= x_div - 4
                if both_sep or (cov >= 0.14 and bool(lbs) and bool(rbs)):
                    broken_v += 1
                    continue
                union((r, c), (r, c + 1))

    for c in range(cols_n):
        cx0, cx1 = min(xs[c] + 4, xs[c + 1] - 1), max(xs[c] + 5, xs[c + 1] - 4)
        seg_len = max(1, cx1 - cx0)
        for r in range(rows_n - 1):
            y_div = ys[r + 1]
            row_slice = h_tol[max(0, y_div - 1) : min(h, y_div + 2), cx0:cx1]
            cov = float(np.count_nonzero(np.any(row_slice > 0, axis=0))) / seg_len
            if cov < 0.38:
                tbs, bbs = elem_boxes.get((r, c), []), elem_boxes.get((r + 1, c), [])
                both_sep = bool(tbs) and bool(bbs) and max(b.y1 for b in tbs) <= y_div + 4 and min(b.y0 for b in bbs) >= y_div - 4
                if both_sep or (cov >= 0.12 and (bool(tbs) or bool(bbs))):
                    broken_h += 1
                    continue
                union((r, c), (r + 1, c))

    if broken_v > 0:
        recovery_warnings.append(f"broken_internal_vertical_divider_guarded({broken_v})")
    if broken_h > 0:
        recovery_warnings.append(f"broken_internal_horizontal_divider_guarded({broken_h})")

    groups: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for rc in parent:
        groups.setdefault(find(rc), []).append(rc)

    cell_rects: list[tuple[int, int, int, int]] = []
    merges: list[tuple[int, int, int, int]] = []
    for members in groups.values():
        r0, r1 = min(m[0] for m in members), max(m[0] for m in members)
        c0, c1 = min(m[1] for m in members), max(m[1] for m in members)
        if (r1 - r0 + 1) * (c1 - c0 + 1) != len(members):
            for r, c in members:
                cell_rects.append((r, c, r, c))
        else:
            cell_rects.append((r0, c0, r1, c1))
            if r1 > r0 or c1 > c0:
                merges.append((r0, c0, r1, c1))

    cell_rects.sort()
    merges.sort()
    return WiredGridTopology(
        table_bbox=refined_bbox,
        raw_component_bbox=comp_bbox,
        xs=xs,
        ys=ys,
        cells=cell_rects,
        merges=merges,
        h_mask=h_mask,
        v_mask=v_mask,
        recovery_warnings=recovery_warnings,
        structural_errors=struct_errors,
    )


def detect_all_wired_grids(bgr: np.ndarray, ocr_items: list[OcrBox]) -> list[WiredGridTopology]:
    """检出页面中全部有效有线表格（按面积从大到小排序）。"""
    h, w = bgr.shape[:2]
    _, h_mask, v_mask = extract_line_masks(bgr)
    combined = cv2.dilate(
        cv2.bitwise_or(h_mask, v_mask),
        cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)),
        iterations=1,
    )
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(combined, connectivity=8)
    candidates: list[tuple[int, list[int]]] = []
    for lbl in range(1, num_labels):
        x, y, bw, bh, _ = stats[lbl]
        if bw < w * 0.22 or bh < h * 0.08:
            continue
        if np.count_nonzero(h_mask[y : y + bh, x : x + bw]) < bw * 1.4:
            continue
        if np.count_nonzero(v_mask[y : y + bh, x : x + bw]) < bh * 1.4:
            continue
        candidates.append((int(bw * bh), [int(x), int(y), int(x + bw), int(y + bh)]))

    candidates.sort(key=lambda t: t[0], reverse=True)
    topos: list[WiredGridTopology] = []
    for _, bbox in candidates:
        topo = _build_wired_topology(bgr, bbox, h_mask, v_mask, ocr_items)
        if topo is not None:
            topos.append(topo)
    return topos


def _cell_has_dark_ink(bgr: np.ndarray, bbox: list[int]) -> bool:
    """判断有线空格内部是否存在真正的深色正文墨迹（排除空位与浅灰水印）。"""
    h, w = bgr.shape[:2]
    x0, y0, x1, y1 = bbox
    ix0, iy0 = min(w - 1, x0 + 6), min(h - 1, y0 + 5)
    ix1, iy1 = max(ix0 + 1, x1 - 6), max(iy0 + 1, y1 - 5)
    if ix1 - ix0 < 8 or iy1 - iy0 < 8:
        return False
    crop = cv2.cvtColor(bgr[iy0:iy1, ix0:ix1], cv2.COLOR_BGR2GRAY)
    bg = float(np.percentile(crop, 85))
    dark_mask = (crop < min(135.0, bg - 52.0)).astype(np.uint8)
    dark_px = int(np.count_nonzero(dark_mask))
    if dark_px < 18:
        return False
    ratio = dark_px / float(crop.size)
    return 0.008 <= ratio <= 0.65


def populate_wired_table(
    bgr: np.ndarray,
    topo: WiredGridTopology,
    ocr_items: list[OcrBox],
    ocr_engine: OfflineOcrEngine,
    *,
    conf_thresh: float = 0.88,
) -> tuple[list[list[str]], list[TableCell], list[str]]:
    """将全页 OCR 框映射到有线单元格，并对偶发漏检的深色单字格定点补识。"""
    rows_n, cols_n = len(topo.ys) - 1, len(topo.xs) - 1
    grid = [["" for _ in range(cols_n)] for _ in range(rows_n)]
    tx0, ty0, tx1, ty1 = topo.table_bbox

    elem_to_cell: dict[tuple[int, int], int] = {}
    for idx, (r0, c0, r1, c1) in enumerate(topo.cells):
        for rr in range(r0, r1 + 1):
            for cc in range(c0, c1 + 1):
                elem_to_cell[(rr, cc)] = idx

    cell_boxes: dict[int, list[OcrBox]] = {i: [] for i in range(len(topo.cells))}
    warnings: list[str] = []
    straddle_count = 0

    for item in ocr_items:
        if not (tx0 - 4 <= item.cx <= tx1 + 4 and ty0 - 4 <= item.cy <= ty1 + 4):
            continue
        if box_is_faint_watermark(bgr, item):
            continue
        r_hit = next((r for r in range(rows_n) if topo.ys[r] <= item.cy <= topo.ys[r + 1]), -1)
        c_hit = next((c for c in range(cols_n) if topo.xs[c] <= item.cx <= topo.xs[c + 1]), -1)
        if r_hit < 0 or c_hit < 0:
            continue
        cidx = elem_to_cell[(r_hit, c_hit)]
        r0, c0, r1, c1 = topo.cells[cidx]
        bx0, by0, bx1, by1 = topo.xs[c0], topo.ys[r0], topo.xs[c1 + 1], topo.ys[r1 + 1]
        inter = max(0.0, min(item.x1, bx1) - max(item.x0, bx0)) * max(0.0, min(item.y1, by1) - max(item.y0, by0))
        area = max(1.0, (item.x1 - item.x0) * (item.y1 - item.y0))
        if inter / area < 0.55:
            straddle_count += 1
        cell_boxes[cidx].append(item)

    if straddle_count > 0:
        warnings.append(f"text_boxes_straddling_grid_lines({straddle_count})")

    out_cells: list[TableCell] = []
    for idx, (r0, c0, r1, c1) in enumerate(topo.cells):
        bbox = [topo.xs[c0], topo.ys[r0], topo.xs[c1 + 1], topo.ys[r1 + 1]]
        assigned = cell_boxes[idx]
        if assigned:
            assigned.sort(key=lambda b: (round(b.cy / 14.0), b.cx))
            raw = " ".join(b.raw_text for b in assigned)
            txt = clean_cell_text("".join(b.text for b in assigned))
            conf = float(min(b.confidence for b in assigned))
            uncertain = conf < conf_thresh
            reasons = [f"low_confidence({conf:.3f})"] if uncertain else []
            src = "ocr"
        elif _cell_has_dark_ink(bgr, bbox):
            x0, y0, x1, y1 = bbox
            crop = bgr[max(0, y0 + 3) : max(1, y1 - 3), max(0, x0 + 3) : max(1, x1 - 3)]
            txt, conf = ocr_engine.recognize_single_cell(crop)
            raw = txt
            uncertain = bool(txt) and (conf is None or conf < conf_thresh)
            reasons = ["targeted_cell_rescue"] + ([f"low_confidence({conf:.3f})"] if (conf is not None and conf < conf_thresh) else [])
            src = "ocr" if txt else "empty"
        else:
            raw, txt, conf, uncertain, reasons, src = "", "", None, False, [], "empty"

        grid[r0][c0] = txt
        out_cells.append(
            TableCell(
                r0=r0,
                c0=c0,
                rowspan=r1 - r0 + 1,
                colspan=c1 - c0 + 1,
                text=txt,
                raw_text=raw,
                confidence=conf,
                bbox=bbox,
                uncertain=uncertain,
                reasons=reasons,
                source=src,
            )
        )

    return grid, out_cells, warnings


def _is_footer_or_note_box(box: OcrBox, col_widths: list[int], med_box_h: float) -> bool:
    txt = box.text.strip()
    if not txt or _FOOTER_PREFIX_RE.match(txt):
        return True
    max_cw = max(col_widths) if col_widths else 150
    if (box.x1 - box.x0) > max(260.0, max_cw * 1.45) and len(txt) >= 10:
        return True
    if (box.y1 - box.y0) > med_box_h * 1.38 and len(txt) >= 6:
        return True
    return False


def verify_full_page_integrity(
    bgr: np.ndarray,
    topo: WiredGridTopology,
    grid: list[list[str]],
    ocr_items: list[OcrBox],
    other_table_bboxes: list[list[int]],
) -> tuple[list[str], Optional[str]]:
    """独立于已检测表格框的全页完整性校验（防表外孤儿数据行、裁切与表头声明人数不符）。"""
    h, _w = bgr.shape[:2]
    tx0, ty0, tx1, ty1 = topo.table_bbox
    xs, ys = topo.xs, topo.ys
    col_widths = [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]
    row_heights = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
    med_rh = float(np.median(row_heights)) if row_heights else 48.0
    med_cw = float(np.median(col_widths)) if col_widths else 120.0

    inside_boxes = [
        b for b in ocr_items
        if tx0 - 4 <= b.cx <= tx1 + 4 and ty0 - 4 <= b.cy <= ty1 + 4 and not box_is_faint_watermark(bgr, b)
    ]
    med_box_h = float(np.median([max(8.0, b.y1 - b.y0) for b in inside_boxes])) if inside_boxes else 24.0

    warnings = list(topo.recovery_warnings)
    errors = list(topo.structural_errors)

    def _in_other_table(box: OcrBox) -> bool:
        return any(ox0 - 6 <= box.cx <= ox1 + 6 and oy0 - 6 <= box.cy <= oy1 + 6 for ox0, oy0, ox1, oy1 in other_table_bboxes)

    def _fits_single_col(box: OcrBox) -> bool:
        return any(box.x0 >= xs[c] - 12 and box.x1 <= xs[c + 1] + 12 for c in range(len(xs) - 1))

    below_orphans: list[OcrBox] = []
    above_orphans: list[OcrBox] = []
    left_orphans: list[OcrBox] = []
    right_orphans: list[OcrBox] = []

    for b in ocr_items:
        if _in_other_table(b) or box_is_faint_watermark(bgr, b):
            continue
        if tx0 - 4 <= b.cx <= tx1 + 4 and ty0 - 4 <= b.cy <= ty1 + 4:
            continue
        if ty1 < b.cy <= ty1 + max(28.0, med_rh * 1.55) and (tx0 - 12 <= b.cx <= tx1 + 12):
            if not _is_footer_or_note_box(b, col_widths, med_box_h) and _fits_single_col(b):
                below_orphans.append(b)
        elif ty0 - max(28.0, med_rh * 1.45) <= b.cy < ty0 and (tx0 - 12 <= b.cx <= tx1 + 12):
            if not _is_footer_or_note_box(b, col_widths, med_box_h) and _fits_single_col(b):
                above_orphans.append(b)
        elif tx0 - max(45.0, med_cw * 1.75) <= b.cx < tx0 and (ty0 <= b.cy <= ty1):
            if not _is_footer_or_note_box(b, col_widths, med_box_h):
                left_orphans.append(b)
        elif tx1 < b.cx <= tx1 + max(45.0, med_cw * 1.75) and (ty0 <= b.cy <= ty1):
            if not _is_footer_or_note_box(b, col_widths, med_box_h):
                right_orphans.append(b)

    if below_orphans:
        cols_hit = {next((c for c in range(len(xs) - 1) if xs[c] - 10 <= b.cx <= xs[c + 1] + 10), -1) for b in below_orphans}
        if len(below_orphans) >= 2 or (0 in cols_hit or 1 in cols_hit):
            errors.append(f"orphaned_aligned_row_below_table(boxes={len(below_orphans)})")
    if len(above_orphans) >= 2:
        errors.append(f"orphaned_aligned_row_above_table(boxes={len(above_orphans)})")
    if len(left_orphans) >= 2:
        errors.append(f"orphaned_aligned_col_left_of_table(boxes={len(left_orphans)})")
    if len(right_orphans) >= 2:
        errors.append(f"orphaned_aligned_col_right_of_table(boxes={len(right_orphans)})")

    text_in_grid = sum(len(_compact(v)) for row in grid for v in row)
    text_in_inside = sum(len(_compact(b.text)) for b in inside_boxes)
    if text_in_inside > 20 and (text_in_grid / max(text_in_inside, 1)) < 0.85:
        errors.append(f"wired_grid_text_loss(retention={text_in_grid / max(text_in_inside, 1):.2%})")

    # 通用表头总数声明检查（如 "共30人"、"合计10项"）
    declared_count: Optional[int] = None
    title_cands: list[str] = [" ".join(v for v in grid[0] if v)] if grid else []
    for b in ocr_items:
        if ty0 - 140 <= b.cy < ty0 and tx0 - 40 <= b.cx <= tx1 + 40:
            title_cands.append(b.text)
    for cand in title_cands:
        m = _DECLARED_COUNT_RE.search(cand)
        if m:
            val = int(m.group(1))
            if 2 <= val <= 500:
                declared_count = val
                break

    if declared_count is not None and len(grid) >= 2:
        data_start = 1 if any(r0 == 0 and c0 == 0 and c1 >= len(grid[0]) - 1 for r0, c0, _r1, c1 in topo.merges) else 0
        if data_start < len(grid) and ({_compact(v) for v in grid[data_start] if v} & _HEADER_KEYWORDS):
            data_start += 1
        nonempty_rows = sum(1 for row in grid[data_start:] if any(_compact(v) for v in row))
        if nonempty_rows != declared_count:
            errors.append(f"header_declared_count_mismatch(declared={declared_count},actual={nonempty_rows})")

    if ty1 >= h - 3:
        edge_boxes = [b for b in inside_boxes if (h - b.y1) <= 4.0]
        if edge_boxes and not any("bottom_edge_cropped" in e for e in errors):
            last_rh = float(row_heights[-1]) if row_heights else med_rh
            has_missing_bottom = any("recovered_missing_bottom_border" in w for w in warnings)
            # OCR 框会延伸至完整的底线，不能据此断定文字本身已截断。
            # 只有末行高度正常且存在真实、连续的底线，才允许降为提醒。
            band = bgr[max(0, ys[-1] - 3):min(h, ys[-1] + 3), max(0, xs[0]):min(_w, xs[-1])]
            closed = False
            if band.size:
                gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
                closed = bool(np.any(np.mean(gray < 128, axis=1) >= 0.85))
            text_clipped = not closed and any((h - b.y1) <= 1.0 for b in edge_boxes)
            row_shortened = last_rh < 0.72 * med_rh
            if not has_missing_bottom and not text_clipped and not row_shortened and not errors:
                warnings.append(f"table_bottom_touches_image_edge(boxes={len(edge_boxes)})")
            else:
                errors.append(f"table_bottom_touches_image_edge(boxes={len(edge_boxes)})")

    return sorted(set(warnings)), ("; ".join(sorted(set(errors))) if errors else None)
