# SPDX-License-Identifier: MIT
"""后台整表识别线程管理：单引擎复用、任务令牌隔离与协作式取消。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtCore import QThread, Signal

from ..table.engine import TableRecognitionEngine, TaskCancelledError

MODE_TABLE = "table"
MODE_TEXT = "text"


@dataclass
class RecognitionRequest:
    task_id: int
    source_path: Optional[Path]
    page_index: int
    image_bgr: np.ndarray
    manual_roi: Optional[list[int]] = None
    mode: str = MODE_TABLE
    source_uid: int = 0


class RecognitionWorker(QThread):
    """在独立后台线程运行表格识别或纯文字提取，确保界面始终流畅响应。"""

    progress = Signal(int, str)
    succeeded = Signal(int, object)  # (task_id, TableDocument | TextDocument)
    failed = Signal(int, str)
    cancelled = Signal(int)

    def __init__(
        self,
        request: RecognitionRequest,
        engine: TableRecognitionEngine,
        engine_lock: threading.Lock,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.request = request
        self._engine = engine
        self._engine_lock = engine_lock
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        tid = self.request.task_id
        try:
            if self.is_cancelled():
                self.cancelled.emit(tid)
                return

            with self._engine_lock:
                if self.is_cancelled():
                    self.cancelled.emit(tid)
                    return

                def _on_prog(msg: str) -> None:
                    if not self.is_cancelled():
                        self.progress.emit(tid, msg)

                src = self.request.source_path
                if self.request.mode == MODE_TEXT:
                    doc = self._engine.recognize_text_image(
                        self.request.image_bgr,
                        manual_roi=self.request.manual_roi,
                        cancel_check=self.is_cancelled,
                        on_progress=_on_prog,
                    )
                elif src is not None and src.suffix.lower() == ".pdf":
                    doc = self._engine.recognize_pdf_page(
                        src,
                        page_index=self.request.page_index,
                        preloaded_bgr=self.request.image_bgr,
                        manual_roi=self.request.manual_roi,
                        cancel_check=self.is_cancelled,
                        on_progress=_on_prog,
                    )
                else:
                    doc = self._engine.recognize_image(
                        self.request.image_bgr,
                        manual_roi=self.request.manual_roi,
                        cancel_check=self.is_cancelled,
                        on_progress=_on_prog,
                    )

            if self.is_cancelled():
                self.cancelled.emit(tid)
                return
            self.succeeded.emit(tid, doc)
        except TaskCancelledError:
            self.cancelled.emit(tid)
        except Exception as exc:
            if self.is_cancelled():
                self.cancelled.emit(tid)
            else:
                self.failed.emit(tid, str(exc))
