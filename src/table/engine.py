# SPDX-License-Identifier: MIT
"""列摘 v0.2 统一离线整表识别引擎（Arch B：原生 PDF + 有线网格 + 懒加载无框线 DL + 交叉校验）。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np
from rapid_layout import ModelType as LayoutModelType, RapidLayout, RapidLayoutInput
from rapid_table import ModelType as TableModelType, RapidTable, RapidTableInput

from ..ocr_engine import (
    DEFAULT_DET_MAX_SIDE_LEN,
    OcrBox,
    OfflineOcrEngine,
    resolve_table_model_path,
)
from ..pdf_extract import load_source_image
from ..preprocess import deskew_if_needed
from ..text_extract import TextDocument, assemble_plain_text
from .borderless import (
    cluster_borderless_table,
    cross_validate_borderless,
    run_slanet_with_conf,
)
from .native_pdf import try_extract_native_pdf_table
from .types import TableDocument
from .wired_grid import (
    box_is_faint_watermark,
    cluster_1d_peaks,
    detect_all_wired_grids,
    extract_line_masks,
    populate_wired_table,
    verify_full_page_integrity,
)


class TaskCancelledError(RuntimeError):
    """后台识别任务在安全检查点响应用户取消时抛出。"""


CancelCheck = Optional[Callable[[], bool]]
ProgressCallback = Optional[Callable[[str], None]]


class TableRecognitionEngine:
    """共享单实例离线整表引擎：有线表零额外 DL 加载，非有线表按需懒加载 RapidLayout + SLANet-plus。"""

    def __init__(
        self,
        *,
        ocr_engine: Optional[OfflineOcrEngine] = None,
        table_model_dir: Optional[Path] = None,
        num_threads: int = 2,
        max_side_len: int = DEFAULT_DET_MAX_SIDE_LEN,
    ) -> None:
        self.num_threads = max(1, int(num_threads))
        self.max_side_len = max(640, int(max_side_len))
        self.table_model_dir = table_model_dir
        self._ocr_engine = ocr_engine
        self._rapid_layout: Optional[RapidLayout] = None
        self._rapid_table: Optional[RapidTable] = None

    @property
    def ocr_engine(self) -> OfflineOcrEngine:
        if self._ocr_engine is None:
            self._ocr_engine = OfflineOcrEngine(
                num_threads=self.num_threads,
                max_side_len=self.max_side_len,
            )
        return self._ocr_engine

    @property
    def dl_table_models_loaded(self) -> bool:
        return self._rapid_table is not None or self._rapid_layout is not None

    def _get_rapid_layout(self) -> RapidLayout:
        if self._rapid_layout is None:
            model_path = resolve_table_model_path("layout_table.onnx", self.table_model_dir)
            self._rapid_layout = RapidLayout(
                RapidLayoutInput(
                    model_type=LayoutModelType.PP_LAYOUT_TABLE,
                    model_dir_or_path=str(model_path),
                    conf_thresh=0.45,
                    engine_cfg={"intra_op_num_threads": self.num_threads, "inter_op_num_threads": 1},
                )
            )
        return self._rapid_layout

    def _get_rapid_table(self) -> RapidTable:
        if self._rapid_table is None:
            model_path = resolve_table_model_path("slanet-plus.onnx", self.table_model_dir)
            self._rapid_table = RapidTable(
                RapidTableInput(
                    model_type=TableModelType.SLANETPLUS,
                    model_dir_or_path=str(model_path),
                    use_ocr=False,
                    engine_cfg={"intra_op_num_threads": self.num_threads, "inter_op_num_threads": 1},
                )
            )
        return self._rapid_table

    @staticmethod
    def _check_cancel(cancel_check: CancelCheck) -> None:
        if cancel_check is not None and cancel_check():
            raise TaskCancelledError("识别已取消")

    def recognize_pdf_page(
        self,
        pdf_path: Path,
        page_index: int = 0,
        *,
        preloaded_bgr: Optional[np.ndarray] = None,
        manual_roi: Optional[list[int]] = None,
        cancel_check: CancelCheck = None,
        on_progress: ProgressCallback = None,
    ) -> TableDocument:
        """识别 PDF 单页：优先尝试原生电子 PDF，遇扫描件/不可靠文字层自动走视觉识别。"""
        self._check_cancel(cancel_check)
        norm_roi: Optional[tuple[float, float, float, float]] = None
        if manual_roi is not None and preloaded_bgr is not None:
            ih, iw = preloaded_bgr.shape[:2]
            if iw > 0 and ih > 0:
                norm_roi = (
                    manual_roi[0] / iw,
                    manual_roi[1] / ih,
                    manual_roi[2] / iw,
                    manual_roi[3] / ih,
                )

        if on_progress:
            on_progress("正在分析 PDF 页面结构...")
        native_doc = try_extract_native_pdf_table(pdf_path, page_index=page_index, norm_roi=norm_roi)
        self._check_cancel(cancel_check)
        if native_doc is not None:
            # 将归一化坐标映射回预览图像素坐标，方便右侧点击单元格时左侧同步高亮
            if preloaded_bgr is not None and "norm_table_bbox" in native_doc.meta:
                ih, iw = preloaded_bgr.shape[:2]
                nx0, ny0, nx1, ny1 = native_doc.meta["norm_table_bbox"]
                native_doc.table_bbox = [int(nx0 * iw), int(ny0 * ih), int(nx1 * iw), int(ny1 * ih)]
                pw, ph = native_doc.meta.get("page_size_pt", [1.0, 1.0])
                sx, sy = iw / max(pw, 1.0), ih / max(ph, 1.0)
                for cell in native_doc.cells:
                    if cell.bbox:
                        cell.bbox = [
                            int(cell.bbox[0] * sx),
                            int(cell.bbox[1] * sy),
                            int(cell.bbox[2] * sx),
                            int(cell.bbox[3] * sy),
                        ]
            return native_doc

        if preloaded_bgr is None:
            if on_progress:
                on_progress("正在渲染扫描页图像...")
            loaded = load_source_image(pdf_path, page_index=page_index)
            preloaded_bgr = loaded.image_bgr
        self._check_cancel(cancel_check)
        return self.recognize_image(
            preloaded_bgr,
            manual_roi=manual_roi,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )

    def recognize_text_image(
        self,
        image_bgr: np.ndarray,
        *,
        manual_roi: Optional[list[int]] = None,
        cancel_check: CancelCheck = None,
        on_progress: ProgressCallback = None,
    ) -> TextDocument:
        """纯文字提取：直接调用离线 OCR，跳过全部表格结构识别与表格模型加载。"""
        t0 = time.perf_counter()
        self._check_cancel(cancel_check)

        h_orig, w_orig = image_bgr.shape[:2]
        roi_offset = (0, 0)
        work_bgr = image_bgr
        if manual_roi is not None and len(manual_roi) == 4:
            x0 = max(0, min(w_orig - 1, int(manual_roi[0])))
            y0 = max(0, min(h_orig - 1, int(manual_roi[1])))
            x1 = max(x0 + 1, min(w_orig, int(manual_roi[2])))
            y1 = max(y0 + 1, min(h_orig, int(manual_roi[3])))
            work_bgr = image_bgr[y0:y1, x0:x1]
            roi_offset = (x0, y0)

        if on_progress:
            on_progress("正在识别画面文字...")
        deskewed, angle, _ = deskew_if_needed(work_bgr)
        self._check_cancel(cancel_check)

        ocr_items, _ocr_tuple, _ = self.ocr_engine.detect_and_recognize(deskewed)
        self._check_cancel(cancel_check)

        text, lines = assemble_plain_text(ocr_items, bbox_offset=roi_offset)
        return TextDocument(
            text=text,
            lines=lines,
            elapsed_sec=time.perf_counter() - t0,
            route_used="ocr_text",
            meta={
                "deskew_angle": angle,
                "manual_roi_used": manual_roi is not None,
                "box_count": len(ocr_items),
            },
        )

    def recognize_image(
        self,
        image_bgr: np.ndarray,
        *,
        manual_roi: Optional[list[int]] = None,
        cancel_check: CancelCheck = None,
        on_progress: ProgressCallback = None,
    ) -> TableDocument:
        """自动整表识别（或按备用手动框选 ROI 识别区域内表格）。"""
        t0 = time.perf_counter()
        self._check_cancel(cancel_check)

        h_orig, w_orig = image_bgr.shape[:2]
        roi_offset = (0, 0)
        work_bgr = image_bgr
        if manual_roi is not None and len(manual_roi) == 4:
            x0 = max(0, min(w_orig - 1, int(manual_roi[0])))
            y0 = max(0, min(h_orig - 1, int(manual_roi[1])))
            x1 = max(x0 + 1, min(w_orig, int(manual_roi[2])))
            y1 = max(y0 + 1, min(h_orig, int(manual_roi[3])))
            work_bgr = image_bgr[y0:y1, x0:x1]
            roi_offset = (x0, y0)

        if on_progress:
            on_progress("正在检查倾斜并识别画面文字...")
        deskewed, angle, _ = deskew_if_needed(work_bgr)
        self._check_cancel(cancel_check)

        ocr_items, _ocr_tuple, _ = self.ocr_engine.detect_and_recognize(deskewed)
        self._check_cancel(cancel_check)

        if on_progress:
            on_progress("正在分析表格行列结构...")
        topos = detect_all_wired_grids(deskewed, ocr_items)
        self._check_cancel(cancel_check)

        # ---- 分支 1：检测到清晰有线网格（不加载额外 DL 表格模型！）----
        if topos:
            primary = topos[0]
            other_bboxes = [t.table_bbox for t in topos[1:]]
            grid, cells, pop_warn = populate_wired_table(deskewed, primary, ocr_items, self.ocr_engine)
            self._check_cancel(cancel_check)
            ver_warn, struct_err = verify_full_page_integrity(deskewed, primary, grid, ocr_items, other_bboxes)
            all_warn = sorted(set(pop_warn + ver_warn))
            if len(topos) > 1:
                all_warn.append(f"multiple_tables_on_page(count={len(topos)},showing=1)")

            # 坐标还原到原图坐标系（用于 GUI 左侧定位高亮）
            ox, oy = roi_offset
            table_bbox = [
                primary.table_bbox[0] + ox,
                primary.table_bbox[1] + oy,
                primary.table_bbox[2] + ox,
                primary.table_bbox[3] + oy,
            ]
            for c in cells:
                if c.bbox:
                    c.bbox = [c.bbox[0] + ox, c.bbox[1] + oy, c.bbox[2] + ox, c.bbox[3] + oy]

            return TableDocument(
                rows_n=len(grid),
                cols_n=len(grid[0]) if grid else 0,
                grid=grid,
                merges=primary.merges,
                cells=cells,
                table_bbox=table_bbox,
                structural_warnings=all_warn,
                structural_error=struct_err,
                elapsed_sec=time.perf_counter() - t0,
                route_used="wired_grid",
                detected_table_count=len(topos),
                meta={"deskew_angle": angle, "manual_roi_used": manual_roi is not None},
            )

        # ---- 分支 2：无框线 / 三线表 / 弱框线 -> 懒加载 RapidLayout + SLANet-plus + 严格交叉校验 ----
        if on_progress:
            on_progress("正在还原无框线表格结构...")
        dh, dw = deskewed.shape[:2]
        tbs = self._detect_table_bboxes_dl(deskewed) if manual_roi is None else []
        self._check_cancel(cancel_check)

        warnings: list[str] = []
        if tbs:
            tb = tbs[0]
            crop = deskewed[tb[1] : tb[3], tb[0] : tb[2]]
            if len(tbs) > 1:
                warnings.append(f"multiple_tables_on_page(count={len(tbs)},showing=1)")
        else:
            _, h_mask, _ = extract_line_masks(deskewed)
            h_lines = cluster_1d_peaks(np.where(np.count_nonzero(h_mask, axis=1) >= int(dw * 0.42))[0], min_gap=16)
            if len(h_lines) >= 2:
                tb = [0, max(0, h_lines[0] - 8), dw, min(dh, h_lines[-1] + 8)]
                crop = deskewed[tb[1] : tb[3], tb[0] : tb[2]]
            else:
                tb = [0, 0, dw, dh]
                crop = deskewed

        # 复用全图 OCR 框并平移至 crop 坐标，避免重复 OCR
        crop_items: list[OcrBox] = []
        boxes_list: list[np.ndarray] = []
        txts_list: list[str] = []
        scores_list: list[float] = []
        cx0, cy0 = float(tb[0]), float(tb[1])
        for item in ocr_items:
            if tb[0] - 4 <= item.cx <= tb[2] + 4 and tb[1] - 4 <= item.cy <= tb[3] + 4:
                if box_is_faint_watermark(deskewed, item):
                    continue
                spts = item.pts.copy()
                spts[:, 0] -= cx0
                spts[:, 1] -= cy0
                crop_items.append(
                    OcrBox(
                        raw_text=item.raw_text,
                        text=item.text,
                        confidence=item.confidence,
                        pts=spts,
                        x0=item.x0 - cx0,
                        y0=item.y0 - cy0,
                        x1=item.x1 - cx0,
                        y1=item.y1 - cy0,
                        cx=item.cx - cx0,
                        cy=item.cy - cy0,
                    )
                )
                boxes_list.append(spts)
                txts_list.append(item.raw_text)
                scores_list.append(item.confidence)

        if not crop_items:
            return TableDocument(
                rows_n=0,
                cols_n=0,
                grid=[],
                table_bbox=[tb[0] + roi_offset[0], tb[1] + roi_offset[1], tb[2] + roi_offset[0], tb[3] + roi_offset[1]],
                structural_error="no_ocr_text",
                elapsed_sec=time.perf_counter() - t0,
                route_used="borderless_empty",
                detected_table_count=len(tbs),
            )

        crop_ocr_tuple = (np.array(boxes_list, dtype=np.float32), tuple(txts_list), tuple(scores_list))
        abs_offset = (tb[0] + roi_offset[0], tb[1] + roi_offset[1])

        sla_grid, sla_merges, sla_cells = run_slanet_with_conf(
            crop, crop_items, crop_ocr_tuple, self._get_rapid_table(), bbox_offset=abs_offset
        )
        self._check_cancel(cancel_check)

        coord_grid, coord_cells, _, _ = cluster_borderless_table(
            crop, crop_items, crop_bbox=[0, 0, crop.shape[1], crop.shape[0]]
        )
        for c in coord_cells:
            if c.bbox:
                c.bbox = [c.bbox[0] + abs_offset[0], c.bbox[1] + abs_offset[1], c.bbox[2] + abs_offset[0], c.bbox[3] + abs_offset[1]]

        chosen, cv_warn, struct_err, conflict_coords = cross_validate_borderless(
            sla_grid, sla_merges, coord_grid, crop_items
        )
        warnings.extend(cv_warn)

        final_grid = sla_grid if chosen == "slanet" else coord_grid
        final_merges = sla_merges if chosen == "slanet" else []
        final_cells = sla_cells if chosen == "slanet" else coord_cells

        # 将局部冲突单元格标记为浅黄待核对（提示对应区域）
        if conflict_coords:
            cset = set(conflict_coords)
            for cell in final_cells:
                if (cell.r0, cell.c0) in cset:
                    cell.uncertain = True
                    if "borderless_position_conflict" not in cell.reasons:
                        cell.reasons.append("borderless_position_conflict")

        return TableDocument(
            rows_n=len(final_grid),
            cols_n=len(final_grid[0]) if final_grid else 0,
            grid=final_grid,
            merges=final_merges,
            cells=final_cells,
            table_bbox=[tb[0] + roi_offset[0], tb[1] + roi_offset[1], tb[2] + roi_offset[0], tb[3] + roi_offset[1]],
            structural_warnings=sorted(set(warnings)),
            structural_error=struct_err,
            elapsed_sec=time.perf_counter() - t0,
            route_used="borderless_slanet" if chosen == "slanet" else "borderless_coord",
            detected_table_count=max(1, len(tbs)),
            meta={
                "deskew_angle": angle,
                "manual_roi_used": manual_roi is not None,
                "shared_ocr_input_caveat": True,
                "conflict_coords": conflict_coords,
            },
        )

    def _detect_table_bboxes_dl(self, bgr: np.ndarray) -> list[list[int]]:
        res = self._get_rapid_layout()(bgr)
        if res is None or getattr(res, "boxes", None) is None or len(res.boxes) == 0:
            return []
        h, w = bgr.shape[:2]
        found: list[tuple[int, list[int]]] = []
        for box, cls_name in zip(res.boxes, res.class_names):
            if "table" not in str(cls_name).lower():
                continue
            x0, y0, x1, y1 = [int(round(float(v))) for v in box]
            x0, y0 = max(0, x0 - 6), max(0, y0 - 6)
            x1, y1 = min(w, x1 + 6), min(h, y1 + 6)
            found.append(((x1 - x0) * (y1 - y0), [x0, y0, x1, y1]))
        found.sort(key=lambda t: t[0], reverse=True)
        return [b for _, b in found]
