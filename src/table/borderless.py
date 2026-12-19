# SPDX-License-Identifier: GPL-3.0-only
"""无框线/弱框线表格识别：坐标聚类、懒加载 RapidLayout + SLANet-plus 置信度回填与严格交叉验证。"""

from __future__ import annotations

import re
from typing import Optional

import numpy as np
from rapid_table.utils.utils import format_ocr_results

from ..ocr_engine import OcrBox, clean_cell_text
from .types import TableCell, parse_html_table_to_grid
from .wired_grid import box_is_faint_watermark, cluster_1d_peaks, extract_line_masks


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def cluster_borderless_table(
    bgr: np.ndarray,
    ocr_items: list[OcrBox],
    crop_bbox: Optional[list[int]] = None,
    conf_thresh: float = 0.88,
) -> tuple[list[list[str]], list[TableCell], Optional[list[int]], list[str]]:
    """基于 OCR 文本坐标的无框线/三线表行列聚类。"""
    h, w = bgr.shape[:2]
    warnings: list[str] = []

    y_min, y_max, x_min, x_max = 0, h, 0, w
    if crop_bbox is not None:
        x_min, y_min, x_max, y_max = crop_bbox
    else:
        _, h_mask, _ = extract_line_masks(bgr)
        h_lines = cluster_1d_peaks(np.where(np.count_nonzero(h_mask, axis=1) >= int(w * 0.42))[0], min_gap=16)
        if len(h_lines) >= 2:
            y_min, y_max = h_lines[0], h_lines[-1]

    items = [
        b for b in ocr_items
        if (x_min - 5 <= b.cx <= x_max + 5)
        and (y_min - 5 <= b.cy <= y_max + 5)
        and not box_is_faint_watermark(bgr, b)
    ]
    if not items:
        return [], [], None, ["no_ocr_text"]

    med_h = float(np.median([max(8.0, b.y1 - b.y0) for b in items]))
    items_sorted = sorted(items, key=lambda b: b.cy)
    rows_raw: list[list[OcrBox]] = []
    for b in items_sorted:
        if rows_raw:
            last_cy = float(np.mean([x.cy for x in rows_raw[-1]]))
            if abs(b.cy - last_cy) <= max(12.0, med_h * 0.65):
                rows_raw[-1].append(b)
                continue
        rows_raw.append([b])

    if crop_bbox is None:
        multi_idx = [i for i, r in enumerate(rows_raw) if len(r) >= 2]
        if multi_idx:
            rows_raw = rows_raw[multi_idx[0] : multi_idx[-1] + 1]

    intervals = [[b.x0, b.x1] for row in rows_raw if len(row) >= 2 for b in row]
    if not intervals:
        intervals = [[b.x0, b.x1] for row in rows_raw for b in row]
    intervals.sort(key=lambda iv: iv[0])

    lanes: list[list[float]] = []
    for iv in intervals:
        if not lanes or iv[0] > lanes[-1][1] + 6.0:
            lanes.append([iv[0], iv[1]])
        else:
            lanes[-1][1] = max(lanes[-1][1], iv[1])

    cols_n, rows_n = len(lanes), len(rows_raw)
    grid = [["" for _ in range(cols_n)] for _ in range(rows_n)]
    out_cells: list[TableCell] = []

    for r_idx, row in enumerate(rows_raw):
        row.sort(key=lambda b: b.cx)
        col_buckets: dict[int, list[OcrBox]] = {c: [] for c in range(cols_n)}
        for b in row:
            best_c = min(range(cols_n), key=lambda c: abs(b.cx - 0.5 * (lanes[c][0] + lanes[c][1])))
            col_buckets[best_c].append(b)
        for c_idx in range(cols_n):
            bs = col_buckets[c_idx]
            if bs:
                txt = clean_cell_text("".join(x.text for x in bs))
                raw = " ".join(x.raw_text for x in bs)
                conf = float(min(x.confidence for x in bs))
                bbox = [
                    int(min(x.x0 for x in bs)),
                    int(min(x.y0 for x in bs)),
                    int(max(x.x1 for x in bs)),
                    int(max(x.y1 for x in bs)),
                ]
                uncertain = conf < conf_thresh
                reasons = [f"low_confidence({conf:.3f})"] if uncertain else []
                src = "ocr"
            else:
                txt, raw, conf, bbox, uncertain, reasons, src = "", "", None, None, False, [], "empty"
            grid[r_idx][c_idx] = txt
            out_cells.append(
                TableCell(
                    r0=r_idx,
                    c0=c_idx,
                    text=txt,
                    raw_text=raw,
                    confidence=conf,
                    bbox=bbox,
                    uncertain=uncertain,
                    reasons=reasons,
                    source=src,
                )
            )

    all_boxes = [b for r in rows_raw for b in r]
    tb = [
        int(min(b.x0 for b in all_boxes)),
        int(min(b.y0 for b in all_boxes)),
        int(max(b.x1 for b in all_boxes)),
        int(max(b.y1 for b in all_boxes)),
    ]
    return grid, out_cells, tb, warnings


