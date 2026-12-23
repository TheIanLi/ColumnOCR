# SPDX-License-Identifier: MIT
"""列摘 v0.3 主窗口：默认自动整表识别，支持首页与工作区一键切换纯文字提取、原图对照与安全编辑复制。"""

from __future__ import annotations

import datetime
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
from PySide6.QtCore import QEvent, Qt, QThread, QTimer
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
    QSizePolicy,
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
    source_uid: int = 0


@dataclass
class _ModeSessionState:
    """同一来源同一页在单个模式（表格 / 纯文字）下的纯内存会话状态。"""

    doc: Optional[TableDocument] = None
    text_doc: Optional[TextDocument] = None
    result_token: int = 0
    confirmed_doc: Optional[TableDocument] = None
    confirmed_result_token: int = 0
    confirmed_source_uid: int = 0
    confirmed_page_index: int = -1
    manual_roi: Optional[list[int]] = None
    last_error_msg: Optional[str] = None
    rerun_notice: Optional[str] = None
    partial_copied_since_edit: bool = False


class ColumnOcrWindow(QMainWindow):
    """列摘 v0.3 桌面主窗口（默认表格识别，支持切换纯文字提取）。"""

    _DEFAULT_STATUS_TEXT = "本地离线识别 · 仅在本机处理"
    _PAGE_NAV_DEBOUNCE_MS = 180

    def __init__(self, engine: Optional[TableRecognitionEngine] = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("列摘 · 离线表格与文字识别工具")
        self.setWindowIcon(build_app_icon(48))
        self.resize(1240, 760)
        self.setMinimumSize(960, 620)
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self.setStyleSheet(APP_STYLESHEET)

        self._engine = engine or TableRecognitionEngine()
        self._engine_lock = threading.Lock()
        self._active_worker: Optional[RecognitionWorker] = None
        self._retired_workers: list[RecognitionWorker] = []
        self._task_seq = 0
        self._current_task_id = 0
        self._source_seq = 0
        self._result_token_seq = 0
        self._pending_request: Optional[RecognitionRequest] = None
        self._is_running = False
        self._closing = False
        self._close_confirmed = False
        self._close_accepted = False

        self._mode: str = MODE_TABLE
        self._source: Optional[LoadedSource] = None
        self._mode_states: dict[str, _ModeSessionState] = {
            MODE_TABLE: _ModeSessionState(),
            MODE_TEXT: _ModeSessionState(),
        }
        self._last_export_dir: Optional[Path] = None

        self._page_nav_debounce_ms: int = self._PAGE_NAV_DEBOUNCE_MS
        self._pending_page_target: Optional[int] = None
        self._pending_page_source_uid: int = 0
        self._pending_page_path: Optional[Path] = None
        self._page_nav_timer = QTimer(self)
        self._page_nav_timer.setSingleShot(True)
        self._page_nav_timer.timeout.connect(self._commit_pending_page_jump)

        self._build_ui()
        self._setup_shortcuts()
        self._sync_mode_ui()
        self._refresh_controls()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def _table_state(self) -> _ModeSessionState:
        return self._mode_states[MODE_TABLE]

    @property
    def _text_state(self) -> _ModeSessionState:
        return self._mode_states[MODE_TEXT]

    def _current_mode_state(self) -> _ModeSessionState:
        return self._mode_states[self._mode]

    @property
    def _doc(self) -> Optional[TableDocument]:
        return self._table_state.doc if self._mode == MODE_TABLE else None

    @property
    def _text_doc(self) -> Optional[TextDocument]:
        return self._text_state.text_doc if self._mode == MODE_TEXT else None

    @property
    def _last_manual_roi(self) -> Optional[list[int]]:
        return self._current_mode_state().manual_roi

    @property
    def _last_error_msg(self) -> Optional[str]:
        return self._current_mode_state().last_error_msg

    @property
    def _rerun_notice(self) -> Optional[str]:
        return self._current_mode_state().rerun_notice

    @property
    def _partial_copied_since_edit(self) -> bool:
        return self._current_mode_state().partial_copied_since_edit

    @property
    def _result_token(self) -> int:
        return self._current_mode_state().result_token

    @property
    def _confirmed_doc(self) -> Optional[TableDocument]:
        return self._table_state.confirmed_doc if self._mode == MODE_TABLE else None

    @property
    def _confirmed_result_token(self) -> int:
        return self._table_state.confirmed_result_token if self._mode == MODE_TABLE else 0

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
        self._status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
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
        self._manual_roi_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._manual_roi_btn.setToolTip("仅需提取页面局部内容时，可在左侧原图拖拽框选区域（按 Esc 取消）")
        self._manual_roi_btn.toggled.connect(self._on_manual_roi_toggled)
        tl.addWidget(self._manual_roi_btn)

        self._rerun_btn = QPushButton("重新识别")
        self._rerun_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._rerun_btn.clicked.connect(lambda _checked=False: self._on_rerun_or_cancel())
        tl.addWidget(self._rerun_btn)

        tl.addStretch(1)

        self._toggle_preview_btn = QPushButton("隐藏原图")
        self._toggle_preview_btn.setCheckable(True)
        self._toggle_preview_btn.toggled.connect(self._on_toggle_preview)
        tl.addWidget(self._toggle_preview_btn)

        self._copy_all_btn = QPushButton("复制整表")
        self._copy_all_btn.setObjectName("AccentOutlineBtn")
        self._copy_all_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._copy_all_btn.clicked.connect(lambda _checked=False: self.copy_whole_table(interactive=True))
        tl.addWidget(self._copy_all_btn)

        self._export_btn = QPushButton("导出 Excel")
        self._export_btn.setObjectName("PrimaryBtn")
        self._export_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._export_btn.clicked.connect(lambda _checked=False: self.export_excel_dialog())
        tl.addWidget(self._export_btn)

        self._copy_text_sel_btn = QPushButton("复制选中")
        self._copy_text_sel_btn.setObjectName("AccentOutlineBtn")
        self._copy_text_sel_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._copy_text_sel_btn.setToolTip("复制右侧编辑框中当前选中的纯文字")
        self._copy_text_sel_btn.clicked.connect(lambda _checked=False: self.copy_text_selection(interactive=True))
        self._copy_text_sel_btn.setVisible(False)
        tl.addWidget(self._copy_text_sel_btn)

        self._copy_text_all_btn = QPushButton("复制全部")
        self._copy_text_all_btn.setObjectName("PrimaryBtn")
        self._copy_text_all_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._copy_text_all_btn.setToolTip("一键复制当前编辑后的全部纯文字")
        self._copy_text_all_btn.clicked.connect(lambda _checked=False: self.copy_all_text(interactive=True))
        self._copy_text_all_btn.setVisible(False)
        tl.addWidget(self._copy_text_all_btn)

        vl.addWidget(top_bar)

        # ---- 独立紧凑 PDF 翻页与跳页条（仅打开 PDF 时显示，小屏 960px 不挤占顶部工具栏）----
        self._page_nav = QFrame()
        self._page_nav.setObjectName("PdfPageBar")
        self._page_nav.setFixedHeight(36)
        pnl = QHBoxLayout(self._page_nav)
        pnl.setContentsMargins(12, 4, 12, 4)
        pnl.setSpacing(6)

        self._page_lbl = QLabel("第 1 / 1 页")
        self._page_lbl.setStyleSheet("color: #334155; font-size: 12px; font-weight: 600; background: transparent;")
        pnl.addWidget(self._page_lbl)

        self._prev_page_btn = QPushButton("上一页")
        self._prev_page_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._prev_page_btn.clicked.connect(lambda _checked=False: self.switch_pdf_page(-1, debounce=True))
        pnl.addWidget(self._prev_page_btn)

        self._next_page_btn = QPushButton("下一页")
        self._next_page_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._next_page_btn.clicked.connect(lambda _checked=False: self.switch_pdf_page(1, debounce=True))
        pnl.addWidget(self._next_page_btn)

        jump_lbl = QLabel("跳至")
        jump_lbl.setStyleSheet("color: #64748B; font-size: 12px; padding-left: 6px; background: transparent;")
        pnl.addWidget(jump_lbl)

        self._page_jump_input = QLineEdit("1")
        self._page_jump_input.setObjectName("PageJumpInput")
        self._page_jump_input.setFixedWidth(54)
        self._page_jump_input.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_jump_input.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._page_jump_input.returnPressed.connect(self._on_page_jump_submitted)
        self._page_jump_input.installEventFilter(self)
        pnl.addWidget(self._page_jump_input)

        self._page_total_lbl = QLabel("/ 1 页")
        self._page_total_lbl.setStyleSheet("color: #64748B; font-size: 12px; background: transparent;")
        pnl.addWidget(self._page_total_lbl)

        self._page_jump_btn = QPushButton("跳转")
        self._page_jump_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._page_jump_btn.clicked.connect(lambda _checked=False: self._on_page_jump_submitted())
        pnl.addWidget(self._page_jump_btn)

        self._page_nav_hint_lbl = QLabel("")
        self._page_nav_hint_lbl.setStyleSheet("color: #1D4ED8; font-size: 12px; padding-left: 6px; background: transparent;")
        pnl.addWidget(self._page_nav_hint_lbl, 1)

        self._page_nav.setVisible(False)
        vl.addWidget(self._page_nav)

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

        # 当前局部框选范围条（仅在局部框选生效时显示，不挤占顶部工具栏宽度）
        self._roi_scope_bar = QFrame()
        self._roi_scope_bar.setObjectName("RoiScopeBar")
        rsl = QHBoxLayout(self._roi_scope_bar)
        rsl.setContentsMargins(12, 5, 12, 5)
        rsl.setSpacing(8)
        self._roi_scope_lbl = QLabel("")
        self._roi_scope_lbl.setWordWrap(True)
        self._roi_scope_lbl.setStyleSheet("color: #92400E; font-size: 12px; font-weight: 600; background: transparent;")
        rsl.addWidget(self._roi_scope_lbl, 1)
        self._reselect_roi_btn = QPushButton("重新框选")
        self._reselect_roi_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._reselect_roi_btn.setToolTip("在左侧原图上重新拖选需要识别的局部区域")
        self._reselect_roi_btn.clicked.connect(lambda _checked=False: self._manual_roi_btn.setChecked(True))
        rsl.addWidget(self._reselect_roi_btn)
        self._restore_full_page_btn = QPushButton("恢复整页")
        self._restore_full_page_btn.setObjectName("AccentOutlineBtn")
        self._restore_full_page_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._restore_full_page_btn.setToolTip("取消局部框选范围，按当前页完整画面重新识别")
        self._restore_full_page_btn.clicked.connect(lambda _checked=False: self.restore_full_page())
        rsl.addWidget(self._restore_full_page_btn)
        self._roi_scope_bar.setVisible(False)
        bbl.addWidget(self._roi_scope_bar)

        # 低置信度浅黄提示（非阻断）
        self._hint_banner = QFrame()
        self._hint_banner.setObjectName("HintBanner")
        hbl = QHBoxLayout(self._hint_banner)
        hbl.setContentsMargins(12, 6, 12, 6)
        hbl.setSpacing(10)
        self._hint_lbl = QLabel("")
        self._hint_lbl.setWordWrap(True)
        self._hint_lbl.setStyleSheet("color: #854D0E; font-size: 12px; background: transparent;")
        hbl.addWidget(self._hint_lbl, 1)
        self._next_uncertain_btn = QPushButton("跳至下一处")
        self._next_uncertain_btn.clicked.connect(lambda _checked=False: self._table_pane.jump_to_next_uncertain())
        hbl.addWidget(self._next_uncertain_btn)
        self._hint_banner.setVisible(False)
        bbl.addWidget(self._hint_banner)

        # 普通中文信息提示（如多表提示、缺边已补全提醒、重跑保留提示，非阻断）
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

        # 严重结构异常 / 识别失败横幅（双行紧凑布局，展示全部原因并避免挤宽 960px 窗口）
        self._error_banner = QFrame()
        self._error_banner.setObjectName("ErrorBanner")
        ebl = QVBoxLayout(self._error_banner)
        ebl.setContentsMargins(12, 8, 12, 8)
        ebl.setSpacing(6)
        self._error_lbl = QLabel("")
        self._error_lbl.setWordWrap(True)
        self._error_lbl.setStyleSheet("color: #991B1B; font-size: 12px; font-weight: 600; background: transparent;")
        ebl.addWidget(self._error_lbl)

        err_actions = QHBoxLayout()
        err_actions.setContentsMargins(0, 0, 0, 0)
        err_actions.setSpacing(8)
        self._confirm_risk_btn = QPushButton("我已核对，允许复制和导出")
        self._confirm_risk_btn.setObjectName("ConfirmRiskBtn")
        self._confirm_risk_btn.setToolTip("人工核对当前表格后点击，解锁本次结果的复制与 Excel 导出")
        self._confirm_risk_btn.clicked.connect(lambda _checked=False: self.confirm_current_table_output())
        self._confirm_risk_btn.setVisible(False)
        err_actions.addWidget(self._confirm_risk_btn)

        self._err_roi_btn = QPushButton("手动框选重识")
        self._err_roi_btn.clicked.connect(lambda _checked=False: self._manual_roi_btn.setChecked(True))
        err_actions.addWidget(self._err_roi_btn)

        self._err_to_text_btn = QPushButton("切换提取纯文字")
        self._err_to_text_btn.setObjectName("AccentOutlineBtn")
        self._err_to_text_btn.clicked.connect(lambda _checked=False: self.set_mode(MODE_TEXT))
        err_actions.addWidget(self._err_to_text_btn)
        err_actions.addStretch(1)
        ebl.addLayout(err_actions)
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
        self._file_name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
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
        self._canvas.roiTooSmall.connect(self._on_roi_too_small)
        self._canvas.roiCancelled.connect(self._on_roi_cancelled)
        pl.addWidget(self._canvas, 1)

        # 右侧结果区（表格模式 / 纯文字模式切换）
        self._table_pane = EditableTablePane()
        self._table_pane.set_output_confirm_handler(self._ensure_table_output_allowed)
        self._table_pane.cellFocused.connect(self._on_cell_focused)
        self._table_pane.copyFeedback.connect(self._show_status)
        self._table_pane.documentEdited.connect(lambda: self._on_mode_document_edited(MODE_TABLE))
        self._table_pane.partialCopied.connect(lambda: self._on_mode_partial_copied(MODE_TABLE))
        self._table_pane.fullSaved.connect(lambda: self._on_mode_full_saved(MODE_TABLE))

        self._text_pane = EditableTextPane()
        self._text_pane.copyFeedback.connect(self._show_status)
        self._text_pane.documentEdited.connect(lambda: self._on_mode_document_edited(MODE_TEXT))
        self._text_pane.partialCopied.connect(lambda: self._on_mode_partial_copied(MODE_TEXT))
        self._text_pane.fullSaved.connect(lambda: self._on_mode_full_saved(MODE_TEXT))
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
        cb = QApplication.clipboard()
        if cb is None:
            return
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            if not fw.isReadOnly():
                txt = cb.text()
                if txt:
                    fw.insert(txt)
            return
        if isinstance(fw, QPlainTextEdit) and cb.image().isNull():
            if not fw.isReadOnly():
                txt = cb.text()
                if txt:
                    fw.insertPlainText(txt)
            return
        if not cb.image().isNull():
            self.paste_from_clipboard()
        else:
            self._show_status("剪贴板中当前没有图片，请先截图后再按 Ctrl+V")

    def eventFilter(self, obj, event) -> bool:
        if obj is self._page_jump_input and event.type() == QEvent.Type.KeyPress:
            ke: QKeyEvent = event
            if ke.key() == Qt.Key.Key_Escape:
                self._page_jump_input.clearFocus()
                self._sync_page_nav_ui(force_input=True)
                return True
        return super().eventFilter(obj, event)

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

    def _clear_table_confirmation(self) -> None:
        st = self._table_state
        st.confirmed_doc = None
        st.confirmed_result_token = 0
        st.confirmed_source_uid = 0
        st.confirmed_page_index = -1
        self._table_pane.set_manual_confirmed(False)

    def _clear_confirmation(self) -> None:
        self._clear_table_confirmation()

    def _clear_mode_result(self, mode: str) -> None:
        self._result_token_seq += 1
        st = self._mode_states[mode]
        st.result_token = 0
        st.manual_roi = None
        st.last_error_msg = None
        st.rerun_notice = None
        st.partial_copied_since_edit = False
        if mode == MODE_TABLE:
            st.doc = None
            self._clear_table_confirmation()
            self._table_pane.clear_table()
        else:
            st.text_doc = None
            self._text_pane.clear_text()

    def _clear_all_results(self) -> None:
        self._clear_mode_result(MODE_TABLE)
        self._clear_mode_result(MODE_TEXT)
        self._manual_roi_btn.setChecked(False)
        self._canvas.set_table_bbox(None)
        self._canvas.set_active_roi(None)
        self._canvas.highlight_cell_bbox(None)

    def _has_reusable_result(self, mode: str) -> bool:
        """判断同一来源同一页在指定模式下是否已有可保留复用的结果或手改内容。"""
        st = self._mode_states[mode]
        if mode == MODE_TEXT:
            if st.text_doc is None:
                return False
            return bool(st.text_doc.text.strip()) or st.text_doc.is_edited or st.text_doc.has_unsaved_edits()
        if st.doc is None:
            return False
        return (
            st.doc.has_usable_table
            or st.doc.has_unsaved_edits()
            or st.doc.grid != st.doc.original_grid
        )

    def _sync_canvas_for_active_mode(self) -> None:
        if self._source is None:
            return
        st = self._current_mode_state()
        self._canvas.set_active_roi(st.manual_roi)
        if self._mode == MODE_TABLE:
            self._canvas.set_table_bbox(st.doc.table_bbox if st.doc is not None else None)
            self._table_pane.sync_active_cell_focus()
        else:
            self._canvas.set_table_bbox(None)
            self._canvas.highlight_cell_bbox(None)

    def _cancel_pending_page_jump(self) -> None:
        self._page_nav_timer.stop()
        self._pending_page_target = None
        self._pending_page_source_uid = 0
        self._pending_page_path = None

    def _is_pdf_source(self) -> bool:
        return (
            self._source is not None
            and self._source.source_path is not None
            and self._source.source_path.suffix.lower() == ".pdf"
        )

    def _sync_page_nav_ui(self, *, force_input: bool = False) -> None:
        is_pdf = self._is_pdf_source()
        self._page_nav.setVisible(is_pdf)
        if not is_pdf or self._source is None:
            self._page_lbl.setText("第 1 / 1 页")
            self._page_total_lbl.setText("/ 1 页")
            self._page_jump_input.setText("1")
            self._page_nav_hint_lbl.setText("")
            self._prev_page_btn.setEnabled(False)
            self._next_page_btn.setEnabled(False)
            self._page_jump_input.setEnabled(False)
            self._page_jump_btn.setEnabled(False)
            return

        total = max(1, self._source.page_count)
        actual_idx = self._source.page_index
        pending = (
            self._pending_page_target
            if (
                self._pending_page_target is not None
                and self._pending_page_source_uid == self._source.source_uid
                and self._pending_page_path == self._source.source_path
            )
            else None
        )
        display_idx = pending if pending is not None else actual_idx
        self._page_lbl.setText(f"第 {display_idx + 1} / {total} 页")
        self._page_total_lbl.setText(f"/ {total} 页")
        if force_input or not self._page_jump_input.hasFocus() or pending is not None:
            self._page_jump_input.setText(str(display_idx + 1))
        self._page_jump_input.setPlaceholderText(f"1-{total}")

        if pending is not None and pending != actual_idx:
            self._page_nav_hint_lbl.setText(f"即将切换至第 {pending + 1} 页…")
        else:
            self._page_nav_hint_lbl.setText("")

        if self._closing:
            for w in (self._prev_page_btn, self._next_page_btn, self._page_jump_input, self._page_jump_btn):
                w.setEnabled(False)
                w.setToolTip("正在关闭窗口")
            return

        multi = total > 1
        can_prev = multi and display_idx > 0
        can_next = multi and (display_idx + 1 < total)
        self._prev_page_btn.setEnabled(can_prev)
        self._next_page_btn.setEnabled(can_next)
        self._page_jump_input.setEnabled(multi)
        self._page_jump_btn.setEnabled(multi)

        if not multi:
            self._prev_page_btn.setToolTip("当前 PDF 共 1 页，无需翻页")
            self._next_page_btn.setToolTip("当前 PDF 共 1 页，无需翻页")
            self._page_jump_input.setToolTip("当前 PDF 共 1 页，无需跳转")
            self._page_jump_btn.setToolTip("当前 PDF 共 1 页，无需跳转")
        else:
            self._prev_page_btn.setToolTip("切换到上一页（支持连续点击快速翻页）" if can_prev else "已是第 1 页")
            self._next_page_btn.setToolTip(
                "切换到下一页（支持连续点击快速翻页）" if can_next else f"已是最后一页（第 {total} 页）"
            )
            self._page_jump_input.setToolTip(f"输入 1–{total} 之间的页码，按回车或点击「跳转」")
            self._page_jump_btn.setToolTip(f"跳转到输入的页码（1–{total}）")

    def return_to_home(self) -> bool:
        """清空当前任务、预览、PDF/ROI 与两模式内存识别结果并返回初始首页；有未保存编辑时先确认。"""
        if self._closing:
            return False
        self._cancel_pending_page_jump()
        if not self._confirm_discard_edits_if_needed(scope="all"):
            self._sync_page_nav_ui()
            return False

        self.cancel_recognition()
        self._source = None
        self._clear_all_results()
        self._canvas.clear_preview()
        self._table_pane.table.clearFocus()
        self._text_pane.editor.clearFocus()
        self._file_name_lbl.setText("原图预览")
        self._file_name_lbl.setToolTip("")
        if self._toggle_preview_btn.isChecked():
            self._toggle_preview_btn.setChecked(False)
        self._sync_page_nav_ui()

        self.setWindowTitle("列摘 · 离线表格与文字识别工具")
        self._stack.setCurrentIndex(0)
        self._sync_mode_ui()
        self._refresh_banners_and_controls()
        self._show_status(self._DEFAULT_STATUS_TEXT)
        return True

    def set_mode(self, mode: str, *, auto_recognize: bool = True) -> bool:
        """在表格识别（默认）与纯文字提取间切换；同一来源同一页在内存中保留两模式结果与编辑，切回不重复识别。"""
        if mode not in (MODE_TABLE, MODE_TEXT):
            raise ValueError(f"不支持的识别模式：{mode}")
        if self._closing:
            self._sync_mode_ui()
            return False
        if mode == self._mode:
            self._sync_mode_ui()
            return True

        self._cancel_pending_page_jump()
        self.cancel_recognition()
        self._manual_roi_btn.setChecked(False)
        self._mode = mode
        self._sync_mode_ui()
        self._sync_canvas_for_active_mode()
        self._sync_page_nav_ui()
        self._refresh_banners_and_controls()

        if self._source is not None:
            if self._has_reusable_result(mode):
                tip = (
                    "已切回纯文字模式（已保留当前页提取结果与编辑状态）"
                    if mode == MODE_TEXT
                    else "已切回表格模式（已保留当前页识别结果与编辑状态）"
                )
                self._show_status(tip)
            elif auto_recognize:
                # 目标模式尚无有效可复用结果（未识别过或上次失败/空结果），执行一次识别
                target_roi = self._current_mode_state().manual_roi
                self._clear_mode_result(mode)
                self._sync_canvas_for_active_mode()
                self.start_recognition(manual_roi=target_roi)
        else:
            tip = "已切换到纯文字提取模式，可粘贴截图、拖入图片或打开文件" if mode == MODE_TEXT else "已切换到表格识别模式"
            self._show_status(tip)
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._manual_roi_btn.isChecked():
            self._manual_roi_btn.setChecked(False)
            self._show_status("已取消手动框选")
            event.accept()
            return
        if not self._is_running and not self._closing and self._stack.currentIndex() == 1:
            fw = QApplication.focusWidget()
            if not isinstance(fw, (QLineEdit, QPlainTextEdit)):
                if EditableTablePane._is_undo_key(event):
                    handled = (
                        self._table_pane.undo()
                        if self._mode == MODE_TABLE
                        else self._text_pane.undo()
                    )
                    if handled:
                        event.accept()
                        return
                elif EditableTablePane._is_redo_key(event):
                    handled = (
                        self._table_pane.redo()
                        if self._mode == MODE_TABLE
                        else self._text_pane.redo()
                    )
                    if handled:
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

    def _mode_has_unsaved_edits(self, mode: str) -> bool:
        st = self._mode_states[mode]
        if mode == MODE_TEXT:
            return st.text_doc is not None and st.text_doc.has_unsaved_edits()
        return st.doc is not None and st.doc.has_unsaved_edits()

    def _has_unsaved_edits(self, *, scope: str = "all") -> bool:
        if scope == "current":
            return self._mode_has_unsaved_edits(self._mode)
        return self._mode_has_unsaved_edits(MODE_TABLE) or self._mode_has_unsaved_edits(MODE_TEXT)

    def _build_unsaved_edits_message(self, *, closing: bool = False, scope: str = "all") -> str:
        tail = "确定要关闭窗口吗？" if closing else "继续操作将丢失这些修改，是否继续？"
        table_dirty = self._mode_has_unsaved_edits(MODE_TABLE) if (scope == "all" or self._mode == MODE_TABLE) else False
        text_dirty = self._mode_has_unsaved_edits(MODE_TEXT) if (scope == "all" or self._mode == MODE_TEXT) else False
        table_partial = self._table_state.partial_copied_since_edit
        text_partial = self._text_state.partial_copied_since_edit

        if table_dirty and text_dirty:
            notes: list[str] = []
            if table_partial:
                notes.append("表格刚才仅复制了单列或选区")
            if text_partial:
                notes.append("纯文字刚才仅复制了选中片段")
            extra = f"（{'，'.join(notes)}）" if notes else ""
            return (
                f"当前页的表格模式与纯文字模式均有尚未完整保存的手动修改{extra}"
                f"（表格尚未复制整表或导出 Excel，纯文字尚未点击「复制全部」）。{tail}"
            )
        if text_dirty:
            prefix = "当前纯文字" if self._mode == MODE_TEXT else "当前页已保留的纯文字模式"
            if text_partial:
                return f"{prefix}仍有尚未完整保存的手动修改（刚才仅复制了选中片段，尚未点击「复制全部」）。{tail}"
            return f"{prefix}有尚未完整复制的手动修改（尚未点击「复制全部」），{tail}"
        prefix = "当前表格" if self._mode == MODE_TABLE else "当前页已保留的表格模式"
        if table_partial:
            return f"{prefix}仍有尚未完整保存的手动修改（刚才仅复制了单列或选区，尚未复制整表或导出 Excel）。{tail}"
        return f"{prefix}有尚未完整保存的手动修改（尚未复制整表或导出 Excel），{tail}"

    def _confirm_discard_edits_if_needed(self, *, scope: str = "all") -> bool:
        if not self._has_unsaved_edits(scope=scope):
            return True
        msg = self._build_unsaved_edits_message(closing=False, scope=scope)
        ans = QMessageBox.warning(
            self,
            "未完整保存的修改",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def load_file(self, file_path: Path, page_index: int = 0, *, auto_recognize: bool = True) -> bool:
        if self._closing:
            return False
        self._cancel_pending_page_jump()
        file_path = Path(file_path)
        if not file_path.is_file():
            QMessageBox.warning(self, "无法打开文件", f"找不到文件：{file_path}")
            self._sync_page_nav_ui()
            return False
        if not self._confirm_discard_edits_if_needed(scope="all"):
            self._sync_page_nav_ui()
            return False

        self.cancel_recognition()
        try:
            loaded = load_source_image(file_path, page_index=page_index)
        except OversizedImageError as exc:
            QMessageBox.warning(self, "图片尺寸过大", str(exc))
            self._sync_page_nav_ui()
            return False
        except Exception as exc:
            QMessageBox.warning(self, "文件读取失败", f"无法打开 {file_path.name}：{exc}")
            self._sync_page_nav_ui()
            return False

        self._source_seq += 1
        self._source = LoadedSource(
            source_path=file_path,
            display_name=file_path.name,
            page_index=loaded.page_index,
            page_count=loaded.page_count,
            image_bgr=loaded.image_bgr,
            source_uid=self._source_seq,
        )
        self._apply_loaded_source(auto_recognize=auto_recognize)
        return True

    def load_bgr_image(self, image_bgr: np.ndarray, display_name: str = "剪贴板截图", *, auto_recognize: bool = True) -> bool:
        if self._closing or image_bgr is None or image_bgr.size == 0:
            return False
        self._cancel_pending_page_jump()
        if not self._confirm_discard_edits_if_needed(scope="all"):
            self._sync_page_nav_ui()
            return False
        self.cancel_recognition()
        self._source_seq += 1
        self._source = LoadedSource(
            source_path=None,
            display_name=display_name,
            page_index=0,
            page_count=1,
            image_bgr=image_bgr.copy(),
            source_uid=self._source_seq,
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
        if w <= 0 or h <= 0:
            self._show_status("剪贴板图片无效，请重新截图后再试")
            return False
        ptr = rgba.constBits()
        bpl = rgba.bytesPerLine()
        raw = np.frombuffer(ptr, dtype=np.uint8)
        if bpl == w * 4:
            arr = raw[: h * w * 4].reshape((h, w, 4))
        else:
            arr = raw[: h * bpl].reshape((h, bpl))[:, : w * 4].reshape((h, w, 4))
        bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
        return self.load_bgr_image(bgr, display_name="剪贴板截图", auto_recognize=auto_recognize)

    def go_to_pdf_page(self, page_index: int) -> bool:
        """切换到指定 0-based PDF 页码（受双模式未保存修改保护，并防止跨页串用）。"""
        self._cancel_pending_page_jump()
        if self._closing or not self._is_pdf_source() or self._source is None or self._source.source_path is None:
            return False
        if page_index < 0 or page_index >= self._source.page_count:
            self._sync_page_nav_ui(force_input=True)
            return False
        if page_index == self._source.page_index:
            self._sync_page_nav_ui(force_input=True)
            return True
        ok = self.load_file(self._source.source_path, page_index=page_index, auto_recognize=True)
        if not ok:
            self._sync_page_nav_ui(force_input=True)
        return ok

    def jump_to_pdf_page(self, page_number: int) -> bool:
        """按 1-based 页码跳转 PDF 页面。"""
        self._cancel_pending_page_jump()
        if self._closing or not self._is_pdf_source() or self._source is None:
            return False
        total = self._source.page_count
        if page_number < 1 or page_number > total:
            self._sync_page_nav_ui(force_input=True)
            self._show_status(f"页码超出范围，请输入 1–{total} 之间的页码")
            return False
        target_idx = page_number - 1
        if target_idx == self._source.page_index:
            self._sync_page_nav_ui(force_input=True)
            self._show_status(f"当前已在第 {page_number} 页")
            return True
        return self.go_to_pdf_page(target_idx)

    def _on_page_jump_submitted(self) -> bool:
        if self._closing or not self._is_pdf_source() or self._source is None:
            return False
        raw = self._page_jump_input.text().strip()
        total = self._source.page_count
        if not raw.isdigit():
            self._sync_page_nav_ui(force_input=True)
            self._show_status(f"请输入 1–{total} 之间的有效页码")
            return False
        return self.jump_to_pdf_page(int(raw))

    def _commit_pending_page_jump(self) -> None:
        target = self._pending_page_target
        src_uid = self._pending_page_source_uid
        src_path = self._pending_page_path
        self._cancel_pending_page_jump()
        if target is None or self._closing or self._source is None:
            return
        if self._source.source_uid != src_uid or self._source.source_path != src_path:
            return
        if target == self._source.page_index:
            self._sync_page_nav_ui()
            return
        self.go_to_pdf_page(target)

    def switch_pdf_page(self, delta: int, *, debounce: bool = False) -> bool:
        """翻页接口：直接程序调用默认立即翻页（兼容旧接口）；UI 按钮启用连续翻页防抖。"""
        if self._closing or not self._is_pdf_source() or self._source is None or self._source.page_count <= 1:
            return False
        step = int(delta)
        if step == 0:
            return False
        if not debounce:
            self._cancel_pending_page_jump()
            target = self._source.page_index + step
            if 0 <= target < self._source.page_count:
                return self.go_to_pdf_page(target)
            return False

        same_pending = (
            self._pending_page_target is not None
            and self._pending_page_source_uid == self._source.source_uid
            and self._pending_page_path == self._source.source_path
        )
        base = self._pending_page_target if same_pending and self._pending_page_target is not None else self._source.page_index
        target = max(0, min(self._source.page_count - 1, base + step))
        if target == base:
            return False
        if target == self._source.page_index:
            self._cancel_pending_page_jump()
            self._sync_page_nav_ui()
            return True

        self._pending_page_target = target
        self._pending_page_source_uid = self._source.source_uid
        self._pending_page_path = self._source.source_path
        self._sync_page_nav_ui()
        self._page_nav_timer.start(max(0, int(self._page_nav_debounce_ms)))
        return True

    def _apply_loaded_source(self, *, auto_recognize: bool) -> None:
        assert self._source is not None
        self._cancel_pending_page_jump()
        self._clear_all_results()
        self._sync_mode_ui()

        self._stack.setCurrentIndex(1)
        self._canvas.set_pixmap(bgr_to_qpixmap(self._source.image_bgr))
        self._file_name_lbl.setText(self._source.display_name)
        self._file_name_lbl.setToolTip(
            str(self._source.source_path) if self._source.source_path is not None else self._source.display_name
        )
        self.setWindowTitle(f"列摘 · {self._source.display_name}")
        self._sync_page_nav_ui(force_input=True)

        self._refresh_banners_and_controls()
        if auto_recognize:
            self.start_recognition(manual_roi=None)

    # ---------------- 识别、取消与备用手动框选 ----------------

    def _has_valid_current_result(self) -> bool:
        if self._mode == MODE_TEXT:
            return self._text_state.text_doc is not None and bool(self._text_state.text_doc.text.strip())
        return self._table_state.doc is not None and self._table_state.doc.has_usable_table

    def _current_matching_request(self, task_id: int) -> Optional[RecognitionRequest]:
        if self._closing or self._source is None or self._pending_request is None:
            return None
        req = self._pending_request
        if task_id != self._current_task_id or req.task_id != task_id:
            return None
        if req.source_uid != self._source.source_uid:
            return None
        if req.source_path != self._source.source_path:
            return None
        if req.page_index != self._source.page_index:
            return None
        if req.mode != self._mode:
            return None
        return req

    def start_recognition(self, manual_roi: Optional[list[int]] = None) -> bool:
        if self._source is None or self._closing:
            return False
        self._cancel_pending_page_jump()
        self._sync_page_nav_ui()
        if not self._confirm_discard_edits_if_needed(scope="current"):
            return False
        self.cancel_recognition()

        st = self._current_mode_state()
        self._task_seq += 1
        tid = self._task_seq
        self._current_task_id = tid
        self._is_running = True
        st.rerun_notice = None
        if not self._has_valid_current_result():
            st.last_error_msg = None
        pending_roi = list(manual_roi) if manual_roi is not None else None

        req = RecognitionRequest(
            task_id=tid,
            source_path=self._source.source_path,
            page_index=self._source.page_index,
            image_bgr=self._source.image_bgr,
            manual_roi=pending_roi,
            mode=self._mode,
            source_uid=self._source.source_uid,
        )
        self._pending_request = req
        self._canvas.set_active_roi(pending_roi)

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

    def restore_full_page(self) -> bool:
        """退出当前模式的局部框选范围，恢复对当前页整页画面重新识别。"""
        if self._source is None or self._closing or self._is_running or self._last_manual_roi is None:
            return False
        return self.start_recognition(manual_roi=None)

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
        # 递增令牌并清空待完成请求，确保旧任务任何滞后信号均被严格丢弃
        self._pending_request = None
        self._task_seq += 1
        self._current_task_id = self._task_seq
        self._is_running = False
        if not self._closing:
            self._progress_row.setVisible(False)
            if self._source is not None:
                self._canvas.set_active_roi(self._last_manual_roi)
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

    def _preserve_previous_result_notice(self, reason_prefix: str) -> None:
        """同文件同页同模式重跑失败/空结果/取消时，恢复原范围框并给出明确保留提示。"""
        st = self._current_mode_state()
        if self._source is not None:
            self._canvas.set_active_roi(st.manual_roi)
            if self._mode == MODE_TABLE and st.doc is not None:
                self._canvas.set_table_bbox(st.doc.table_bbox)
        if self._mode == MODE_TABLE:
            st.rerun_notice = f"{reason_prefix}，已保留上次有效结果、手动修改、核对确认与原识别范围"
        else:
            st.rerun_notice = f"{reason_prefix}，已保留上次有效结果、手动修改与原识别范围"
        self._refresh_banners_and_controls()
        self._show_status(st.rerun_notice)

    def _on_rerun_or_cancel(self) -> None:
        if self._closing:
            return
        if self._is_running:
            had_valid = self._has_valid_current_result()
            self.cancel_recognition()
            if had_valid:
                self._preserve_previous_result_notice("已取消本次重新识别")
            else:
                self._show_status("已取消识别")
        else:
            self.start_recognition(manual_roi=self._last_manual_roi)

    def _on_manual_roi_toggled(self, checked: bool) -> None:
        self._canvas.set_roi_mode(checked)
        if checked:
            if self._toggle_preview_btn.isChecked():
                self._toggle_preview_btn.setChecked(False)
            self._canvas.setFocus()
            target = "文字" if self._mode == MODE_TEXT else "表格"
            self._show_status(f"请在左侧原图上按住左键拖选需要识别的{target}区域（按 Esc 取消）")

    def _on_roi_mode_exited(self) -> None:
        self._manual_roi_btn.blockSignals(True)
        self._manual_roi_btn.setChecked(False)
        self._manual_roi_btn.blockSignals(False)

    def _on_roi_too_small(self, width: int, height: int) -> None:
        self._show_status(
            f"框选区域过小（当前 {width}×{height} 像素，至少需 24×24 像素），请重新拖选更大范围或按 Esc 取消"
        )

    def _on_roi_cancelled(self) -> None:
        self._show_status("已取消手动框选")

    def _on_manual_roi_selected(self, roi: list[int]) -> None:
        if self.start_recognition(manual_roi=roi):
            self._show_status("已按手动框选区域重新识别...")
        else:
            self._show_status("已保留当前修改，未重新识别")

    def _on_toggle_preview(self, hidden: bool) -> None:
        self._preview_panel.setVisible(not hidden)
        self._toggle_preview_btn.setText("显示原图" if hidden else "隐藏原图")

    def _on_worker_progress(self, task_id: int, msg: str) -> None:
        if self._current_matching_request(task_id) is None:
            return
        self._progress_lbl.setText(msg)

    def _on_worker_succeeded(self, task_id: int, doc: object) -> None:
        req = self._current_matching_request(task_id)
        if req is None:
            return
        self._pending_request = None
        self._is_running = False
        self._progress_row.setVisible(False)

        if self._mode == MODE_TEXT:
            if not isinstance(doc, TextDocument):
                self._refresh_banners_and_controls()
                return
            if not doc.text.strip() and self._has_valid_current_result():
                self._preserve_previous_result_notice("本次重新识别未提取到有效文字")
                return
            st = self._text_state
            self._result_token_seq += 1
            st.result_token = self._result_token_seq
            st.partial_copied_since_edit = False
            st.last_error_msg = None
            st.rerun_notice = None
            st.manual_roi = list(req.manual_roi) if req.manual_roi is not None else None
            st.text_doc = doc
            self._canvas.set_table_bbox(None)
            self._canvas.highlight_cell_bbox(None)
            self._canvas.set_active_roi(st.manual_roi)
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
            self._refresh_banners_and_controls()
            return
        if not doc.has_usable_table and self._has_valid_current_result():
            self._preserve_previous_result_notice("本次重新识别未找到有效表格")
            return
        st = self._table_state
        self._result_token_seq += 1
        st.result_token = self._result_token_seq
        self._clear_table_confirmation()
        st.partial_copied_since_edit = False
        st.last_error_msg = None
        st.rerun_notice = None
        st.manual_roi = list(req.manual_roi) if req.manual_roi is not None else None
        st.doc = doc
        self._canvas.set_table_bbox(doc.table_bbox)
        self._canvas.set_active_roi(st.manual_roi)
        assert self._source is not None
        self._table_pane.load_document(doc, self._source.image_bgr)
        self._refresh_banners_and_controls()
        self._show_status(f"识别完成，共 {doc.rows_n} 行 × {doc.cols_n} 列（耗时 {doc.elapsed_sec:.1f} 秒）")

    def _on_worker_failed(self, task_id: int, err_msg: str) -> None:
        req = self._current_matching_request(task_id)
        if req is None:
            return
        self._pending_request = None
        self._is_running = False
        self._progress_row.setVisible(False)
        if self._has_valid_current_result():
            self._preserve_previous_result_notice(f"重新识别失败（{err_msg}）")
            return
        st = self._current_mode_state()
        st.last_error_msg = err_msg
        st.rerun_notice = None
        self._canvas.set_active_roi(st.manual_roi)
        if self._mode == MODE_TEXT:
            st.text_doc = None
            st.result_token = 0
            st.partial_copied_since_edit = False
            self._text_pane.clear_text()
            self._show_status(f"纯文字提取未完成：{err_msg}")
        else:
            st.doc = None
            st.result_token = 0
            st.partial_copied_since_edit = False
            self._clear_table_confirmation()
            self._table_pane.clear_table()
            self._canvas.set_table_bbox(None)
            self._canvas.highlight_cell_bbox(None)
            self._show_status(f"表格识别未完成，可在同一原图切换提取纯文字：{err_msg}")
        self._refresh_banners_and_controls()

    def _on_worker_cancelled(self, task_id: int) -> None:
        req = self._current_matching_request(task_id)
        if req is None:
            return
        self._pending_request = None
        self._is_running = False
        self._progress_row.setVisible(False)
        if self._has_valid_current_result():
            self._preserve_previous_result_notice("已取消本次重新识别")
        else:
            self._canvas.set_active_roi(self._last_manual_roi)
            self._refresh_controls()

    def _on_cell_focused(self, bbox: Optional[list[int]]) -> None:
        if self._mode == MODE_TABLE:
            self._canvas.highlight_cell_bbox(bbox, center_on=True)

    def _on_mode_document_edited(self, mode: str) -> None:
        # 编辑绝不自动确认严重结构异常；若撤销回到已保存状态则清除该模式的部分复制标志
        if not self._mode_has_unsaved_edits(mode):
            self._mode_states[mode].partial_copied_since_edit = False
        if mode == self._mode:
            self._refresh_banners_and_controls()

    def _on_mode_partial_copied(self, mode: str) -> None:
        if self._mode_has_unsaved_edits(mode):
            self._mode_states[mode].partial_copied_since_edit = True

    def _on_mode_full_saved(self, mode: str) -> None:
        self._mode_states[mode].partial_copied_since_edit = False
        if mode == self._mode:
            self._refresh_controls()

    # ---------------- 人工确认、复制、导出与状态联动 ----------------

    def _current_doc_error_messages(self) -> list[str]:
        if self._doc is None or not self._doc.is_severely_broken:
            return []
        codes = [self._doc.structural_error] if self._doc.structural_error else ["no_ocr_text"]
        return friendly_structural_messages_zh(codes)

    def _is_current_doc_confirmed(self) -> bool:
        if self._mode != MODE_TABLE or self._source is None:
            return False
        st = self._table_state
        return (
            st.doc is not None
            and st.doc.is_severely_broken
            and st.doc.has_usable_table
            and st.confirmed_doc is st.doc
            and st.confirmed_result_token == st.result_token
            and st.result_token > 0
            and st.confirmed_source_uid == self._source.source_uid
            and st.confirmed_page_index == self._source.page_index
        )

    def _can_confirm_current_doc(self) -> bool:
        return (
            not self._closing
            and not self._is_running
            and self._mode == MODE_TABLE
            and self._doc is not None
            and self._doc.is_severely_broken
            and self._doc.has_usable_table
            and not self._is_current_doc_confirmed()
        )

    def confirm_current_table_output(self) -> bool:
        """人工确认当前存在结构异常但可用的表格结果，仅严格绑定当前来源、页码与同一有效结果。"""
        if not self._can_confirm_current_doc():
            return self._is_current_doc_confirmed()
        assert self._source is not None
        st = self._table_state
        st.confirmed_doc = st.doc
        st.confirmed_result_token = st.result_token
        st.confirmed_source_uid = self._source.source_uid
        st.confirmed_page_index = self._source.page_index
        self._table_pane.set_manual_confirmed(True)
        self._refresh_banners_and_controls()
        self._show_status("已人工核对确认，当前表格结果已允许复制和导出")
        return True

    def _can_trigger_table_output(self) -> bool:
        """是否存在可触发复制/导出的有效表格（忙碌/空白/无有效表一律禁用）。"""
        return (
            not self._closing
            and not self._is_running
            and self._mode == MODE_TABLE
            and self._doc is not None
            and self._doc.has_usable_table
        )

    def _can_output_current_doc(self) -> bool:
        """当前表格是否已可直接输出（无严重结构异常，或已完成当前结果的人工确认）。"""
        return (
            self._can_trigger_table_output()
            and self._doc is not None
            and (not self._doc.is_severely_broken or self._is_current_doc_confirmed())
        )

    def _ensure_table_output_allowed(self, action_label: str, interactive: bool) -> bool:
        """所有表格复制/导出入口共享的统一确认门禁；非交互调用绝不绕过未确认异常。"""
        if not self._can_trigger_table_output():
            return False
        assert self._doc is not None
        if not self._doc.is_severely_broken or self._is_current_doc_confirmed():
            return True
        if not interactive:
            return False

        msgs = self._current_doc_error_messages()
        reasons_text = "\n".join(f"• {m}" for m in msgs) if msgs else "• 表格结构存在明显异常"
        ans = QMessageBox.warning(
            self,
            "核对确认后继续",
            f"当前表格检测到以下结构风险：\n{reasons_text}\n\n"
            f"请确认已对照左侧原图核对内容。确认后将解锁当前结果并立即执行「{action_label}」。\n\n"
            "是否确认已核对并立即执行？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            self._show_status(f"已取消「{action_label}」，尚未确认结构风险")
            return False
        self.confirm_current_table_output()
        return True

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
        if not self._can_trigger_table_output():
            return False
        return self._table_pane.copy_whole_table(interactive=interactive)

    def copy_column(self, col_idx: int, *, skip_header: Optional[bool] = None, interactive: bool = True) -> bool:
        if not self._can_trigger_table_output():
            return False
        return self._table_pane.copy_column(col_idx, skip_header=skip_header, interactive=interactive)

    def copy_selection(self, *, interactive: bool = True) -> bool:
        if not self._can_trigger_table_output():
            return False
        return self._table_pane.copy_selection(interactive=interactive)

    @staticmethod
    def _sanitize_filename_stem(raw_stem: str) -> str:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (raw_stem or "").strip())
        return cleaned.strip(" .")

    def suggest_excel_export_path(
        self,
        target_dir: Optional[Path] = None,
        *,
        now: Optional[datetime.datetime] = None,
    ) -> Path:
        """生成建议 Excel 导出路径：PDF 加页码、截图加日期时间、同目录同名递增，绝不覆盖已有文件。"""
        src = self._source
        if target_dir is not None:
            base_dir = Path(target_dir)
        elif src is not None and src.source_path is not None:
            base_dir = src.source_path.parent
        elif self._last_export_dir is not None and self._last_export_dir.is_dir():
            base_dir = self._last_export_dir
        else:
            base_dir = Path.cwd()

        if src is not None and src.source_path is not None:
            stem = self._sanitize_filename_stem(src.source_path.stem) or "列摘表格"
            if src.source_path.suffix.lower() == ".pdf":
                base_stem = f"{stem}_第{src.page_index + 1}页_识别结果"
            else:
                base_stem = f"{stem}_识别结果"
        else:
            ts = (now or datetime.datetime.now()).strftime("%Y%m%d_%H%M%S")
            base_stem = f"列摘截图_{ts}"

        candidate = base_dir / f"{base_stem}.xlsx"
        if not candidate.exists():
            return candidate
        for seq in range(2, 10000):
            candidate = base_dir / f"{base_stem}_{seq}.xlsx"
            if not candidate.exists():
                return candidate
        ts_fallback = (now or datetime.datetime.now()).strftime("%Y%m%d_%H%M%S_%f")
        return base_dir / f"{base_stem}_{ts_fallback}.xlsx"

    def export_excel_dialog(self) -> Optional[Path]:
        if not self._can_trigger_table_output():
            QMessageBox.warning(self, "无法导出", "当前没有可导出的有效表格，请先完成识别或手动框选。")
            return None
        if not self._ensure_table_output_allowed("导出 Excel", interactive=True):
            return None
        suggested = self.suggest_excel_export_path()
        path_str, _ = QFileDialog.getSaveFileName(self, "导出 Excel 文件", str(suggested), "Excel 文件 (*.xlsx)")
        if not path_str:
            return None
        out_path = Path(path_str)
        if out_path.suffix.lower() != ".xlsx":
            out_path = out_path.with_suffix(".xlsx")
        return self.export_excel_to_path(out_path, interactive=True)

    def export_excel_to_path(self, out_path: Path, *, interactive: bool = True) -> Optional[Path]:
        """以原子防覆盖方式导出当前已编辑表格为纯文本 Excel（安全导出逻辑不变）。"""
        if not self._ensure_table_output_allowed("导出 Excel", interactive=interactive):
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
        self._last_export_dir = Path(out_path).parent
        self._table_state.partial_copied_since_edit = False
        self._refresh_controls()
        self._show_status(f"已导出 Excel：{out_path.name}（纯文本格式，保留前导零与合并单元格）")
        return out_path

    def _refresh_banners_and_controls(self) -> None:
        self._hint_banner.setVisible(False)
        self._info_banner.setVisible(False)
        self._error_banner.setVisible(False)
        self._confirm_risk_btn.setVisible(False)

        if self._source is not None and self._last_manual_roi is not None:
            x0, y0, x1, y1 = self._last_manual_roi
            w = max(0, x1 - x0)
            h = max(0, y1 - y0)
            self._roi_scope_lbl.setText(f"当前范围：局部框选（{x0}, {y0} – {x1}, {y1}，{w}×{h} px）")
            self._roi_scope_bar.setVisible(True)
        else:
            self._roi_scope_bar.setVisible(False)

        scope_suffix = " · 局部范围" if self._last_manual_roi is not None else ""
        info_parts: list[str] = []
        if self._rerun_notice:
            info_parts.append(self._rerun_notice)

        if self._mode == MODE_TEXT:
            if self._last_error_msg:
                self._error_lbl.setText(f"纯文字提取失败：{self._last_error_msg}")
                self._err_to_text_btn.setVisible(False)
                self._error_banner.setVisible(True)
                self._summary_lbl.setText("")
            elif self._text_doc is not None:
                if self._text_doc.char_count == 0 and not self._rerun_notice:
                    info_parts.append("未在当前画面中识别到文字，可对照原图直接编辑或改用「手动框选」")
                self._summary_lbl.setText(f"{self._text_doc.line_count} 行 · {self._text_doc.char_count} 字{scope_suffix}")
            else:
                self._summary_lbl.setText("")

            if info_parts:
                self._info_lbl.setText("\n".join(info_parts))
                self._info_banner.setVisible(True)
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
                msgs = self._current_doc_error_messages()
                if self._is_current_doc_confirmed():
                    info_parts.append("已人工核对，允许复制和导出当前结果（原异常提示：" + "；".join(msgs) + "）")
                else:
                    if len(msgs) > 1:
                        formatted = "\n".join(f"{idx}. {m}" for idx, m in enumerate(msgs, 1))
                        self._error_lbl.setText(f"表格结构异常（共 {len(msgs)} 项）：\n{formatted}")
                    else:
                        self._error_lbl.setText("表格结构异常：" + "；".join(msgs))
                    self._confirm_risk_btn.setVisible(doc.has_usable_table)
                    self._err_to_text_btn.setVisible(self._source is not None)
                    self._error_banner.setVisible(True)
            elif not doc.has_usable_table:
                self._error_lbl.setText("未在当前画面中识别到有效表格内容，可尝试「手动框选重识」或「切换提取纯文字」")
                self._confirm_risk_btn.setVisible(False)
                self._err_to_text_btn.setVisible(self._source is not None)
                self._error_banner.setVisible(True)

            n_unc = doc.uncertain_cell_count
            if n_unc > 0:
                if doc.is_severely_broken and not self._is_current_doc_confirmed():
                    self._hint_lbl.setText(
                        f"另有 {n_unc} 个低把握单元格已用浅黄色标出，建议对照原图核对后再确认复制或导出"
                    )
                else:
                    self._hint_lbl.setText(
                        f"有 {n_unc} 个单元格可能不准确，已用浅黄色标出，建议对照原图核对（可直接复制或导出）"
                    )
                self._hint_banner.setVisible(True)

            if doc.structural_warnings:
                w_msgs = friendly_structural_messages_zh(doc.structural_warnings)
                if w_msgs:
                    info_parts.append("提醒：" + "；".join(w_msgs))

            self._summary_lbl.setText(f"{doc.rows_n} 行 × {doc.cols_n} 列{scope_suffix}")
        else:
            self._summary_lbl.setText("")

        if info_parts:
            self._info_lbl.setText("\n".join(info_parts))
            self._info_banner.setVisible(True)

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
                self._reselect_roi_btn,
                self._restore_full_page_btn,
                self._rerun_btn,
                self._prev_page_btn,
                self._next_page_btn,
                self._page_jump_input,
                self._page_jump_btn,
                self._copy_all_btn,
                self._export_btn,
                self._copy_text_sel_btn,
                self._copy_text_all_btn,
                self._confirm_risk_btn,
                self._err_to_text_btn,
                self._err_roi_btn,
            ):
                btn.setEnabled(False)
                btn.setToolTip("正在等待后台识别任务安全结束并关闭窗口")
            self._next_step_bar.setVisible(False)
            self._table_pane.set_manual_confirmed(False)
            self._table_pane.set_output_enabled(False)
            self._table_pane.setEnabled(False)
            self._text_pane.set_output_enabled(False)
            self._text_pane.setEnabled(False)
            return

        has_src = self._source is not None
        can_trigger_table = self._can_trigger_table_output()
        can_confirm_table = self._can_confirm_current_doc()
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
            self._rerun_btn.setToolTip("取消当前正在进行的识别任务（已有上次有效结果时将自动保留）")
        else:
            self._rerun_btn.setText("重新识别")
            self._rerun_btn.setObjectName("")
            if not has_src:
                self._rerun_btn.setToolTip("请先打开图片或 PDF 文件")
            elif self._last_manual_roi is not None:
                self._rerun_btn.setToolTip("按当前局部框选范围重新识别")
            else:
                self._rerun_btn.setToolTip("对当前页面重新执行识别")
        self._rerun_btn.style().unpolish(self._rerun_btn)
        self._rerun_btn.style().polish(self._rerun_btn)

        can_roi = has_src and not self._is_running
        self._manual_roi_btn.setEnabled(can_roi)
        if not has_src:
            self._manual_roi_btn.setToolTip("请先打开图片或 PDF 文件后再手动框选")
        elif self._is_running:
            self._manual_roi_btn.setToolTip("正在识别中，请等待完成或先点击「取消识别」后再框选")
        else:
            self._manual_roi_btn.setToolTip("仅需提取页面局部内容时，可在左侧原图拖拽框选区域（按 Esc 取消）")

        has_roi = self._last_manual_roi is not None
        self._reselect_roi_btn.setEnabled(can_roi and has_roi)
        self._reselect_roi_btn.setToolTip(
            "在左侧原图上重新拖选需要识别的局部区域" if (can_roi and has_roi) else "正在识别中，请稍候"
        )
        self._restore_full_page_btn.setEnabled(can_roi and has_roi)
        self._restore_full_page_btn.setToolTip(
            "取消局部框选范围，按当前页完整画面重新识别" if (can_roi and has_roi) else "正在识别中，请稍候"
        )

        self._confirm_risk_btn.setEnabled(can_confirm_table)
        self._err_to_text_btn.setEnabled(can_roi)
        self._err_roi_btn.setEnabled(can_roi)
        self._copy_all_btn.setEnabled(can_trigger_table)
        self._export_btn.setEnabled(can_trigger_table)
        if self._is_running:
            self._copy_all_btn.setToolTip("正在识别中，请等待完成后再复制整表")
            self._export_btn.setToolTip("正在识别中，请等待完成后再导出 Excel")
        elif not can_trigger_table:
            self._copy_all_btn.setToolTip("当前没有可复制的有效表格内容")
            self._export_btn.setToolTip("当前没有可导出的有效表格内容")
        elif self._doc is not None and self._doc.is_severely_broken and not self._is_current_doc_confirmed():
            self._copy_all_btn.setToolTip("当前表格存在结构异常，点击将先进行核对确认再复制整表")
            self._export_btn.setToolTip("当前表格存在结构异常，点击将先进行核对确认再导出 Excel")
        else:
            self._copy_all_btn.setToolTip("一键复制整张表格（纯文本制表符格式，可直接粘贴到 WPS / Excel）")
            self._export_btn.setToolTip("导出当前表格为纯文本格式的 Excel（.xlsx，不覆盖已有文件）")

        self._copy_text_sel_btn.setEnabled(can_text_sel)
        if self._is_running:
            self._copy_text_sel_btn.setToolTip("正在提取文字中，请稍候")
        elif self._text_doc is None or len(self._text_pane.current_text()) == 0:
            self._copy_text_sel_btn.setToolTip("当前没有可复制的文字内容")
        elif not self._text_pane.has_selection():
            self._copy_text_sel_btn.setToolTip("请先在右侧文本框中拖选需要复制的文字")
        else:
            self._copy_text_sel_btn.setToolTip("复制右侧编辑框中当前选中的纯文字（快捷键 Ctrl+C）")

        self._copy_text_all_btn.setEnabled(can_text_all)
        if self._is_running:
            self._copy_text_all_btn.setToolTip("正在提取文字中，请稍候")
        elif not can_text_all:
            self._copy_text_all_btn.setToolTip("当前没有可复制的纯文字内容")
        else:
            self._copy_text_all_btn.setToolTip("一键复制当前编辑后的全部纯文字")

        self._sync_page_nav_ui()

        self._table_pane.set_manual_confirmed(self._is_current_doc_confirmed())
        self._table_pane.set_output_enabled(not self._is_running and self._mode == MODE_TABLE and self._doc is not None)
        self._table_pane.setEnabled(not self._is_running)
        self._text_pane.set_output_enabled(not self._is_running and self._mode == MODE_TEXT and self._text_doc is not None)
        self._text_pane.setEnabled(not self._is_running)

    def _show_status(self, msg: str) -> None:
        self._status_lbl.setText(msg)
        self._status_lbl.setToolTip(msg)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closing:
            if self._all_workers():
                event.ignore()
            else:
                self._close_accepted = True
                event.accept()
            return

        self._cancel_pending_page_jump()

        if not self._close_confirmed and self._has_unsaved_edits(scope="all"):
            msg = self._build_unsaved_edits_message(closing=True, scope="all")
            ans = QMessageBox.warning(
                self,
                "未完整保存的修改",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self._sync_page_nav_ui()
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
