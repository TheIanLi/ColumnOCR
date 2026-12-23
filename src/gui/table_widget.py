# SPDX-License-Identifier: MIT
"""右侧类 Excel 可编辑表格组件：一键列复制、选区 Ctrl+C、原地编辑、浅黄低置信度提示与原图单格放大对照。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
from openpyxl.utils import get_column_letter
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QKeyEvent, QKeySequence, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..table.types import InvalidCellContentError, TableDocument
from .theme import bgr_to_qpixmap


@dataclass(frozen=True)
class _CellEditCommand:
    row: int
    col: int
    old_text: str
    new_text: str
    old_uncertain: bool
    new_uncertain: bool
    old_edited: bool
    new_edited: bool


class EditableTablePane(QWidget):
    """右侧主操作区：列快捷复制条 + 类 Excel 可编辑表格 + 底部原图单格对照条。"""

    cellFocused = Signal(object)  # Optional[list[int]] 原图坐标 [x0,y0,x1,y1]
    copyFeedback = Signal(str)  # 复制成功后的轻量状态提示
    documentEdited = Signal()  # 单元格发生人工编辑后通知主窗口刷新提示
    partialCopied = Signal()  # 单列或选区等部分复制（不清除未保存标志）
    fullSaved = Signal()  # 整表复制完成（清除未保存标志）

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._doc: Optional[TableDocument] = None
        self._page_bgr: Optional[np.ndarray] = None
        self._populating = False
        self._output_allowed = True
        self._manual_confirmed = False
        self._output_confirm_handler: Optional[Callable[[str, bool], bool]] = None
        self._uncertain_cursor = -1
        self._col_buttons: list[QPushButton] = []
        self._undo_stack: list[_CellEditCommand] = []
        self._redo_stack: list[_CellEditCommand] = []

        self._build_ui()
        self._refresh_output_controls()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # 1. 顶部紧凑列复制控制区（操作行 + 独立全宽横向滚动列按钮条，宽表与小屏绝不挤压）
        bar = QWidget()
        bl = QVBoxLayout(bar)
        bl.setContentsMargins(2, 0, 2, 0)
        bl.setSpacing(4)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)

        lbl_quick = QLabel("一键复制列")
        lbl_quick.setStyleSheet("color: #475569; font-size: 12px; font-weight: 600;")
        lbl_quick.setToolTip("可点击下方列按钮，或直接点击表格顶部列头快捷复制整列")
        action_row.addWidget(lbl_quick)

        action_row.addStretch(1)

        self._skip_header_on_col_copy = QCheckBox("仅复制数据")
        self._skip_header_on_col_copy.setChecked(False)
        self._skip_header_on_col_copy.setVisible(False)
        self._skip_header_on_col_copy.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._skip_header_on_col_copy.setToolTip("勾选后点击一键复制列或列头时自动跳过上方表头行，绝不删除表格内容")
        self._skip_header_on_col_copy.toggled.connect(lambda _checked=False: self._sync_column_copy_metadata())
        action_row.addWidget(self._skip_header_on_col_copy)

        self._copy_sel_btn = QPushButton("复制选区")
        self._copy_sel_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._copy_sel_btn.setToolTip("复制当前鼠标选中的单元格区域（快捷键 Ctrl+C）")
        self._copy_sel_btn.clicked.connect(lambda _checked=False: self.copy_selection(interactive=True))
        action_row.addWidget(self._copy_sel_btn)
        bl.addLayout(action_row)

        self._col_scroll = QScrollArea()
        self._col_scroll.setWidgetResizable(True)
        self._col_scroll.setFixedHeight(38)
        self._col_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._col_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._col_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._col_scroll.setStyleSheet(
            "QScrollBar:horizontal { height: 7px; background: #F1F5F9; border-radius: 3px; }"
            "QScrollBar::handle:horizontal { background: #CBD5E1; border-radius: 3px; min-width: 24px; }"
            "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }"
        )
        self._col_container = QWidget()
        self._col_layout = QHBoxLayout(self._col_container)
        self._col_layout.setContentsMargins(0, 2, 0, 2)
        self._col_layout.setSpacing(6)
        self._col_layout.addStretch(1)
        self._col_scroll.setWidget(self._col_container)
        self._col_scroll.viewport().installEventFilter(self)
        bl.addWidget(self._col_scroll)

        root.addWidget(bar)

        # 2. 主表格（类 Excel 可编辑；宽表横向平滑滚动不挤压；列头支持快捷复制）
        self._default_edit_triggers = (
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        self._table = QTableWidget(0, 0)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ContiguousSelection)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self._table.setEditTriggers(self._default_edit_triggers)
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._show_context_menu)
        self._table.itemChanged.connect(self._on_item_changed)
        self._table.currentCellChanged.connect(self._on_current_cell_changed)
        self._table.installEventFilter(self)

        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hh.setStretchLastSection(False)
        hh.setMinimumSectionSize(76)
        hh.setSectionsClickable(True)
        hh.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        hh.sectionClicked.connect(self._on_header_section_clicked)
        root.addWidget(self._table, 1)

        # 3. 底部紧凑原图单格放大对照条
        self._crop_strip = QFrame()
        self._crop_strip.setObjectName("CropStrip")
        self._crop_strip.setFixedHeight(64)
        cl = QHBoxLayout(self._crop_strip)
        cl.setContentsMargins(10, 6, 10, 6)
        cl.setSpacing(10)

        self._cell_info_lbl = QLabel("点击任意单元格可查看原图局部放大，双击即可直接修改")
        self._cell_info_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._cell_info_lbl.setStyleSheet("color: #475569; font-size: 12px; background: transparent;")
        cl.addWidget(self._cell_info_lbl, 1)

        self._crop_img_lbl = QLabel("")
        self._crop_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._crop_img_lbl.setMinimumWidth(120)
        self._crop_img_lbl.setMaximumHeight(50)
        self._crop_img_lbl.setStyleSheet("background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 4px;")
        cl.addWidget(self._crop_img_lbl, 1)

        self._reset_cell_btn = QPushButton("恢复原值")
        self._reset_cell_btn.setVisible(False)
        self._reset_cell_btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._reset_cell_btn.setToolTip("恢复当前选中单元格的原始识别内容（恢复后可按 Ctrl+Z 撤销）")
        self._reset_cell_btn.clicked.connect(lambda _checked=False: self._reset_current_cell())
        cl.addWidget(self._reset_cell_btn)

        root.addWidget(self._crop_strip)

    @property
    def table(self) -> QTableWidget:
        return self._table

    @property
    def document(self) -> Optional[TableDocument]:
        return self._doc

    def set_output_confirm_handler(self, handler: Optional[Callable[[str, bool], bool]]) -> None:
        """注入主窗口统一输出门禁（处理严重结构异常的人工核对确认）。"""
        self._output_confirm_handler = handler

    def set_manual_confirmed(self, confirmed: bool) -> None:
        self._manual_confirmed = bool(confirmed)
        self._refresh_output_controls()

    def can_trigger_output(self) -> bool:
        """当前是否存在可触发复制/导出的有效表格（未核对异常表仍允许点击以弹出确认框）。"""
        return (
            self._output_allowed
            and self._doc is not None
            and self._doc.has_usable_table
        )

    def can_output(self) -> bool:
        """当前是否无需再次弹窗确认即可直接输出（非严重异常或已完成人工核对）。"""
        return (
            self.can_trigger_output()
            and self._doc is not None
            and (not self._doc.is_severely_broken or self._manual_confirmed)
        )

    def can_undo(self) -> bool:
        return self.isEnabled() and self._output_allowed and self._doc is not None and bool(self._undo_stack)

    def can_redo(self) -> bool:
        return self.isEnabled() and self._output_allowed and self._doc is not None and bool(self._redo_stack)

    def clear_undo_stack(self) -> None:
        self._undo_stack.clear()
        self._redo_stack.clear()

    def set_output_enabled(self, enabled: bool) -> None:
        self._output_allowed = bool(enabled)
        self._refresh_output_controls()

    def _disabled_output_reason(self) -> str:
        if not self._output_allowed:
            return "正在识别或处理中，请稍候完成后再复制"
        if self._doc is None or not self._doc.has_usable_table:
            return "当前没有可复制的有效表格内容"
        return ""

    def _refresh_output_controls(self) -> None:
        can_trigger = self.can_trigger_output()
        disabled_reason = self._disabled_output_reason()
        for btn in self._col_buttons:
            btn.setEnabled(can_trigger)
        self._copy_sel_btn.setEnabled(can_trigger)
        self._skip_header_on_col_copy.setEnabled(can_trigger)
        hh = self._table.horizontalHeader()
        hh.setSectionsClickable(can_trigger)
        if can_trigger:
            hh.setCursor(Qt.CursorShape.PointingHandCursor)
            hh.setToolTip("")
            if self._doc is not None and self._doc.is_severely_broken and not self._manual_confirmed:
                self._copy_sel_btn.setToolTip("当前表格存在结构异常，点击将先进行核对确认再复制选中区域（快捷键 Ctrl+C）")
            else:
                self._copy_sel_btn.setToolTip("复制当前鼠标选中的单元格区域（快捷键 Ctrl+C）")
        else:
            hh.unsetCursor()
            hh.setToolTip(disabled_reason or "当前不可点击列头复制")
            self._copy_sel_btn.setToolTip(disabled_reason or "当前不可复制选区")
        can_edit = (
            self._output_allowed
            and self._doc is not None
            and self._doc.rows_n > 0
            and self._doc.cols_n > 0
        )
        self._table.setEditTriggers(
            self._default_edit_triggers if can_edit else QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._update_column_copy_tooltips()

    def sync_active_cell_focus(self) -> None:
        """切回表格模式时重新同步当前选中单元格的原图高亮与单格放大对照。"""
        if self._doc is None:
            self.cellFocused.emit(None)
            return
        r, c = self._table.currentRow(), self._table.currentColumn()
        if 0 <= r < self._doc.rows_n and 0 <= c < self._doc.cols_n:
            self._update_cell_preview(r, c)
        else:
            self.cellFocused.emit(None)

    def _guard_output_allowed(self, action_label: str, *, interactive: bool) -> bool:
        if not self.can_trigger_output():
            if self._doc is not None and not self._doc.has_usable_table:
                self.copyFeedback.emit("当前没有可复制的有效表格内容")
            return False
        assert self._doc is not None
        if not self._doc.is_severely_broken or self._manual_confirmed:
            return True
        if self._output_confirm_handler is not None:
            return bool(self._output_confirm_handler(action_label, interactive))
        if not interactive:
            return False
        self.copyFeedback.emit("当前表格结构存在明显异常，请先人工核对确认后再复制或导出")
        return False

    def clear_table(self) -> None:
        self._doc = None
        self._page_bgr = None
        self._uncertain_cursor = -1
        self._manual_confirmed = False
        self.clear_undo_stack()
        self._populating = True
        self._table.clearSpans()
        self._table.setRowCount(0)
        self._table.setColumnCount(0)
        self._populating = False
        self._rebuild_column_buttons()
        self._skip_header_on_col_copy.blockSignals(True)
        self._skip_header_on_col_copy.setChecked(False)
        self._skip_header_on_col_copy.blockSignals(False)
        self._skip_header_on_col_copy.setVisible(False)
        self._refresh_output_controls()
        self._crop_img_lbl.clear()
        self._cell_info_lbl.setText("点击任意单元格可查看原图局部放大，双击即可直接修改")
        self._reset_cell_btn.setVisible(False)

    def load_document(self, doc: TableDocument, page_bgr: Optional[np.ndarray]) -> None:
        self._doc = doc
        self._page_bgr = page_bgr
        self._uncertain_cursor = -1
        self._manual_confirmed = False
        self.clear_undo_stack()
        self._skip_header_on_col_copy.blockSignals(True)
        self._skip_header_on_col_copy.setChecked(False)
        self._skip_header_on_col_copy.blockSignals(False)

        self._populating = True
        self._table.clearSpans()
        self._table.setRowCount(doc.rows_n)
        self._table.setColumnCount(doc.cols_n)

        col_headers = [f"{get_column_letter(c + 1)} 列" for c in range(doc.cols_n)]
        self._table.setHorizontalHeaderLabels(col_headers)
        self._table.setVerticalHeaderLabels([str(r + 1) for r in range(doc.rows_n)])

        uncertain_map = {(c.r0, c.c0): c for c in doc.uncertain_cells}
        yellow_bg = QBrush(QColor("#FEF9C3"))
        header_bg = QBrush(QColor("#F8FAFC"))

        for r in range(doc.rows_n):
            for c in range(doc.cols_n):
                item = QTableWidgetItem(doc.grid[r][c])
                if (r, c) in uncertain_map:
                    item.setBackground(yellow_bg)
                    item.setToolTip("识别把握偏低，建议对照原图核对（双击可直接修改）")
                elif r == 0:
                    item.setBackground(header_bg)
                self._table.setItem(r, c, item)

        for r0, c0, r1, c1 in doc.merges:
            if 0 <= r0 <= r1 < doc.rows_n and 0 <= c0 <= c1 < doc.cols_n:
                self._table.setSpan(r0, c0, r1 - r0 + 1, c1 - c0 + 1)

        self._table.resizeColumnsToContents()
        for c in range(doc.cols_n):
            w = self._table.columnWidth(c)
            self._table.setColumnWidth(c, max(82, min(w + 18, 260)))

        self._populating = False
        self._rebuild_column_buttons()
        self._sync_column_copy_metadata(adjust_widths=True)

        self._refresh_output_controls()
        self._crop_img_lbl.clear()
        self._reset_cell_btn.setVisible(False)
        self._cell_info_lbl.setText(
            f"已载入 {doc.rows_n} 行 × {doc.cols_n} 列 · 点列头或上方按钮可一键复制整列，点击单元格可原图对照"
        )

    def _detected_header_row(self) -> Optional[int]:
        """返回检测到的列头行索引；未检测到表头时返回 None（此时一律使用列号）。"""
        if self._doc is None or self._doc.rows_n <= 1:
            return None
        likely_start = self._doc.detect_likely_data_start_row()
        if likely_start <= 0:
            return None
        hdr_row = likely_start - 1
        return hdr_row if 0 <= hdr_row < self._doc.rows_n else None

    def _is_banner_merge_cell(self, row: int, col: int) -> bool:
        if self._doc is None:
            return False
        min_span = max(2, self._doc.cols_n - 1)
        for r0, c0, r1, c1 in self._doc.merges:
            if r0 <= row <= r1 and c0 <= col <= c1 and (c1 - c0 + 1) >= min_span:
                return True
        return False

    def _column_header_hint(self, col_idx: int) -> tuple[str, str]:
        """返回指定列的 (短表头名, 完整表头名)；无表头或该列为空/通栏标题时返回 ("", "")。"""
        if self._doc is None or col_idx < 0 or col_idx >= self._doc.cols_n:
            return "", ""
        hdr_row = self._detected_header_row()
        if hdr_row is None:
            return "", ""
        if self._is_banner_merge_cell(hdr_row, col_idx):
            return "", ""
        full = self._doc.grid[hdr_row][col_idx].strip()
        if not full:
            return "", ""
        short = full if len(full) <= 6 else f"{full[:6]}…"
        return short, full

    def _effective_col_copy_scope(
        self, *, skip_header: Optional[bool] = None
    ) -> tuple[int, int, int, int]:
        """返回 (start_row, actual_rows, skipped_rows, likely_start)。"""
        if self._doc is None or self._doc.rows_n <= 0:
            return 0, 0, 0, 0
        likely_start = self._doc.detect_likely_data_start_row()
        use_skip = self._skip_header_on_col_copy.isChecked() if skip_header is None else bool(skip_header)
        start_row = likely_start if (use_skip and likely_start > 0) else 0
        actual_rows = max(0, self._doc.rows_n - start_row)
        return start_row, actual_rows, start_row, likely_start

    def _column_scope_summary(self) -> str:
        if self._doc is None or self._doc.rows_n <= 0:
            return ""
        start_row, actual_rows, skipped, likely_start = self._effective_col_copy_scope()
        if skipped > 0:
            return f"跳过前 {skipped} 行表头，复制第 {start_row + 1}–{self._doc.rows_n} 行（共 {actual_rows} 行）"
        if likely_start > 0:
            return f"含表头，复制第 1–{self._doc.rows_n} 行（共 {actual_rows} 行）"
        return f"复制第 1–{self._doc.rows_n} 行（共 {actual_rows} 行）"

    def _rebuild_column_buttons(self) -> None:
        for btn in self._col_buttons:
            btn.deleteLater()
        self._col_buttons.clear()
        while self._col_layout.count() > 0:
            item = self._col_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if self._doc is None or self._doc.cols_n <= 0:
            self._col_layout.addStretch(1)
            return

        for c in range(self._doc.cols_n):
            letter = get_column_letter(c + 1)
            btn = QPushButton(f"复制 {letter}列")
            btn.setObjectName("ColCopyBtn")
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
            btn.clicked.connect(lambda _checked=False, col=c: self.copy_column(col, interactive=True))
            self._col_layout.addWidget(btn)
            self._col_buttons.append(btn)
        self._col_layout.addStretch(1)

    def _update_column_copy_tooltips(self) -> None:
        if self._doc is None or self._doc.cols_n <= 0:
            return
        can_trigger = self.can_trigger_output()
        disabled_reason = self._disabled_output_reason()
        needs_confirm = bool(can_trigger and self._doc.is_severely_broken and not self._manual_confirmed)
        scope_summary = self._column_scope_summary()

        likely_start = self._doc.detect_likely_data_start_row()
        if likely_start > 0:
            data_rows = max(0, self._doc.rows_n - likely_start)
            if not can_trigger:
                self._skip_header_on_col_copy.setToolTip(disabled_reason or "当前不可设置列复制选项")
            else:
                self._skip_header_on_col_copy.setToolTip(
                    f"未勾选：复制整列全部 {self._doc.rows_n} 行；"
                    f"勾选：跳过前 {likely_start} 行表头，仅复制第 {likely_start + 1}–{self._doc.rows_n} 行（共 {data_rows} 行），绝不删除表格内容"
                )

        for c in range(self._doc.cols_n):
            letter = get_column_letter(c + 1)
            _short, full = self._column_header_hint(c)
            name_part = f"（{full}）" if full else ""
            if not can_trigger:
                btn_tip = disabled_reason or f"当前不可复制 {letter} 列"
                hdr_tip = btn_tip
            elif needs_confirm:
                btn_tip = f"复制 {letter} 列{name_part} · {scope_summary}（当前表格存在结构异常，点击将先进行核对确认）"
                hdr_tip = f"点击列头快速复制 {letter} 列{name_part} · {scope_summary}（当前表格存在结构异常，点击将先进行核对确认）"
            else:
                btn_tip = f"复制 {letter} 列{name_part} · {scope_summary}"
                hdr_tip = f"点击列头快速复制 {letter} 列{name_part} · {scope_summary}"

            if c < len(self._col_buttons):
                self._col_buttons[c].setToolTip(btn_tip)
            hdr_item = self._table.horizontalHeaderItem(c)
            if hdr_item is not None:
                hdr_item.setToolTip(hdr_tip)

    def _sync_column_copy_metadata(self, *, adjust_widths: bool = False) -> None:
        """同步表头跳过选项、一键复制列按钮文案、列头文案及提示（表头编辑/撤销/重做后实时更新）。"""
        if self._doc is None or self._doc.cols_n <= 0:
            self._skip_header_on_col_copy.blockSignals(True)
            self._skip_header_on_col_copy.setChecked(False)
            self._skip_header_on_col_copy.blockSignals(False)
            self._skip_header_on_col_copy.setVisible(False)
            return

        likely_start = self._doc.detect_likely_data_start_row()
        if likely_start > 0:
            data_rows = max(0, self._doc.rows_n - likely_start)
            self._skip_header_on_col_copy.setText(
                f"仅复制数据（跳过前 {likely_start} 行表头，复制 {data_rows} 行）"
            )
            self._skip_header_on_col_copy.setVisible(True)
        else:
            self._skip_header_on_col_copy.blockSignals(True)
            self._skip_header_on_col_copy.setChecked(False)
            self._skip_header_on_col_copy.blockSignals(False)
            self._skip_header_on_col_copy.setVisible(False)

        fm = self._table.horizontalHeader().fontMetrics()
        for c in range(self._doc.cols_n):
            letter = get_column_letter(c + 1)
            short_hint, _full_hint = self._column_header_hint(c)
            btn_text = f"复制 {letter}列·{short_hint}" if short_hint else f"复制 {letter}列"
            hdr_text = f"{letter}列·{short_hint}" if short_hint else f"{letter} 列"

            if c < len(self._col_buttons):
                self._col_buttons[c].setText(btn_text)

            hdr_item = self._table.horizontalHeaderItem(c)
            if hdr_item is None:
                hdr_item = QTableWidgetItem(hdr_text)
                self._table.setHorizontalHeaderItem(c, hdr_item)
            else:
                hdr_item.setText(hdr_text)

            if adjust_widths:
                hdr_need = fm.horizontalAdvance(hdr_text) + 24
                cur_w = self._table.columnWidth(c)
                self._table.setColumnWidth(c, max(cur_w, min(max(82, hdr_need), 260)))

        self._update_column_copy_tooltips()

    def _on_header_section_clicked(self, col_idx: int) -> None:
        self.copy_column_from_header(col_idx, interactive=True)

    def copy_column_from_header(self, col_idx: int, *, interactive: bool = True) -> bool:
        """点击表格列头快捷复制整列（与一键复制列共享统一安全门禁与表头跳过规则）。"""
        return self.copy_column(col_idx, interactive=interactive)

    def jump_to_next_uncertain(self) -> bool:
        """跳到下一个浅黄色待核对单元格并联动左侧原图定位。"""
        if self._doc is None:
            return False
        ulist = self._doc.uncertain_cells
        if not ulist:
            return False
        self._uncertain_cursor = (self._uncertain_cursor + 1) % len(ulist)
        target = ulist[self._uncertain_cursor]
        self._table.setCurrentCell(target.r0, target.c0)
        self._table.scrollToItem(
            self._table.item(target.r0, target.c0),
            QAbstractItemView.ScrollHint.PositionAtCenter,
        )
        return True

    def _confirm_formula_risk_if_needed(
        self, formulas: list[tuple[int, int, str]], interactive: bool
    ) -> bool:
        if not formulas or not interactive:
            return True
        sample = "、".join(f"第{r + 1}行{get_column_letter(c + 1)}列({v[:12]})" for r, c, v in formulas[:3])
        ans = QMessageBox.warning(
            self,
            "粘贴公式前缀风险提示",
            f"检测到 {len(formulas)} 处以 = / + / - / @ 开头的内容（例如：{sample}）。\n\n"
            "直接粘贴到 Excel / WPS 时可能被识别为公式。本软件不会擅自修改原文，"
            "建议先将目标列设为「文本」格式，或改用「导出 Excel」。\n\n"
            "是否仍按原文复制到剪贴板？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _write_clipboard_text(self, text: str) -> bool:
        try:
            cb = QApplication.clipboard()
            if cb is None:
                return False
            cb.setText(text)
            return True
        except Exception:
            return False

    def copy_column(
        self, col_idx: int, *, skip_header: Optional[bool] = None, interactive: bool = True
    ) -> bool:
        """一键竖向复制指定列到剪贴板（以编辑后的当前表格内容为准，不清除未保存标志）。"""
        if not self.can_trigger_output():
            return False
        assert self._doc is not None
        if col_idx < 0 or col_idx >= self._doc.cols_n:
            return False
        letter = get_column_letter(col_idx + 1)
        if not self._guard_output_allowed(f"复制 {letter} 列", interactive=interactive):
            return False
        start_row, _actual_rows, skipped, likely_start = self._effective_col_copy_scope(skip_header=skip_header)
        payload, line_count, formulas = self._doc.format_column_text(col_idx, start_row=start_row)
        if not self._confirm_formula_risk_if_needed(formulas, interactive=interactive):
            return False
        if not self._write_clipboard_text(payload):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        if skipped > 0:
            scope = f"（已跳过前 {skipped} 行表头，第 {start_row + 1}–{self._doc.rows_n} 行）"
        elif likely_start > 0:
            scope = f"（含表头，第 1–{self._doc.rows_n} 行）"
        else:
            scope = f"（第 1–{self._doc.rows_n} 行）"
        suffix = "（仅复制单列，仍保留未完整保存提醒）" if self._doc.has_unsaved_edits() else ""
        if self._doc.has_unsaved_edits():
            self.partialCopied.emit()
        self.copyFeedback.emit(
            f"已复制 {letter} 列共 {line_count} 行{scope}，可直接 Ctrl+V 粘贴到 WPS / Excel{suffix}"
        )
        return True

    def copy_selection(self, *, interactive: bool = True) -> bool:
        """复制当前选中的任意连续单元格区域（Ctrl+C，不清除未保存标志）。"""
        if not self.can_trigger_output():
            return False
        assert self._doc is not None
        ranges = self._table.selectedRanges()
        if not ranges:
            r, c = self._table.currentRow(), self._table.currentColumn()
            if r < 0 or c < 0:
                if interactive:
                    self.copyFeedback.emit("请先在表格中选中需要复制的单元格")
                return False
            r0 = r1 = r
            c0 = c1 = c
        else:
            sel = ranges[0]
            r0, r1 = sel.topRow(), sel.bottomRow()
            c0, c1 = sel.leftColumn(), sel.rightColumn()

        if not self._guard_output_allowed("复制选中区域", interactive=interactive):
            return False

        payload, rn, cn, formulas = self._doc.format_range_tsv(r0, c0, r1, c1)
        if not self._confirm_formula_risk_if_needed(formulas, interactive=interactive):
            return False
        if not self._write_clipboard_text(payload):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        suffix = "（仅复制选区，仍保留未完整保存提醒）" if self._doc.has_unsaved_edits() else ""
        if self._doc.has_unsaved_edits():
            self.partialCopied.emit()
        self.copyFeedback.emit(
            f"已复制选中区域（{rn} 行 × {cn} 列），可直接 Ctrl+V 粘贴到 WPS / Excel{suffix}"
        )
        return True

    def copy_whole_table(self, *, interactive: bool = True) -> bool:
        """一键复制整张表格（TSV + CRLF，保留全部空白格与当前编辑内容）。"""
        if not self._guard_output_allowed("复制整张表格", interactive=interactive):
            return False
        assert self._doc is not None
        payload, rn, cn, formulas = self._doc.format_range_tsv(0, 0, self._doc.rows_n - 1, self._doc.cols_n - 1)
        if not self._confirm_formula_risk_if_needed(formulas, interactive=interactive):
            return False
        if not self._write_clipboard_text(payload):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        self._doc.mark_saved()
        self.fullSaved.emit()
        self.copyFeedback.emit(f"已复制整张表格（{rn} 行 × {cn} 列），可直接 Ctrl+V 粘贴到 WPS / Excel")
        return True

    @staticmethod
    def _is_undo_key(ke: QKeyEvent) -> bool:
        mods = ke.modifiers()
        if ke.matches(QKeySequence.StandardKey.Undo):
            return True
        return ke.key() == Qt.Key.Key_Z and mods == Qt.KeyboardModifier.ControlModifier

    @staticmethod
    def _is_redo_key(ke: QKeyEvent) -> bool:
        mods = ke.modifiers()
        if ke.matches(QKeySequence.StandardKey.Redo):
            return True
        if ke.key() == Qt.Key.Key_Y and mods == Qt.KeyboardModifier.ControlModifier:
            return True
        return ke.key() == Qt.Key.Key_Z and mods == (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        )

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Wheel and obj is self._col_scroll.viewport():
            we: QWheelEvent = event
            delta = we.angleDelta().y() or we.angleDelta().x()
            if delta != 0:
                hbar = self._col_scroll.horizontalScrollBar()
                if hbar.maximum() > hbar.minimum():
                    hbar.setValue(hbar.value() - delta)
                    return True
        if event.type() == QEvent.Type.KeyPress and obj is getattr(self, "_table", None):
            ke: QKeyEvent = event
            if self._table.state() == QAbstractItemView.State.EditingState or isinstance(
                QApplication.focusWidget(), QLineEdit
            ):
                return super().eventFilter(obj, event)
            if ke.matches(QKeySequence.StandardKey.Copy):
                self.copy_selection(interactive=True)
                return True
            if self._is_undo_key(ke):
                self.undo()
                return True
            if self._is_redo_key(ke):
                self.redo()
                return True
        return super().eventFilter(obj, event)

    def _apply_item_visual(self, r: int, c: int) -> None:
        if self._doc is None:
            return
        item = self._table.item(r, c)
        if item is None:
            return
        cell = self._doc.get_cell(r, c)
        is_uncertain = bool(
            cell is not None and cell.r0 == r and cell.c0 == c and cell.uncertain and not cell.edited
        )
        self._populating = True
        if is_uncertain:
            item.setBackground(QBrush(QColor("#FEF9C3")))
            item.setToolTip("识别把握偏低，建议对照原图核对（双击可直接修改）")
        elif r == 0:
            item.setBackground(QBrush(QColor("#F8FAFC")))
            item.setToolTip("")
        else:
            item.setBackground(QBrush(QColor("#FFFFFF")))
            item.setToolTip("")
        self._populating = False

    def _push_undo(self, cmd: _CellEditCommand) -> None:
        self._undo_stack.append(cmd)
        self._redo_stack.clear()

    def undo(self) -> bool:
        """撤销最近一次单元格编辑或单格恢复，并同步疑点标记与未保存脏态。"""
        if not self.can_undo():
            return False
        assert self._doc is not None
        cmd = self._undo_stack.pop()
        self._redo_stack.append(cmd)
        self._doc.restore_cell_state(
            cmd.row,
            cmd.col,
            cmd.old_text,
            uncertain=cmd.old_uncertain,
            edited=cmd.old_edited,
        )
        self._populating = True
        item = self._table.item(cmd.row, cmd.col)
        if item is not None:
            item.setText(cmd.old_text)
        self._populating = False
        self._apply_item_visual(cmd.row, cmd.col)
        self._table.setCurrentCell(cmd.row, cmd.col)
        self._update_cell_preview(cmd.row, cmd.col)
        self._sync_column_copy_metadata()
        self._refresh_output_controls()
        self.documentEdited.emit()
        self.copyFeedback.emit(f"已撤销第 {cmd.row + 1} 行 {get_column_letter(cmd.col + 1)} 列修改")
        return True

    def redo(self) -> bool:
        """重做最近一次被撤销的单元格编辑或单格恢复，并同步疑点标记与未保存脏态。"""
        if not self.can_redo():
            return False
        assert self._doc is not None
        cmd = self._redo_stack.pop()
        self._undo_stack.append(cmd)
        self._doc.restore_cell_state(
            cmd.row,
            cmd.col,
            cmd.new_text,
            uncertain=cmd.new_uncertain,
            edited=cmd.new_edited,
        )
        self._populating = True
        item = self._table.item(cmd.row, cmd.col)
        if item is not None:
            item.setText(cmd.new_text)
        self._populating = False
        self._apply_item_visual(cmd.row, cmd.col)
        self._table.setCurrentCell(cmd.row, cmd.col)
        self._update_cell_preview(cmd.row, cmd.col)
        self._sync_column_copy_metadata()
        self._refresh_output_controls()
        self.documentEdited.emit()
        self.copyFeedback.emit(f"已重做第 {cmd.row + 1} 行 {get_column_letter(cmd.col + 1)} 列修改")
        return True

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating or self._doc is None:
            return
        r, c = item.row(), item.column()
        new_text = item.text()
        old_text = self._doc.grid[r][c]
        if new_text == old_text:
            return
        cell = self._doc.get_cell(r, c)
        is_anchor = cell is not None and cell.r0 == r and cell.c0 == c
        old_uncertain = bool(cell.uncertain) if is_anchor else False
        old_edited = bool(cell.edited) if is_anchor else False
        try:
            self._doc.edit_cell(r, c, new_text)
        except InvalidCellContentError as exc:
            self._populating = True
            item.setText(old_text)
            self._populating = False
            QMessageBox.warning(self, "输入内容不支持换行或制表符", str(exc))
            return

        new_uncertain = bool(cell.uncertain) if is_anchor else False
        new_edited = bool(cell.edited) if is_anchor else False
        self._push_undo(
            _CellEditCommand(
                row=r,
                col=c,
                old_text=old_text,
                new_text=new_text,
                old_uncertain=old_uncertain,
                new_uncertain=new_uncertain,
                old_edited=old_edited,
                new_edited=new_edited,
            )
        )
        self._apply_item_visual(r, c)
        self._update_cell_preview(r, c)
        self._sync_column_copy_metadata()
        self._refresh_output_controls()
        self.documentEdited.emit()

    def _on_current_cell_changed(self, row: int, col: int, _prev_r: int, _prev_c: int) -> None:
        self._update_cell_preview(row, col)

    def _update_cell_preview(self, row: int, col: int) -> None:
        if self._doc is None or row < 0 or col < 0:
            self.cellFocused.emit(None)
            self._reset_cell_btn.setVisible(False)
            return

        cell = self._doc.get_cell(row, col)
        bbox = cell.bbox if cell is not None else None
        self.cellFocused.emit(bbox)

        letter = get_column_letter(col + 1)
        is_edited = self._doc.grid[row][col] != self._doc.original_grid[row][col]
        self._reset_cell_btn.setVisible(is_edited)

        extra = ""
        if cell is not None and cell.uncertain and not cell.edited:
            extra = "（识别把握偏低，建议核对）"
        elif is_edited:
            extra = "（已手动修改）"
        self._cell_info_lbl.setText(f"第 {row + 1} 行 · {letter} 列{extra}")

        if self._page_bgr is not None and bbox is not None and len(bbox) == 4:
            h, w = self._page_bgr.shape[:2]
            x0, y0, x1, y1 = bbox
            cx0, cy0 = max(0, x0 - 12), max(0, y0 - 8)
            cx1, cy1 = min(w, x1 + 12), min(h, y1 + 8)
            if cx1 > cx0 and cy1 > cy0:
                pm = bgr_to_qpixmap(self._page_bgr[cy0:cy1, cx0:cx1])
                scaled = pm.scaled(
                    max(180, self._crop_img_lbl.width() - 8),
                    46,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self._crop_img_lbl.setPixmap(scaled)
                return
        self._crop_img_lbl.clear()

    def _reset_current_cell(self) -> None:
        if self._doc is None:
            return
        r, c = self._table.currentRow(), self._table.currentColumn()
        if r < 0 or c < 0:
            return
        old_text = self._doc.grid[r][c]
        orig_text = self._doc.original_grid[r][c]
        if old_text == orig_text:
            return
        cell = self._doc.get_cell(r, c)
        is_anchor = cell is not None and cell.r0 == r and cell.c0 == c
        old_uncertain = bool(cell.uncertain) if is_anchor else False
        old_edited = bool(cell.edited) if is_anchor else False
        orig = self._doc.reset_cell(r, c)
        new_uncertain = bool(cell.uncertain) if is_anchor else False
        new_edited = bool(cell.edited) if is_anchor else False
        self._push_undo(
            _CellEditCommand(
                row=r,
                col=c,
                old_text=old_text,
                new_text=orig,
                old_uncertain=old_uncertain,
                new_uncertain=new_uncertain,
                old_edited=old_edited,
                new_edited=new_edited,
            )
        )
        self._populating = True
        item = self._table.item(r, c)
        if item is not None:
            item.setText(orig)
        self._populating = False
        self._apply_item_visual(r, c)
        self._update_cell_preview(r, c)
        self._sync_column_copy_metadata()
        self._refresh_output_controls()
        self.documentEdited.emit()

    def _build_context_menu(self) -> tuple[QMenu, dict[str, object]]:
        assert self._doc is not None
        can_trigger = self.can_trigger_output()
        menu = QMenu(self)
        act_copy_sel = menu.addAction("复制选中区域 (Ctrl+C)")
        act_copy_sel.setEnabled(can_trigger)
        col = self._table.currentColumn()
        act_copy_col = None
        if col >= 0:
            letter = get_column_letter(col + 1)
            _sr, actual_rows, skipped, _ls = self._effective_col_copy_scope()
            if skipped > 0:
                col_label = f"复制当前列数据 ({letter} 列，跳过前 {skipped} 行，共 {actual_rows} 行)"
            else:
                col_label = f"复制当前整列 ({letter} 列，共 {actual_rows} 行)"
            act_copy_col = menu.addAction(col_label)
            act_copy_col.setEnabled(can_trigger)
        act_copy_all = menu.addAction("复制整张表格")
        act_copy_all.setEnabled(can_trigger)
        menu.addSeparator()
        act_undo = menu.addAction("撤销修改 (Ctrl+Z)")
        act_undo.setEnabled(self.can_undo())
        act_redo = menu.addAction("重做修改 (Ctrl+Y)")
        act_redo.setEnabled(self.can_redo())
        r, c = self._table.currentRow(), self._table.currentColumn()
        act_reset = None
        if r >= 0 and c >= 0 and self._doc.grid[r][c] != self._doc.original_grid[r][c]:
            menu.addSeparator()
            act_reset = menu.addAction("恢复该单元格原始识别值")
        return menu, {
            "copy_sel": act_copy_sel,
            "copy_col": act_copy_col,
            "copy_all": act_copy_all,
            "undo": act_undo,
            "redo": act_redo,
            "reset": act_reset,
            "col": col,
        }

    def _show_context_menu(self, pos) -> None:
        if self._doc is None:
            return
        menu, actions = self._build_context_menu()
        chosen = menu.exec(self._table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == actions["copy_sel"]:
            self.copy_selection(interactive=True)
        elif actions["copy_col"] is not None and chosen == actions["copy_col"]:
            self.copy_column(int(actions["col"]), interactive=True)
        elif chosen == actions["copy_all"]:
            self.copy_whole_table(interactive=True)
        elif chosen == actions["undo"]:
            self.undo()
        elif chosen == actions["redo"]:
            self.redo()
        elif actions["reset"] is not None and chosen == actions["reset"]:
            self._reset_current_cell()
