# SPDX-License-Identifier: MIT
"""列摘 v0.3 主窗口：默认自动整表识别，支持首页与工作区一键切换纯文字提取、原图对照与安全编辑复制。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDropEvent, QImage, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..pdf_extract import OversizedImageError, load_source_image
from ..table.engine import TableRecognitionEngine
from ..table.types import TableDocument, friendly_structural_messages_zh
from ..text_extract import TextDocument
from .preview_canvas import PreviewCanvas
from .table_widget import EditableTablePane
from .text_widget import EditableTextPane
from .theme import APP_STYLESHEET, bgr_to_qpixmap, build_app_icon
from .worker import MODE_TABLE, MODE_TEXT, RecognitionRequest, RecognitionWorker

SUPPORTED_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".webp"}


@dataclass
class LoadedSource:
    source_path: Optional[Path]
    display_name: str
    page_index: int
    page_count: int
    image_bgr: np.ndarray


class ColumnOcrWindow(QMainWindow):
    """列摘 v0.3 桌面主窗口（默认表格识别，支持切换纯文字提取）。"""

    _DEFAULT_STATUS_TEXT = "本地离线识别 · 仅在本机处理"

    def __init__(self, engine: Optional[TableRecognitionEngine] = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("列摘 · 离线表格与文字识别工具")
        self.setWindowIcon(build_app_icon(48))
        self.resize(1240, 760)
        self.setMinimumSize(960, 620)
        self.setAcceptDrops(True)
        self.setStyleSheet(APP_STYLESHEET)

        self._engine = engine or TableRecognitionEngine()
        self._engine_lock = threading.Lock()
        self._active_worker: Optional[RecognitionWorker] = None
        self._retired_workers: list[RecognitionWorker] = []
        self._task_seq = 0
        self._current_task_id = 0
        self._is_running = False
        self._closing = False
        self._close_confirmed = False
        self._close_accepted = False

        self._mode: str = MODE_TABLE
        self._source: Optional[LoadedSource] = None
        self._doc: Optional[TableDocument] = None
        self._text_doc: Optional[TextDocument] = None
        self._last_error_msg: Optional[str] = None
        self._last_manual_roi: Optional[list[int]] = None

        self._build_ui()
        self._setup_shortcuts()
        self._sync_mode_ui()
        self._refresh_controls()

    @property
    def mode(self) -> str:
        return self._mode

    def _build_mode_toggle(self, table_text: str, text_text: str) -> tuple[QFrame, QPushButton, QPushButton]:
        frame = QFrame()
        frame.setObjectName("ModeToggle")
        hl = QHBoxLayout(frame)
        hl.setContentsMargins(2, 2, 2, 2)
        hl.setSpacing(2)

        btn_table = QPushButton(table_text)
        btn_table.setObjectName("ModeSegBtn")
        btn_table.setCheckable(True)
        btn_table.clicked.connect(lambda _checked=False: self.set_mode(MODE_TABLE))
        hl.addWidget(btn_table)

        btn_text = QPushButton(text_text)
        btn_text.setObjectName("ModeSegBtn")
        btn_text.setCheckable(True)
        btn_text.clicked.connect(lambda _checked=False: self.set_mode(MODE_TEXT))
        hl.addWidget(btn_text)

        return frame, btn_table, btn_text

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_home_page())
        self._stack.addWidget(self._build_workspace_page())
        outer.addWidget(self._stack, 1)

        # 底部状态栏
        status_frame = QFrame()
        status_frame.setObjectName("StatusBarFrame")
        status_frame.setFixedHeight(32)
        sl = QHBoxLayout(status_frame)
        sl.setContentsMargins(14, 0, 14, 0)
        sl.setSpacing(12)

        self._status_lbl = QLabel(self._DEFAULT_STATUS_TEXT)
        self._status_lbl.setStyleSheet("color: #475569; font-size: 12px; background: transparent;")
        sl.addWidget(self._status_lbl, 1)

        self._summary_lbl = QLabel("")
        self._summary_lbl.setStyleSheet("color: #64748B; font-size: 12px; background: transparent;")
        sl.addWidget(self._summary_lbl)
        outer.addWidget(status_frame)

    def _build_home_page(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(48, 40, 48, 40)
        vl.setSpacing(16)

        # 顶部品牌标识
        brand = QHBoxLayout()
        brand.addStretch(1)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(build_app_icon(40).pixmap(40, 40))
        brand.addWidget(icon_lbl)
        title_lbl = QLabel("列摘")
        title_lbl.setStyleSheet("font-size: 26px; font-weight: 700; color: #0F172A;")
        brand.addWidget(title_lbl)
        sub_lbl = QLabel("离线表格与纯文字识别工具")
        sub_lbl.setStyleSheet("font-size: 14px; color: #64748B; padding-top: 8px;")
        brand.addWidget(sub_lbl)
        brand.addStretch(1)
        vl.addLayout(brand)
        vl.addStretch(1)

        # 中央拖放区
        self._drop_card = QFrame()
        self._drop_card.setObjectName("DropZoneCard")
        self._drop_card.setMinimumSize(520, 326)
        self._drop_card.setMaximumWidth(680)
        dl = QVBoxLayout(self._drop_card)
        dl.setContentsMargins(36, 36, 36, 36)
        dl.setSpacing(14)
        dl.addStretch(1)

        # 首页简洁模式切换（默认表格识别，可先选纯文字再导入/粘贴）
        mode_row = QHBoxLayout()
        mode_row.addStretch(1)
        home_toggle, self._home_table_mode_btn, self._home_text_mode_btn = self._build_mode_toggle(
            "表格识别", "纯文字提取"
        )
        mode_row.addWidget(home_toggle)
        mode_row.addStretch(1)
        dl.addLayout(mode_row)

        self._home_title_lbl = QLabel("拖入 PDF 或图片，自动识别整张表格")
        self._home_title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._home_title_lbl.setStyleSheet(
            "font-size: 19px; font-weight: 600; color: #0F172A; background: transparent;"
        )
        dl.addWidget(self._home_title_lbl)

        self._home_sub_lbl = QLabel("支持 PDF、PNG、JPG、BMP、WebP，或直接按 Ctrl+V 粘贴微信截图")
        self._home_sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._home_sub_lbl.setStyleSheet("font-size: 13px; color: #64748B; background: transparent;")
        dl.addWidget(self._home_sub_lbl)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._home_open_btn = QPushButton("选择文件")
        self._home_open_btn.setObjectName("PrimaryBtn")
        self._home_open_btn.setMinimumSize(136, 38)
        self._home_open_btn.clicked.connect(lambda _checked=False: self.choose_file_dialog())
        btn_row.addWidget(self._home_open_btn)

        self._home_paste_btn = QPushButton("粘贴截图 (Ctrl+V)")
        self._home_paste_btn.setMinimumSize(148, 38)
        self._home_paste_btn.clicked.connect(lambda _checked=False: self.paste_from_clipboard())
        btn_row.addWidget(self._home_paste_btn)
        btn_row.addStretch(1)
        dl.addLayout(btn_row)

        dl.addStretch(1)
        center_row = QHBoxLayout()
        center_row.addStretch(1)
        center_row.addWidget(self._drop_card)
        center_row.addStretch(1)
        vl.addLayout(center_row)

        vl.addStretch(1)
        self._home_foot_lbl = QLabel("无需手动框选 · 识别后可直接编辑、按列复制或导出 Excel · 全程本地离线运行")
        self._home_foot_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._home_foot_lbl.setStyleSheet("font-size: 12px; color: #94A3B8;")
        vl.addWidget(self._home_foot_lbl)
        return page

    def _build_workspace_page(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(0)

        # ---- 顶部简洁工具栏 ----
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(50)
        tl = QHBoxLayout(top_bar)
        tl.setContentsMargins(10, 6, 10, 6)
        tl.setSpacing(6)

        self._back_home_btn = QPushButton("← 返回首页")
        self._back_home_btn.setToolTip("清空当前识别结果，返回首页，不会删除原文件")
        self._back_home_btn.clicked.connect(lambda _checked=False: self.return_to_home())
        tl.addWidget(self._back_home_btn)

        self._open_btn = QPushButton("打开新文件")
        self._open_btn.setToolTip("选择新的图片或 PDF 文件（保持当前识别模式）")
        self._open_btn.clicked.connect(lambda _checked=False: self.choose_file_dialog())
        tl.addWidget(self._open_btn)

        self._paste_btn = QPushButton("粘贴截图")
        self._paste_btn.setToolTip("从剪贴板粘贴图片或截图 (Ctrl+V)")
        self._paste_btn.clicked.connect(lambda _checked=False: self.paste_from_clipboard())
        tl.addWidget(self._paste_btn)

        ws_toggle, self._ws_table_mode_btn, self._ws_text_mode_btn = self._build_mode_toggle("表格", "文字")
        tl.addWidget(ws_toggle)

        self._manual_roi_btn = QPushButton("手动框选")
        self._manual_roi_btn.setCheckable(True)
        self._manual_roi_btn.setToolTip("仅需提取页面局部内容时，可在左侧原图拖拽框选区域")
        self._manual_roi_btn.toggled.connect(self._on_manual_roi_toggled)
        tl.addWidget(self._manual_roi_btn)

        self._rerun_btn = QPushButton("重新识别")
        self._rerun_btn.clicked.connect(lambda _checked=False: self._on_rerun_or_cancel())
        tl.addWidget(self._rerun_btn)

        # 多页 PDF 翻页控件（仅多页时显示）
        self._page_nav = QWidget()
        pnl = QHBoxLayout(self._page_nav)
        pnl.setContentsMargins(6, 0, 0, 0)
        pnl.setSpacing(4)
        self._prev_page_btn = QPushButton("上一页")
        self._prev_page_btn.clicked.connect(lambda _checked=False: self.switch_pdf_page(-1))
        pnl.addWidget(self._prev_page_btn)
        self._page_lbl = QLabel("第 1/1 页")
        self._page_lbl.setStyleSheet("color: #475569; font-size: 12px; padding: 0 4px;")
        pnl.addWidget(self._page_lbl)
        self._next_page_btn = QPushButton("下一页")
        self._next_page_btn.clicked.connect(lambda _checked=False: self.switch_pdf_page(1))
        pnl.addWidget(self._next_page_btn)
        self._page_nav.setVisible(False)
        tl.addWidget(self._page_nav)

        tl.addStretch(1)

        self._toggle_preview_btn = QPushButton("隐藏原图")
        self._toggle_preview_btn.setCheckable(True)
        self._toggle_preview_btn.toggled.connect(self._on_toggle_preview)
        tl.addWidget(self._toggle_preview_btn)

        self._copy_all_btn = QPushButton("复制整表")
        self._copy_all_btn.setObjectName("AccentOutlineBtn")
        self._copy_all_btn.clicked.connect(lambda _checked=False: self.copy_whole_table(interactive=True))
        tl.addWidget(self._copy_all_btn)

        self._export_btn = QPushButton("导出 Excel")
        self._export_btn.setObjectName("PrimaryBtn")
        self._export_btn.clicked.connect(lambda _checked=False: self.export_excel_dialog())
        tl.addWidget(self._export_btn)

        self._copy_text_sel_btn = QPushButton("复制选中")
        self._copy_text_sel_btn.setObjectName("AccentOutlineBtn")
        self._copy_text_sel_btn.setToolTip("复制右侧编辑框中当前选中的纯文字")
        self._copy_text_sel_btn.clicked.connect(lambda _checked=False: self.copy_text_selection(interactive=True))
        self._copy_text_sel_btn.setVisible(False)
        tl.addWidget(self._copy_text_sel_btn)

        self._copy_text_all_btn = QPushButton("复制全部")
        self._copy_text_all_btn.setObjectName("PrimaryBtn")
        self._copy_text_all_btn.setToolTip("一键复制当前编辑后的全部纯文字")
        self._copy_text_all_btn.clicked.connect(lambda _checked=False: self.copy_all_text(interactive=True))
        self._copy_text_all_btn.setVisible(False)
        tl.addWidget(self._copy_text_all_btn)

        vl.addWidget(top_bar)

        # ---- 按需提示区域（识别进度 / 浅黄疑点提示 / 浅蓝提醒 / 浅红严重结构异常）----
        banner_box = QWidget()
        bbl = QVBoxLayout(banner_box)
        bbl.setContentsMargins(12, 8, 12, 0)
        bbl.setSpacing(6)

        # 进度条
        self._progress_row = QFrame()
        self._progress_row.setObjectName("InfoBanner")
        prl = QHBoxLayout(self._progress_row)
        prl.setContentsMargins(12, 6, 12, 6)
        prl.setSpacing(10)
        self._progress_lbl = QLabel("正在自动识别表格...")
        self._progress_lbl.setStyleSheet("color: #1D4ED8; font-size: 12px; font-weight: 600; background: transparent;")
        prl.addWidget(self._progress_lbl)
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setFixedHeight(10)
        self._progress_bar.setMaximumWidth(220)
        prl.addWidget(self._progress_bar)
        prl.addStretch(1)
        self._progress_row.setVisible(False)
        bbl.addWidget(self._progress_row)

        # 低置信度浅黄提示（非阻断）
        self._hint_banner = QFrame()
        self._hint_banner.setObjectName("HintBanner")
        hbl = QHBoxLayout(self._hint_banner)
        hbl.setContentsMargins(12, 6, 12, 6)
        hbl.setSpacing(10)
        self._hint_lbl = QLabel("")
        self._hint_lbl.setStyleSheet("color: #854D0E; font-size: 12px; background: transparent;")
        hbl.addWidget(self._hint_lbl, 1)
        self._next_uncertain_btn = QPushButton("跳至下一处")
        self._next_uncertain_btn.clicked.connect(lambda _checked=False: self._table_pane.jump_to_next_uncertain())
        hbl.addWidget(self._next_uncertain_btn)
        self._hint_banner.setVisible(False)
        bbl.addWidget(self._hint_banner)

        # 普通中文信息提示（如多表提示、缺边已补全提醒，非阻断）
        self._info_banner = QFrame()
        self._info_banner.setObjectName("InfoBanner")
        ibl = QHBoxLayout(self._info_banner)
        ibl.setContentsMargins(12, 6, 12, 6)
        self._info_lbl = QLabel("")
        self._info_lbl.setWordWrap(True)
        self._info_lbl.setStyleSheet("color: #1E40AF; font-size: 12px; background: transparent;")
        ibl.addWidget(self._info_lbl, 1)
        self._info_banner.setVisible(False)
        bbl.addWidget(self._info_banner)

        # 严重结构异常 / 识别失败横幅
        self._error_banner = QFrame()
        self._error_banner.setObjectName("ErrorBanner")
        ebl = QHBoxLayout(self._error_banner)
        ebl.setContentsMargins(12, 8, 12, 8)
        ebl.setSpacing(10)
        self._error_lbl = QLabel("")
        self._error_lbl.setWordWrap(True)
        self._error_lbl.setStyleSheet("color: #991B1B; font-size: 12px; font-weight: 600; background: transparent;")
        ebl.addWidget(self._error_lbl, 1)
        self._err_to_text_btn = QPushButton("切换提取纯文字")
        self._err_to_text_btn.setObjectName("AccentOutlineBtn")
        self._err_to_text_btn.clicked.connect(lambda _checked=False: self.set_mode(MODE_TEXT))
        ebl.addWidget(self._err_to_text_btn)
        self._err_roi_btn = QPushButton("手动框选重识")
        self._err_roi_btn.clicked.connect(lambda _checked=False: self._manual_roi_btn.setChecked(True))
        ebl.addWidget(self._err_roi_btn)
        self._error_banner.setVisible(False)
        bbl.addWidget(self._error_banner)

        vl.addWidget(banner_box)

        # ---- 主工作区：左侧原图预览 + 右侧类 Excel 可编辑表格 ----
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setContentsMargins(12, 8, 12, 8)

        # 左侧原图区
        self._preview_panel = QWidget()
        pl = QVBoxLayout(self._preview_panel)
        pl.setContentsMargins(0, 0, 6, 0)
        pl.setSpacing(6)

        pbar = QHBoxLayout()
        pbar.setSpacing(6)
        self._file_name_lbl = QLabel("原图预览")
        self._file_name_lbl.setStyleSheet("color: #334155; font-size: 12px; font-weight: 600;")
        pbar.addWidget(self._file_name_lbl, 1)

        zoom_out_btn = QPushButton("缩小")
        zoom_out_btn.clicked.connect(lambda _checked=False: self._canvas.zoom_by(1.0 / 1.2))
        pbar.addWidget(zoom_out_btn)

        zoom_in_btn = QPushButton("放大")
        zoom_in_btn.clicked.connect(lambda _checked=False: self._canvas.zoom_by(1.2))
        pbar.addWidget(zoom_in_btn)

        fit_btn = QPushButton("适应窗口")
        fit_btn.clicked.connect(lambda _checked=False: self._canvas.fit_to_view())
        pbar.addWidget(fit_btn)
        pl.addLayout(pbar)

        self._canvas = PreviewCanvas()
        self._canvas.manualRoiSelected.connect(self._on_manual_roi_selected)
        self._canvas.roiModeExited.connect(self._on_roi_mode_exited)
        pl.addWidget(self._canvas, 1)

        # 右侧结果区（表格模式 / 纯文字模式切换）
        self._table_pane = EditableTablePane()
        self._table_pane.cellFocused.connect(self._on_cell_focused)
        self._table_pane.copyFeedback.connect(self._show_status)
        self._table_pane.documentEdited.connect(self._refresh_banners_and_controls)

        self._text_pane = EditableTextPane()
        self._text_pane.copyFeedback.connect(self._show_status)
        self._text_pane.documentEdited.connect(self._refresh_banners_and_controls)
        self._text_pane.selectionChangedState.connect(lambda _has_sel: self._refresh_controls())

        self._right_stack = QStackedWidget()
        self._right_stack.addWidget(self._table_pane)
        self._right_stack.addWidget(self._text_pane)

        self._splitter.addWidget(self._preview_panel)
        self._splitter.addWidget(self._right_stack)
        self._splitter.setSizes([450, 760])
        self._splitter.setStretchFactor(0, 4)
        self._splitter.setStretchFactor(1, 6)
        vl.addWidget(self._splitter, 1)

        # ---- 识别完成后的底部轻引导条（两模式统一，独立于状态栏与警告横幅） ----
        self._next_step_bar = QFrame()
        self._next_step_bar.setObjectName("NextStepBar")
        nsl = QHBoxLayout(self._next_step_bar)
        nsl.setContentsMargins(12, 5, 12, 5)
        nsl.setSpacing(8)

        self._next_open_btn = QPushButton("打开新文件")
        self._next_open_btn.setObjectName("InlineActionBtn")
        self._next_open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._next_open_btn.setToolTip("选择新的图片或 PDF 文件（保持当前识别模式）")
        self._next_open_btn.clicked.connect(lambda _checked=False: self.choose_file_dialog())
        nsl.addWidget(self._next_open_btn)

        self._next_step_lbl = QLabel("也可直接拖入图片、PDF，或按 Ctrl+V 粘贴截图继续识别")
        self._next_step_lbl.setWordWrap(True)
        self._next_step_lbl.setStyleSheet("color: #475569; font-size: 12px; background: transparent;")
        nsl.addWidget(self._next_step_lbl, 1)

        self._next_step_bar.setVisible(False)
        vl.addWidget(self._next_step_bar)

        return page

    def _setup_shortcuts(self) -> None:
        paste_sc = QShortcut(QKeySequence.StandardKey.Paste, self)
        paste_sc.activated.connect(self._on_paste_shortcut)

    def _on_paste_shortcut(self) -> None:
        if self._closing:
            return
        # 若正在编辑表格单元格文本，不抢占单元格内 Ctrl+V 文字粘贴
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            return
        cb = QApplication.clipboard()
        if cb is None:
            return
        if isinstance(fw, QPlainTextEdit) and cb.image().isNull():
            if cb.text():
                fw.paste()
            return
        if not cb.image().isNull():
            self.paste_from_clipboard()

    # ---------------- 模式切换（默认表格 / 纯文字） ----------------

    def _sync_mode_ui(self) -> None:
        is_text = self._mode == MODE_TEXT
        for btn, checked in (
            (self._home_table_mode_btn, not is_text),
            (self._home_text_mode_btn, is_text),
            (self._ws_table_mode_btn, not is_text),
            (self._ws_text_mode_btn, is_text),
        ):
            btn.blockSignals(True)
            btn.setChecked(checked)
            btn.blockSignals(False)

        if is_text:
            self._home_title_lbl.setText("拖入 PDF 或图片，直接提取纯文字")
            self._home_sub_lbl.setText("跳过表格结构直接识别文字 · 支持粘贴截图、拖入图片或打开 PDF 当前页")
            self._home_foot_lbl.setText("原图对照 · 支持直接编辑、复制选中或一键复制全部纯文字 · 全程本地离线运行")
        else:
            self._home_title_lbl.setText("拖入 PDF 或图片，自动识别整张表格")
            self._home_sub_lbl.setText("支持 PDF、PNG、JPG、BMP、WebP，或直接按 Ctrl+V 粘贴微信截图")
            self._home_foot_lbl.setText("无需手动框选 · 识别后可直接编辑、按列复制或导出 Excel · 全程本地离线运行")

        self._right_stack.setCurrentIndex(1 if is_text else 0)
        self._copy_all_btn.setVisible(not is_text)
        self._export_btn.setVisible(not is_text)
        self._copy_text_sel_btn.setVisible(is_text)
        self._copy_text_all_btn.setVisible(is_text)

    def _clear_all_results(self) -> None:
        self._doc = None
        self._text_doc = None
        self._last_manual_roi = None
        self._last_error_msg = None
        self._manual_roi_btn.setChecked(False)
        self._table_pane.clear_table()
        self._text_pane.clear_text()
        self._canvas.set_table_bbox(None)
        self._canvas.highlight_cell_bbox(None)

    def return_to_home(self) -> bool:
        """清空当前任务、预览、PDF/ROI 与识别结果并返回初始首页；有未保存编辑时先确认。"""
        if self._closing:
            return False
        if not self._confirm_discard_edits_if_needed():
            return False

        self.cancel_recognition()
        self._source = None
        self._clear_all_results()
        self._canvas.clear_preview()
        self._table_pane.table.clearFocus()
        self._text_pane.editor.clearFocus()
        self._file_name_lbl.setText("原图预览")
        if self._toggle_preview_btn.isChecked():
            self._toggle_preview_btn.setChecked(False)
        self._page_nav.setVisible(False)
        self._page_lbl.setText("第 1/1 页")
        self._prev_page_btn.setEnabled(False)
        self._next_page_btn.setEnabled(False)

        self.setWindowTitle("列摘 · 离线表格与文字识别工具")
        self._stack.setCurrentIndex(0)
        self._sync_mode_ui()
        self._refresh_banners_and_controls()
        self._show_status(self._DEFAULT_STATUS_TEXT)
        return True

    def set_mode(self, mode: str, *, auto_recognize: bool = True) -> bool:
        """在表格识别（默认）与纯文字提取间切换；已编辑内容切换前必须确认。"""
        if mode not in (MODE_TABLE, MODE_TEXT):
            raise ValueError(f"不支持的识别模式：{mode}")
        if self._closing:
            self._sync_mode_ui()
            return False
        if mode == self._mode:
            self._sync_mode_ui()
            return True
        if self._source is not None and not self._confirm_discard_edits_if_needed():
            self._sync_mode_ui()
            return False

        self.cancel_recognition()
        self._mode = mode
        self._clear_all_results()
        self._sync_mode_ui()
        self._refresh_banners_and_controls()

        if self._source is not None and auto_recognize:
            self.start_recognition(manual_roi=None)
        elif self._source is None:
            tip = "已切换到纯文字提取模式，可粘贴截图、拖入图片或打开文件" if mode == MODE_TEXT else "已切换到表格识别模式"
            self._show_status(tip)
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._manual_roi_btn.isChecked():
            self._manual_roi_btn.setChecked(False)
            event.accept()
            return
        super().keyPressEvent(event)

    # ---------------- 拖放 / 导入 / 粘贴 / 翻页 ----------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._closing:
            event.ignore()
            return
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in SUPPORTED_EXTS:
                    self._drop_card.setProperty("dragActive", True)
                    self._drop_card.style().unpolish(self._drop_card)
                    self._drop_card.style().polish(self._drop_card)
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._drop_card.setProperty("dragActive", False)
        self._drop_card.style().unpolish(self._drop_card)
        self._drop_card.style().polish(self._drop_card)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drop_card.setProperty("dragActive", False)
        self._drop_card.style().unpolish(self._drop_card)
        self._drop_card.style().polish(self._drop_card)
        if self._closing:
            event.ignore()
            return
        for url in event.mimeData().urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.suffix.lower() in SUPPORTED_EXTS:
                    self.load_file(p)
                    event.acceptProposedAction()
                    return
        event.ignore()

    def choose_file_dialog(self) -> None:
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "选择图片或 PDF 文件",
            "",
            "图片与 PDF (*.pdf *.png *.jpg *.jpeg *.bmp *.webp);;所有文件 (*.*)",
        )
        if path_str:
            self.load_file(Path(path_str))

    def _has_unsaved_edits(self) -> bool:
        table_dirty = self._doc is not None and self._doc.has_unsaved_edits()
        text_dirty = self._text_doc is not None and self._text_doc.has_unsaved_edits()
        return table_dirty or text_dirty

    def _confirm_discard_edits_if_needed(self) -> bool:
        if not self._has_unsaved_edits():
            return True
        if self._text_doc is not None and self._text_doc.has_unsaved_edits():
            msg = "当前纯文字内容有尚未复制的手动修改，继续操作将丢失这些修改，是否继续？"
        else:
            msg = "当前表格有尚未导出或复制的手动修改，继续操作将丢失这些修改，是否继续？"
        ans = QMessageBox.warning(
            self,
            "未保存的修改",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def load_file(self, file_path: Path, page_index: int = 0, *, auto_recognize: bool = True) -> bool:
        if self._closing:
            return False
        file_path = Path(file_path)
        if not file_path.is_file():
            QMessageBox.warning(self, "无法打开文件", f"找不到文件：{file_path}")
            return False
        if not self._confirm_discard_edits_if_needed():
            return False

        self.cancel_recognition()
        try:
            loaded = load_source_image(file_path, page_index=page_index)
        except OversizedImageError as exc:
            QMessageBox.warning(self, "图片尺寸过大", str(exc))
            return False
        except Exception as exc:
            QMessageBox.warning(self, "文件读取失败", f"无法打开 {file_path.name}：{exc}")
            return False

        self._source = LoadedSource(
            source_path=file_path,
            display_name=file_path.name,
            page_index=loaded.page_index,
            page_count=loaded.page_count,
            image_bgr=loaded.image_bgr,
        )
        self._apply_loaded_source(auto_recognize=auto_recognize)
        return True

    def load_bgr_image(self, image_bgr: np.ndarray, display_name: str = "剪贴板截图", *, auto_recognize: bool = True) -> bool:
        if self._closing or image_bgr is None or image_bgr.size == 0:
            return False
        if not self._confirm_discard_edits_if_needed():
            return False
        self.cancel_recognition()
        self._source = LoadedSource(
            source_path=None,
            display_name=display_name,
            page_index=0,
            page_count=1,
            image_bgr=image_bgr.copy(),
        )
        self._apply_loaded_source(auto_recognize=auto_recognize)
        return True

    def paste_from_clipboard(self, *, auto_recognize: bool = True) -> bool:
        cb = QApplication.clipboard()
        if cb is None:
            return False
        qimg = cb.image()
        if qimg.isNull():
            self._show_status("剪贴板中当前没有图片，请先截图后再按 Ctrl+V")
            return False
        rgba = qimg.convertToFormat(QImage.Format.Format_RGBA8888)
        w, h = rgba.width(), rgba.height()
        ptr = rgba.constBits()
        arr = np.frombuffer(ptr, dtype=np.uint8).reshape((h, w, 4))
        bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
        return self.load_bgr_image(bgr, display_name="剪贴板截图", auto_recognize=auto_recognize)

    def switch_pdf_page(self, delta: int) -> None:
        if self._source is None or self._source.source_path is None or self._source.page_count <= 1:
            return
        target = self._source.page_index + delta
        if 0 <= target < self._source.page_count:
            self.load_file(self._source.source_path, page_index=target, auto_recognize=True)

    def _apply_loaded_source(self, *, auto_recognize: bool) -> None:
        assert self._source is not None
        self._clear_all_results()
        self._sync_mode_ui()

        self._stack.setCurrentIndex(1)
        self._canvas.set_pixmap(bgr_to_qpixmap(self._source.image_bgr))
        self._file_name_lbl.setText(self._source.display_name)
        self.setWindowTitle(f"列摘 · {self._source.display_name}")

        multi = self._source.page_count > 1
        self._page_nav.setVisible(multi)
        if multi:
            self._page_lbl.setText(f"第 {self._source.page_index + 1}/{self._source.page_count} 页")
            self._prev_page_btn.setEnabled(self._source.page_index > 0)
            self._next_page_btn.setEnabled(self._source.page_index + 1 < self._source.page_count)

        self._refresh_banners_and_controls()
        if auto_recognize:
            self.start_recognition(manual_roi=None)

    # ---------------- 识别、取消与备用手动框选 ----------------

    def start_recognition(self, manual_roi: Optional[list[int]] = None) -> bool:
        if self._source is None or self._closing:
            return False
        if not self._confirm_discard_edits_if_needed():
            return False
        self.cancel_recognition()

        self._task_seq += 1
        tid = self._task_seq
        self._current_task_id = tid
        self._is_running = True
        self._last_error_msg = None
        self._last_manual_roi = list(manual_roi) if manual_roi is not None else None

        req = RecognitionRequest(
            task_id=tid,
            source_path=self._source.source_path,
            page_index=self._source.page_index,
            image_bgr=self._source.image_bgr,
            manual_roi=self._last_manual_roi,
            mode=self._mode,
        )
        worker = RecognitionWorker(req, self._engine, self._engine_lock, parent=self)
        worker.progress.connect(self._on_worker_progress)
        worker.succeeded.connect(self._on_worker_succeeded)
        worker.failed.connect(self._on_worker_failed)
        worker.cancelled.connect(self._on_worker_cancelled)
        worker.finished.connect(self._on_worker_finished, Qt.ConnectionType.QueuedConnection)

        self._active_worker = worker
        if self._mode == MODE_TEXT:
            self._progress_lbl.setText("正在直接提取纯文字，请稍候...")
        else:
            self._progress_lbl.setText("正在自动识别表格，请稍候...")
        self._progress_row.setVisible(True)
        self._refresh_banners_and_controls()
        worker.start()
        return True

    def _all_workers(self) -> list[RecognitionWorker]:
        workers: list[RecognitionWorker] = []
        if self._active_worker is not None:
            workers.append(self._active_worker)
        for w in self._retired_workers:
            if w not in workers:
                workers.append(w)
        return workers

    def cancel_recognition(self) -> None:
        if self._active_worker is not None:
            old = self._active_worker
            old.request_cancel()
            if old not in self._retired_workers:
                self._retired_workers.append(old)
            self._active_worker = None
        for w in list(self._retired_workers):
            w.request_cancel()
        # 递增令牌，确保旧任务任何滞后信号均被严格丢弃
        self._task_seq += 1
        self._current_task_id = self._task_seq
        self._is_running = False
        if not self._closing:
            self._progress_row.setVisible(False)
        self._refresh_controls()

    def _on_worker_finished(self) -> None:
        sender = self.sender()
        if isinstance(sender, RecognitionWorker):
            self._cleanup_worker(sender)

    def _cleanup_worker(self, worker: RecognitionWorker) -> None:
        if QThread.currentThread() is not worker:
            worker.wait()
        if worker in self._retired_workers:
            self._retired_workers.remove(worker)
        if self._active_worker is worker:
            self._active_worker = None
        worker.deleteLater()
        if self._closing and not self._all_workers() and not self._close_accepted:
            QTimer.singleShot(0, self._finalize_close)

    def _finalize_close(self) -> None:
        if self._closing and not self._all_workers() and not self._close_accepted:
            self.close()

    def _on_rerun_or_cancel(self) -> None:
        if self._closing:
            return
        if self._is_running:
            self.cancel_recognition()
            self._show_status("已取消识别")
        else:
            self.start_recognition(manual_roi=self._last_manual_roi)

    def _on_manual_roi_toggled(self, checked: bool) -> None:
        self._canvas.set_roi_mode(checked)
        if checked:
            if self._toggle_preview_btn.isChecked():
                self._toggle_preview_btn.setChecked(False)
            target = "文字" if self._mode == MODE_TEXT else "表格"
            self._show_status(f"请在左侧原图上按住左键拖选需要识别的{target}区域（按 Esc 取消）")

    def _on_roi_mode_exited(self) -> None:
        self._manual_roi_btn.blockSignals(True)
        self._manual_roi_btn.setChecked(False)
        self._manual_roi_btn.blockSignals(False)

    def _on_manual_roi_selected(self, roi: list[int]) -> None:
        if self.start_recognition(manual_roi=roi):
            self._show_status("已按手动框选区域重新识别...")
        else:
            self._show_status("已保留当前修改，未重新识别")

    def _on_toggle_preview(self, hidden: bool) -> None:
        self._preview_panel.setVisible(not hidden)
        self._toggle_preview_btn.setText("显示原图" if hidden else "隐藏原图")

    def _on_worker_progress(self, task_id: int, msg: str) -> None:
        if self._closing or task_id != self._current_task_id or self._source is None:
            return
        self._progress_lbl.setText(msg)

    def _on_worker_succeeded(self, task_id: int, doc: object) -> None:
        if self._closing or task_id != self._current_task_id or self._source is None:
            return
        if self._mode == MODE_TEXT:
            if not isinstance(doc, TextDocument):
                return
            self._is_running = False
            self._progress_row.setVisible(False)
            self._last_error_msg = None
            self._doc = None
            self._table_pane.clear_table()
            self._canvas.set_table_bbox(None)
            self._canvas.highlight_cell_bbox(None)
            self._text_doc = doc
            self._text_pane.load_document(doc)
            self._refresh_banners_and_controls()
            if doc.char_count == 0:
                self._show_status("未识别到文字，可对照原图直接编辑或使用「手动框选」重试")
            else:
                self._show_status(
                    f"文字提取完成，共 {doc.line_count} 行 / {doc.char_count} 字（耗时 {doc.elapsed_sec:.1f} 秒）"
                )
            return

        if not isinstance(doc, TableDocument):
            return
        self._is_running = False
        self._progress_row.setVisible(False)
        self._last_error_msg = None
        self._text_doc = None
        self._text_pane.clear_text()
        self._doc = doc
        self._canvas.set_table_bbox(doc.table_bbox)
        self._table_pane.load_document(doc, self._source.image_bgr)
        self._refresh_banners_and_controls()
        self._show_status(f"识别完成，共 {doc.rows_n} 行 × {doc.cols_n} 列（耗时 {doc.elapsed_sec:.1f} 秒）")

    def _on_worker_failed(self, task_id: int, err_msg: str) -> None:
        if self._closing or task_id != self._current_task_id or self._source is None:
            return
        self._is_running = False
        self._progress_row.setVisible(False)
        self._last_error_msg = err_msg
        if self._mode == MODE_TEXT:
            self._text_doc = None
            self._text_pane.clear_text()
            self._show_status(f"纯文字提取未完成：{err_msg}")
        else:
            self._doc = None
            self._table_pane.clear_table()
            self._canvas.set_table_bbox(None)
            self._canvas.highlight_cell_bbox(None)
            self._show_status(f"表格识别未完成，可在同一原图切换提取纯文字：{err_msg}")
        self._refresh_banners_and_controls()

    def _on_worker_cancelled(self, task_id: int) -> None:
        if self._closing or task_id != self._current_task_id or self._source is None:
            return
        self._is_running = False
        self._progress_row.setVisible(False)
        self._refresh_controls()

    def _on_cell_focused(self, bbox: Optional[list[int]]) -> None:
        if self._mode == MODE_TABLE:
            self._canvas.highlight_cell_bbox(bbox, center_on=True)

    # ---------------- 复制、导出与状态联动 ----------------

    def _can_output_current_doc(self) -> bool:
        return (
            not self._closing
            and not self._is_running
            and self._mode == MODE_TABLE
            and self._doc is not None
            and self._doc.rows_n > 0
            and self._doc.cols_n > 0
            and not self._doc.is_severely_broken
        )

    def _can_copy_all_text(self) -> bool:
        return (
            not self._closing
            and not self._is_running
            and self._mode == MODE_TEXT
            and self._text_doc is not None
            and len(self._text_pane.current_text()) > 0
        )

    def _can_copy_text_selection(self) -> bool:
        return (
            not self._closing
            and not self._is_running
            and self._mode == MODE_TEXT
            and self._text_doc is not None
            and self._text_pane.has_selection()
        )

    def copy_text_selection(self, *, interactive: bool = True) -> bool:
        if self._closing or self._is_running or self._mode != MODE_TEXT or self._text_doc is None:
            return False
        return self._text_pane.copy_selection(interactive=interactive)

    def copy_all_text(self, *, interactive: bool = True) -> bool:
        if not self._can_copy_all_text():
            return False
        ok = self._text_pane.copy_all(interactive=interactive)
        self._refresh_controls()
        return ok

    def copy_whole_table(self, *, interactive: bool = True) -> bool:
        if not self._can_output_current_doc():
            if interactive and self._doc is not None and self._doc.is_severely_broken:
                QMessageBox.warning(self, "表格结构异常", "当前表格结构存在明显异常，请先使用「手动框选」重新识别。")
            return False
        assert self._doc is not None
        return self._table_pane.copy_whole_table(interactive=interactive)

    def copy_column(self, col_idx: int, *, skip_header: Optional[bool] = None, interactive: bool = True) -> bool:
        if not self._can_output_current_doc():
            return False
        assert self._doc is not None
        return self._table_pane.copy_column(col_idx, skip_header=skip_header, interactive=interactive)

    def copy_selection(self, *, interactive: bool = True) -> bool:
        if not self._can_output_current_doc():
            return False
        return self._table_pane.copy_selection(interactive=interactive)

    def export_excel_dialog(self) -> Optional[Path]:
        if not self._can_output_current_doc():
            QMessageBox.warning(self, "无法导出", "当前没有可导出的可靠表格，请先完成识别或手动框选。")
            return None
        stem = self._source.source_path.stem if (self._source and self._source.source_path) else "列摘表格"
        default_name = f"{stem}_识别结果.xlsx"
        path_str, _ = QFileDialog.getSaveFileName(self, "导出 Excel 文件", default_name, "Excel 文件 (*.xlsx)")
        if not path_str:
            return None
        out_path = Path(path_str)
        if out_path.suffix.lower() != ".xlsx":
            out_path = out_path.with_suffix(".xlsx")
        return self.export_excel_to_path(out_path, interactive=True)

    def export_excel_to_path(self, out_path: Path, *, interactive: bool = True) -> Optional[Path]:
        """以原子防覆盖方式导出当前已编辑表格为纯文本 Excel。"""
        if not self._can_output_current_doc():
            return None
        assert self._doc is not None
        try:
            self._doc.export_xlsx(out_path, highlight_uncertain=True)
        except FileExistsError:
            if interactive:
                QMessageBox.warning(
                    self,
                    "文件已存在",
                    f"目标文件已存在，为保护历史文件不被覆盖，请更换一个新的文件名：\n{out_path}",
                )
            return None
        except Exception as exc:
            if interactive:
                QMessageBox.warning(self, "导出失败", f"保存 Excel 失败：{exc}")
            return None
        self._show_status(f"已导出 Excel：{out_path.name}（纯文本格式，保留前导零与合并单元格）")
        return out_path

    def _refresh_banners_and_controls(self) -> None:
        self._hint_banner.setVisible(False)
        self._info_banner.setVisible(False)
        self._error_banner.setVisible(False)

        if self._mode == MODE_TEXT:
            if self._last_error_msg:
                self._error_lbl.setText(f"纯文字提取失败：{self._last_error_msg}")
                self._err_to_text_btn.setVisible(False)
                self._error_banner.setVisible(True)
                self._summary_lbl.setText("")
            elif self._text_doc is not None:
                if self._text_doc.char_count == 0:
                    self._info_lbl.setText("未在当前画面中识别到文字，可对照原图直接编辑或改用「手动框选」")
                    self._info_banner.setVisible(True)
                self._summary_lbl.setText(f"{self._text_doc.line_count} 行 · {self._text_doc.char_count} 字")
            else:
                self._summary_lbl.setText("")
            self._refresh_controls()
            return

        doc = self._doc
        if self._last_error_msg:
            self._error_lbl.setText(f"表格识别失败：{self._last_error_msg}（可直接切换提取纯文字）")
            self._err_to_text_btn.setVisible(self._source is not None)
            self._error_banner.setVisible(True)
            self._summary_lbl.setText("")
        elif doc is not None:
            if doc.is_severely_broken:
                msgs = friendly_structural_messages_zh(
                    [doc.structural_error] if doc.structural_error else ["no_ocr_text"]
                )
                self._error_lbl.setText("表格结构异常：" + "；".join(msgs))
                self._err_to_text_btn.setVisible(self._source is not None)
                self._error_banner.setVisible(True)
            else:
                n_unc = doc.uncertain_cell_count
                if n_unc > 0:
                    self._hint_lbl.setText(
                        f"有 {n_unc} 个单元格可能不准确，已用浅黄色标出，建议对照原图核对（可直接复制或导出）"
                    )
                    self._hint_banner.setVisible(True)
                if doc.structural_warnings:
                    w_msgs = friendly_structural_messages_zh(doc.structural_warnings)
                    if w_msgs:
                        self._info_lbl.setText("提醒：" + "；".join(w_msgs))
                        self._info_banner.setVisible(True)

            self._summary_lbl.setText(f"{doc.rows_n} 行 × {doc.cols_n} 列")
        else:
            self._summary_lbl.setText("")

        self._refresh_controls()

    def _refresh_controls(self) -> None:
        if self._closing:
            for btn in (
                self._home_open_btn,
                self._home_paste_btn,
                self._home_table_mode_btn,
                self._home_text_mode_btn,
                self._back_home_btn,
                self._open_btn,
                self._next_open_btn,
                self._paste_btn,
                self._ws_table_mode_btn,
                self._ws_text_mode_btn,
                self._manual_roi_btn,
                self._rerun_btn,
                self._prev_page_btn,
                self._next_page_btn,
                self._copy_all_btn,
                self._export_btn,
                self._copy_text_sel_btn,
                self._copy_text_all_btn,
                self._err_to_text_btn,
                self._err_roi_btn,
            ):
                btn.setEnabled(False)
            self._next_step_bar.setVisible(False)
            self._table_pane.set_output_enabled(False)
            self._table_pane.setEnabled(False)
            self._text_pane.set_output_enabled(False)
            self._text_pane.setEnabled(False)
            return

        has_src = self._source is not None
        can_output = self._can_output_current_doc()
        can_text_all = self._can_copy_all_text()
        can_text_sel = self._can_copy_text_selection()
        show_next_bar = (
            has_src
            and not self._is_running
            and (self._doc is not None or self._text_doc is not None or self._last_error_msg is not None)
        )

        self._home_open_btn.setEnabled(True)
        self._home_paste_btn.setEnabled(True)
        self._home_table_mode_btn.setEnabled(True)
        self._home_text_mode_btn.setEnabled(True)
        self._back_home_btn.setEnabled(True)
        self._open_btn.setEnabled(True)
        self._next_open_btn.setEnabled(True)
        self._paste_btn.setEnabled(True)
        self._ws_table_mode_btn.setEnabled(True)
        self._ws_text_mode_btn.setEnabled(True)
        self._rerun_btn.setEnabled(has_src)
        self._next_step_bar.setVisible(show_next_bar)
        if self._is_running:
            self._rerun_btn.setText("取消识别")
            self._rerun_btn.setObjectName("DangerBtn")
        else:
            self._rerun_btn.setText("重新识别")
            self._rerun_btn.setObjectName("")
        self._rerun_btn.style().unpolish(self._rerun_btn)
        self._rerun_btn.style().polish(self._rerun_btn)

        self._manual_roi_btn.setEnabled(has_src and not self._is_running)
        self._err_to_text_btn.setEnabled(has_src and not self._is_running)
        self._err_roi_btn.setEnabled(has_src and not self._is_running)
        self._copy_all_btn.setEnabled(can_output)
        self._export_btn.setEnabled(can_output)
        self._copy_text_sel_btn.setEnabled(can_text_sel)
        self._copy_text_all_btn.setEnabled(can_text_all)

        self._table_pane.set_output_enabled(can_output)
        self._table_pane.setEnabled(not self._is_running)
        self._text_pane.set_output_enabled(not self._is_running and self._mode == MODE_TEXT and self._text_doc is not None)
        self._text_pane.setEnabled(not self._is_running)

    def _show_status(self, msg: str) -> None:
        self._status_lbl.setText(msg)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closing:
            if self._all_workers():
                event.ignore()
            else:
                self._close_accepted = True
                event.accept()
            return

        if not self._close_confirmed and self._has_unsaved_edits():
            if self._text_doc is not None and self._text_doc.has_unsaved_edits():
                msg = "当前纯文字内容还有尚未复制的手动修改，确定要关闭窗口吗？"
            else:
                msg = "当前表格还有尚未导出或复制的手动修改，确定要关闭窗口吗？"
            ans = QMessageBox.warning(
                self,
                "未保存的修改",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return

        self._close_confirmed = True
        self._closing = True
        self.cancel_recognition()

        if self._all_workers():
            self._progress_lbl.setText("正在停止后台识别，完成后将自动关闭...")
            self._progress_row.setVisible(True)
            self._show_status("正在等待后台识别任务安全结束，完成后将自动关闭窗口...")
            self._refresh_controls()
            event.ignore()
            return

        self._close_accepted = True
        event.accept()
