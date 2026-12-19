# SPDX-License-Identifier: GPL-3.0-only
"""原生电子 PDF 表格提取路径（pdfplumber + 扫描件/隐藏OCR拦截 + 合并单元格还原 + 多表提示）。"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

import pdfplumber
from pypdf import PdfReader

from ..ocr_engine import clean_cell_text
from .types import TableCell, TableDocument


def _pdf_has_hidden_ocr_stream(pdf_path: Path, page_index: int) -> bool:
    """检测是否包含不可见文字渲染模式（3 Tr，常见于带隐形 OCR 层的扫描 PDF）。"""
    try:
        reader = PdfReader(str(pdf_path))
        if page_index >= len(reader.pages):
            return False
        contents = reader.pages[page_index].get_contents()
        if contents is None:
            return False
        return bool(re.search(rb"\b3\s+Tr\b", contents.get_data()))
    except Exception:
        return False


def _extract_native_table_with_merges(
    table_obj,
) -> tuple[list[list[str]], list[tuple[int, int, int, int]], list[TableCell]]:
    """根据 pdfplumber 向量单元格矩形精确还原二维网格与合并跨度。"""
    raw_cells = list(table_obj.cells or [])
    if not raw_cells:
        return [], [], []

    def _cluster_floats(vals: list[float], tol: float = 2.8) -> list[float]:
        s = sorted(vals)
        groups: list[list[float]] = [[s[0]]]
        for v in s[1:]:
            if v - groups[-1][-1] <= tol:
                groups[-1].append(v)
            else:
                groups.append([v])
        return [sum(g) / len(g) for g in groups]

    xs = _cluster_floats([float(c[0]) for c in raw_cells] + [float(c[2]) for c in raw_cells])
    ys = _cluster_floats([float(c[1]) for c in raw_cells] + [float(c[3]) for c in raw_cells])
    if len(xs) < 2 or len(ys) < 2:
        return [], [], []

    rows_n, cols_n = len(ys) - 1, len(xs) - 1
    grid = [["" for _ in range(cols_n)] for _ in range(rows_n)]
    merges: list[tuple[int, int, int, int]] = []
    out_cells: list[TableCell] = []

    def _nearest(arr: list[float], val: float) -> int:
        return min(range(len(arr)), key=lambda i: abs(arr[i] - val))

    page = table_obj.page
    seen: set[tuple[int, int, int, int]] = set()
    for cx0, cy0, cx1, cy1 in raw_cells:
        c0, c1 = _nearest(xs, float(cx0)), _nearest(xs, float(cx1)) - 1
        r0, r1 = _nearest(ys, float(cy0)), _nearest(ys, float(cy1)) - 1
        if r0 < 0 or c0 < 0 or r1 < r0 or c1 < c0 or r1 >= rows_n or c1 >= cols_n:
            continue
        key = (r0, c0, r1, c1)
        if key in seen:
            continue
        seen.add(key)

        try:
            raw_txt = page.within_bbox((cx0, cy0, cx1, cy1), relative=False).extract_text() or ""
        except Exception:
            raw_txt = ""
        txt = clean_cell_text(raw_txt)
        grid[r0][c0] = txt
        if r1 > r0 or c1 > c0:
            merges.append((r0, c0, r1, c1))
        out_cells.append(
            TableCell(
                r0=r0,
                c0=c0,
                rowspan=r1 - r0 + 1,
                colspan=c1 - c0 + 1,
                text=txt,
                raw_text=raw_txt,
                confidence=None,
                bbox=[int(cx0), int(cy0), int(cx1), int(cy1)],
                uncertain=False,
                reasons=[],
                source="native_pdf" if txt else "empty",
            )
        )

    merges.sort()
    return grid, merges, out_cells


def try_extract_native_pdf_table(
    pdf_path: Path,
    page_index: int = 0,
    norm_roi: Optional[tuple[float, float, float, float]] = None,
) -> Optional[TableDocument]:
    """尝试以原生电子 PDF 路径提取表格；遇扫描件、多图拼接、隐藏 OCR 层或乱码时返回 None 安全回退视觉识别。"""
    t0 = time.perf_counter()
    with pdfplumber.open(str(pdf_path)) as pdf:
        if page_index < 0 or page_index >= len(pdf.pages):
            return None
        page = pdf.pages[page_index]
        raw_text = (page.extract_text() or "").strip()
        if len(raw_text) < 10:
            return None

        compact = "".join(raw_text.split())
        garbled = sum(1 for ch in compact if ch == "\ufffd" or (0xE000 <= ord(ch) <= 0xF8FF) or ord(ch) < 32)
        if garbled / max(len(compact), 1) > 0.03:
            return None

        page_area = float(page.width * page.height)
        imgs = list(page.images or [])
        if imgs and page_area > 0:
            total_area = sum(float(im.get("width", 0) * im.get("height", 0)) for im in imgs)
            max_single = max(float(im.get("width", 0) * im.get("height", 0)) for im in imgs)
            if max_single / page_area >= 0.45 or total_area / page_area >= 0.45:
                return None
            if _pdf_has_hidden_ocr_stream(pdf_path, page_index):
                return None
        elif _pdf_has_hidden_ocr_stream(pdf_path, page_index):
            return None

        target_page = page
        if norm_roi is not None:
            rx0, ry0, rx1, ry1 = norm_roi
            crop_box = (
                max(0.0, rx0 * page.width),
                max(0.0, ry0 * page.height),
                min(float(page.width), rx1 * page.width),
                min(float(page.height), ry1 * page.height),
            )
            if crop_box[2] - crop_box[0] < 10 or crop_box[3] - crop_box[1] < 10:
                return None
            target_page = page.crop(crop_box)

        found = target_page.find_tables()
        valid = [t for t in (found or []) if len(t.cells or []) >= 4]
        if not valid:
            return None

        valid.sort(key=lambda t: (t.bbox[2] - t.bbox[0]) * (t.bbox[3] - t.bbox[1]), reverse=True)
        primary = valid[0]
        grid, merges, cells = _extract_native_table_with_merges(primary)
        if not grid:
            return None

        # 将 PDF 点坐标归一化换算留存，方便 GUI 映射到预览图
        sx = 1.0 / max(float(page.width), 1.0)
        sy = 1.0 / max(float(page.height), 1.0)
        norm_bbox = [primary.bbox[0] * sx, primary.bbox[1] * sy, primary.bbox[2] * sx, primary.bbox[3] * sy]

        warnings: list[str] = []
        if len(valid) > 1:
            warnings.append(f"multiple_tables_on_page(count={len(valid)},showing=1)")

        return TableDocument(
            rows_n=len(grid),
            cols_n=len(grid[0]) if grid else 0,
            grid=grid,
            merges=merges,
            cells=cells,
            table_bbox=None,
            structural_warnings=warnings,
            elapsed_sec=time.perf_counter() - t0,
            route_used="native_pdf",
            detected_table_count=len(valid),
            meta={
                "text_source": "native_pdf_text_layer",
                "norm_table_bbox": norm_bbox,
                "page_size_pt": [float(page.width), float(page.height)],
            },
        )