def run_slanet_with_conf(
    crop_bgr: np.ndarray,
    crop_items: list[OcrBox],
    ocr_tuple: tuple[np.ndarray, tuple[str, ...], tuple[float, ...]],
    rapid_table,
    *,
    bbox_offset: tuple[int, int] = (0, 0),
    conf_thresh: float = 0.88,
) -> tuple[list[list[str]], list[tuple[int, int, int, int]], list[TableCell]]:
    """调用 RapidTable SLANet-plus 还原结构，并将真实 OCR 置信度与原图坐标回填到每个单元格。"""
    imgs = rapid_table._load_imgs(crop_bgr)
    pred_structures, cell_bboxes_batch = rapid_table.table_structure(imgs)
    logic_points_batch = rapid_table.table_matcher.decode_logic_points(pred_structures)
    dt_boxes, rec_res = format_ocr_results(ocr_tuple, crop_bgr.shape[0], crop_bgr.shape[1])
    pred_htmls = rapid_table.table_matcher(pred_structures, cell_bboxes_batch, [dt_boxes], [rec_res])
    html = (pred_htmls[0] if pred_htmls else "") or ""
    grid, merges, cells = parse_html_table_to_grid(html)

    ox, oy = bbox_offset
    cell_bboxes = cell_bboxes_batch[0] if cell_bboxes_batch else []
    logic_points = logic_points_batch[0] if logic_points_batch else []
    rc_to_cell = {(c.r0, c.c0): c for c in cells}

    if len(cell_bboxes) == len(logic_points):
        for cb, lp in zip(cell_bboxes, logic_points):
            r0, c0 = int(lp[0]), int(lp[2])
            target = rc_to_cell.get((r0, c0))
            if target is None:
                continue
            xs_c = [float(cb[i]) for i in range(0, len(cb), 2)]
            ys_c = [float(cb[i]) for i in range(1, len(cb), 2)]
            bx0, by0, bx1, by1 = min(xs_c), min(ys_c), max(xs_c), max(ys_c)
            target.bbox = [int(bx0 + ox), int(by0 + oy), int(bx1 + ox), int(by1 + oy)]

            matched = [it for it in crop_items if bx0 - 6 <= it.cx <= bx1 + 6 and by0 - 6 <= it.cy <= by1 + 6]
            if matched:
                min_sc = float(min(it.confidence for it in matched))
                target.confidence = min_sc
                target.uncertain = min_sc < conf_thresh
                target.reasons = [f"low_confidence({min_sc:.3f})"] if target.uncertain else []
                target.source = "ocr"
                # 用匹配的紧凑中文文本拼接修正 HTML 拼接引入的多余空格（仅限中文连续折行）
                if len(matched) >= 2 and all(any("\u4e00" <= ch <= "\u9fff" for ch in it.text) for it in matched):
                    matched_sorted = sorted(matched, key=lambda b: (round(b.cy / 14.0), b.cx))
                    joined_zh = clean_cell_text("".join(it.text for it in matched_sorted))
                    if _compact(joined_zh) == _compact(target.text):
                        target.text = joined_zh
                        grid[r0][c0] = joined_zh
            elif not target.text:
                target.confidence = None
                target.uncertain = False
                target.reasons = []
                target.source = "empty"
            else:
                norm_t = _compact(target.text)
                sub_scores = [it.confidence for it in crop_items if it.text and _compact(it.text) in norm_t]
                if sub_scores:
                    min_sc = float(min(sub_scores))
                    target.confidence = min_sc
                    target.uncertain = min_sc < conf_thresh
                    target.reasons = [f"low_confidence({min_sc:.3f})"] if target.uncertain else []
                else:
                    target.confidence = None
                    target.uncertain = True
                    target.reasons = ["confidence_unknown"]

    return grid, merges, cells


