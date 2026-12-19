# SPDX-License-Identifier: GPL-3.0-only
"""精简后的离线 CPU OCR 引擎封装（RapidOCR + ONNX Runtime + PP-OCRv6 Small）。"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    import resource
except ImportError:  # Windows 无 Unix resource 模块
    resource = None  # type: ignore[assignment]

import cv2
import numpy as np
import psutil
import rapidocr
from rapidocr import EngineType, LangDet, LangRec, ModelType, OCRVersion, RapidOCR

DEFAULT_DET_MAX_SIDE_LEN = 2000
_CTRL_RE = re.compile(r"[\r\n\t\u200b\u200c\u200d\ufeff]+")


class OfflineModelMissingError(FileNotFoundError):
    """严格离线模式下缺少本地模型文件时抛出。"""


def get_peak_rss_mb() -> float:
    """返回进程真实峰值内存（MiB）：Linux 读 VmHWM，Windows 读 peak_wset。"""
    status_path = Path("/proc/self/status")
    if status_path.exists():
        try:
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmHWM:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(int(parts[1]) / 1024.0, 2)
        except OSError:
            pass
    if resource is not None:
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(ru / (1024.0 * 1024.0), 2)
        return round(ru / 1024.0, 2)
    mem = psutil.Process().memory_info()
    peak = getattr(mem, "peak_wset", None) or mem.rss
    return round(peak / (1024.0 * 1024.0), 2)


def get_current_rss_mb() -> float:
    return round(psutil.Process().memory_info().rss / (1024.0 * 1024.0), 2)


def clean_cell_text(raw_text: str) -> str:
    """保守清洗：仅去掉换行/制表符/零宽不可见字符及首尾空白，不改写内容。"""
    if not raw_text:
        return ""
    return _CTRL_RE.sub(" ", raw_text).strip()


def resolve_ocr_model_paths(model_dir: Optional[Path] = None) -> tuple[Path, Path]:
    """严格本地查找 PP-OCRv6 Small 检测与识别模型，禁止隐式联网下载。"""
    det_name = "PP-OCRv6_det_small.onnx"
    rec_name = "PP-OCRv6_rec_small.onnx"
    candidates: list[Path] = []
    if model_dir is not None:
        candidates.append(Path(model_dir))
    else:
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "rapidocr" / "models")
            candidates.append(Path(meipass) / "models")
        candidates.append(Path(__file__).resolve().parent.parent / "models")
        candidates.append(Path(rapidocr.__file__).resolve().parent / "models")

    chosen = candidates[0]
    for base in candidates:
        if (base / det_name).is_file() and (base / rec_name).is_file():
            chosen = base
            break

    det_path = chosen / det_name
    rec_path = chosen / rec_name
    missing = [str(p) for p in (det_path, rec_path) if not p.is_file() or p.stat().st_size == 0]
    if missing:
        raise OfflineModelMissingError("离线模式缺少 OCR 模型文件：" + "，".join(missing))
    return det_path, rec_path


def resolve_table_model_path(filename: str, model_dir: Optional[Path] = None) -> Path:
    """严格本地查找离线表格结构/版面 ONNX 模型，禁止隐式联网下载。"""
    candidates: list[Path] = []
    if model_dir is not None:
        candidates.append(Path(model_dir))
    else:
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "models")
        candidates.append(Path(__file__).resolve().parent.parent / "models")

    for base in candidates:
        p = base / filename
        if p.is_file() and p.stat().st_size > 0:
            return p
    searched = "，".join(str(c / filename) for c in candidates)
    raise OfflineModelMissingError(f"离线模式缺少表格模型文件 {filename}（已查找：{searched}）")


@dataclass
class OcrBox:
    raw_text: str
    text: str
    confidence: float
    pts: np.ndarray  # shape (4, 2) float32
    x0: float
    y0: float
    x1: float
    y1: float
    cx: float
    cy: float


@dataclass
class EngineMetrics:
    init_sec: float
    first_load_sec: float
    rss_before_mb: float
    rss_after_load_mb: float
    peak_rss_after_load_mb: float
    num_threads: int


class OfflineOcrEngine:
    """共享单实例离线 CPU OCR 引擎（仅加载 PP-OCRv6 Small）。"""

    def __init__(
        self,
        *,
        model_dir: Optional[Path] = None,
        num_threads: int = 2,
        max_side_len: int = DEFAULT_DET_MAX_SIDE_LEN,
    ) -> None:
        self.num_threads = max(1, int(num_threads))
        self.max_side_len = max(640, int(max_side_len))
        det_path, rec_path = resolve_ocr_model_paths(model_dir=model_dir)

        cv2.setNumThreads(self.num_threads)
        params = {
            "Global.use_cls": False,
            "Global.max_side_len": self.max_side_len,
            "Det.engine_type": EngineType.ONNXRUNTIME,
            "Det.lang_type": LangDet.CH,
            "Det.model_type": ModelType.SMALL,
            "Det.ocr_version": OCRVersion.PPOCRV6,
            "Det.model_path": str(det_path),
            "Rec.engine_type": EngineType.ONNXRUNTIME,
            "Rec.lang_type": LangRec.CH,
            "Rec.model_type": ModelType.SMALL,
            "Rec.ocr_version": OCRVersion.PPOCRV6,
            "Rec.model_path": str(rec_path),
            "EngineConfig.onnxruntime.intra_op_num_threads": self.num_threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        }

        rss_before = get_current_rss_mb()
        t0 = time.perf_counter()
        self.engine = RapidOCR(params=params)
        t1 = time.perf_counter()

        # 预热 det 与 rec，确保首次加载耗时可准确观测
        dummy = np.full((64, 160, 3), 255, dtype=np.uint8)
        t_load0 = time.perf_counter()
        _ = self.engine(dummy, use_det=True, use_cls=False, use_rec=False)
        _ = self.engine(dummy, use_det=False, use_cls=False, use_rec=True)
        t_load1 = time.perf_counter()

        self.metrics = EngineMetrics(
            init_sec=round(t1 - t0, 4),
            first_load_sec=round(t_load1 - t_load0, 4),
            rss_before_mb=rss_before,
            rss_after_load_mb=get_current_rss_mb(),
            peak_rss_after_load_mb=get_peak_rss_mb(),
            num_threads=self.num_threads,
        )

    def detect_and_recognize(
        self, image_bgr: np.ndarray
    ) -> tuple[list[OcrBox], Optional[tuple[np.ndarray, tuple[str, ...], tuple[float, ...]]], float]:
        """全图检测+识别，同时返回结构化 OcrBox 列表与 RapidTable 兼容三元组。"""
        t0 = time.perf_counter()
        res = self.engine(image_bgr, use_det=True, use_cls=False, use_rec=True)
        elapsed = time.perf_counter() - t0
        if res is None or not getattr(res, "txts", None):
            return [], None, elapsed

        boxes_np = np.array(res.boxes, dtype=np.float32)
        txts_t = tuple(str(t) for t in res.txts)
        scores_t = tuple(float(s) for s in res.scores)
        items: list[OcrBox] = []
        for pts, raw, sc in zip(boxes_np, txts_t, scores_t):
            xs = pts[:, 0]
            ys = pts[:, 1]
            x0, x1 = float(xs.min()), float(xs.max())
            y0, y1 = float(ys.min()), float(ys.max())
            items.append(
                OcrBox(
                    raw_text=raw,
                    text=clean_cell_text(raw),
                    confidence=sc,
                    pts=pts,
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    cx=0.5 * (x0 + x1),
                    cy=0.5 * (y0 + y1),
                )
            )
        return items, (boxes_np, txts_t, scores_t), elapsed

    def recognize_single_cell(self, cell_bgr: np.ndarray) -> tuple[str, Optional[float]]:
        """对单个单元格裁剪图直接执行轻量识别（跳过检测）。"""
        res = self.engine(cell_bgr, use_det=False, use_cls=False, use_rec=True)
        if res is None or not getattr(res, "txts", None):
            return "", None
        raw = "".join(str(t) for t in res.txts)
        conf = float(np.mean(res.scores)) if getattr(res, "scores", None) else None
        return clean_cell_text(raw), conf