def _check_explainable_multiline_merge(
    sla_grid: list[list[str]],
    coord_grid: list[list[str]],
) -> bool:
    """严格判断 sr < cr 且同列时，是否属于合理的单列/局部折行合并（绝不允许合并两条独立记录或打乱顺序）。"""
    sr, sc = len(sla_grid), len(sla_grid[0])
    cr = len(coord_grid)
    if sr <= 0 or sc <= 0 or cr <= sr:
        return False

    # 为 coord_grid 每一行找到其在 sla_grid 中唯一/最佳匹配目标行（要求严格单调不减！）
    mapped_targets: list[int] = []
    cur_s = 0
    for r_c in range(cr):
        c_row = [_compact(v) for v in coord_grid[r_c]]
        nonempty_cols = [c for c, v in enumerate(c_row) if v]
        if not nonempty_cols:
            mapped_targets.append(cur_s)
            continue

        best_s = -1
        # 只允许停留在当前 sla 行（作为折行续行）或前进到下一 sla 行
        for cand_s in range(cur_s, min(sr, cur_s + 2)):
            s_row = [_compact(v) for v in sla_grid[cand_s]]
            if all(c_row[c] in s_row[c] for c in nonempty_cols):
                best_s = cand_s
                break
        if best_s < 0:
            return False
        mapped_targets.append(best_s)
        cur_s = best_s

    # 按映射分组检查每个被合并的 sla 行
    groups: dict[int, list[int]] = {}
    for r_c, r_s in enumerate(mapped_targets):
        groups.setdefault(r_s, []).append(r_c)

    if len(groups) != sr:
        return False

    for r_s, c_rows in groups.items():
        if len(c_rows) == 1:
            continue
        # 规则 1：多条子行合并入同一行时，检查每列文本是否严格保持原有上下顺序（禁止打乱！）
        for col in range(sc):
            s_val = _compact(sla_grid[r_s][col])
            pos = 0
            for r_c in c_rows:
                tok = _compact(coord_grid[r_c][col])
                if not tok:
                    continue
                found = s_val.find(tok, pos)
                if found < 0:
                    return False  # 顺序被打乱或内容缺失！
                pos = found + len(tok)

        # 规则 2：真正的单列/局部折行，续行只在少数列非空；若两条子行在多数列同时非空，说明合并了两条独立记录！
        for idx in range(len(c_rows) - 1):
            r1, r2 = c_rows[idx], c_rows[idx + 1]
            both_nonempty = sum(
                1 for col in range(sc) if _compact(coord_grid[r1][col]) and _compact(coord_grid[r2][col])
            )
            either_nonempty = sum(
                1 for col in range(sc) if _compact(coord_grid[r1][col]) or _compact(coord_grid[r2][col])
            )
            if either_nonempty > 0 and both_nonempty > max(1, sc // 2):
                return False  # 绝大多数列同时非空 -> 两条独立记录被错误合并！

    return True


def cross_validate_borderless(
    sla_grid: list[list[str]],
    sla_merges: list[tuple[int, int, int, int]],
    coord_grid: list[list[str]],
    ocr_items: list[OcrBox],
) -> tuple[str, list[str], Optional[str], list[tuple[int, int]]]:
    """无框线双路径严格交叉验证。

    返回 (chosen: 'slanet'|'coord', warnings, structural_error, conflict_coords)。
    处理三类结构冲突：
    1. 任何位置交换/冲突均不再判为一致，局部冲突标黄对应单元格，交换或大面积错位报结构异常；
    2. 非空单元格移动到相邻空白格直接检出空位冲突，不因整体一致率高而静默放行；
    3. 折行合并判定检查严格单调行序、列内先后顺序与单列局部折行特征，拒绝独立记录错合并。
    """
    warnings: list[str] = []
    conflict_coords: list[tuple[int, int]] = []

    ocr_chars = sum(len(_compact(b.text)) for b in ocr_items)
    sla_chars = sum(len(_compact(v)) for row in sla_grid for v in row)
    coord_chars = sum(len(_compact(v)) for row in coord_grid for v in row)
    sla_ret = sla_chars / max(ocr_chars, 1)
    coord_ret = coord_chars / max(ocr_chars, 1)

    sr, sc = len(sla_grid), (len(sla_grid[0]) if sla_grid else 0)
    cr, cc = len(coord_grid), (len(coord_grid[0]) if coord_grid else 0)

    if not sla_grid and not coord_grid:
        return "coord", warnings, "borderless_no_valid_table", conflict_coords

    if sla_ret < 0.90:
        err = f"slanet_text_loss(retention={sla_ret:.2%},slanet={sr}x{sc},coord={cr}x{cc})"
        return ("coord" if coord_ret > sla_ret else "slanet"), warnings, err, conflict_coords

    # 1. 同尺寸逐格位置严格核验
    if sr == cr and sc == cc and sr > 0 and sc > 0:
        empty_mismatches: list[tuple[int, int]] = []
        nonempty_total = 0
        for r in range(sr):
            for c in range(sc):
                sv, cv = _compact(sla_grid[r][c]), _compact(coord_grid[r][c])
                if sv or cv:
                    nonempty_total += 1
                if sv != cv:
                    conflict_coords.append((r, c))
                    if bool(sv) != bool(cv):
                        empty_mismatches.append((r, c))

        if not conflict_coords:
            return "slanet", warnings, None, []

        # 检测是否存在跨行/跨列互换（例如相邻两行某列内容交换）
        swap_detected = False
        if len(conflict_coords) >= 2:
            sla_vals = sorted(_compact(sla_grid[r][c]) for r, c in conflict_coords)
            coord_vals = sorted(_compact(coord_grid[r][c]) for r, c in conflict_coords)
            if sla_vals == coord_vals:
                swap_detected = True

        conflict_ratio = len(conflict_coords) / max(nonempty_total, 1)
        # 明显错位：非空移到空格（empty_mismatches>=2）、内容互换、或冲突格数 >2 / >=10%
        if swap_detected or len(empty_mismatches) >= 2 or len(conflict_coords) > 2 or conflict_ratio >= 0.10:
            err = (
                f"borderless_cell_alignment_disagreement("
                f"conflicts={len(conflict_coords)},empty_shifts={len(empty_mismatches)},swap={swap_detected})"
            )
            return "slanet", warnings, err, conflict_coords

        # 极少数局部字符归属轻微分歧：不阻断整表，标黄对应单元格并给局部提示
        warnings.append(f"borderless_local_cell_conflicts(count={len(conflict_coords)})")
        return "slanet", warnings, None, conflict_coords

    # 2. 行数不同但列数相同：严格检验是否属于单列/局部折行合并
    if sc == cc and sc > 0 and sr < cr and sla_ret >= 0.97:
        if _check_explainable_multiline_merge(sla_grid, coord_grid):
            warnings.append(f"borderless_explainable_multiline_merge(slanet={sr}x{sc},coord={cr}x{cc})")
            return "slanet", warnings, None, []

    # 3. 同行数且存在跨列表头合并（如三线表二级表头）
    if sr == cr and sr > 0 and bool(sla_merges) and sla_ret >= 0.98 and sc >= cc:
        warnings.append(f"borderless_explainable_spanning_header(slanet={sr}x{sc},coord={cr}x{cc},merges={len(sla_merges)})")
        return "slanet", warnings, None, []

    # 4. 其余一切行列分歧一律视为结构异常（明确警告，不静默放行！）
    return (
        "slanet" if sla_ret >= coord_ret else "coord",
        warnings,
        f"borderless_structure_disagreement(slanet={sr}x{sc},coord={cr}x{cc},sla_ret={sla_ret:.2%})",
        conflict_coords,
    )
