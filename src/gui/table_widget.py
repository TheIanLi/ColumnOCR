# SPDX-License-Identifier: MIT
"""右侧类 Excel 可编辑表格组件：一键列复制、选区 Ctrl+C、原地编辑、浅黄低置信度提示与原图单格放大对照。"""

from __future__ import annotations

from typing import Optional

import numpy as np
from openpyxl.utils import get_column_letter
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..table.types import InvalidCellContentError, TableDocument
from .theme import bgr_to_qpixmap


class EditableTablePane(QWidget):
    """右侧主操作区：列快捷复制条 + 类 Excel 可编辑表格 + 底部原图单格对照条。"""

    cellFocused = Signal(object)  # Optional[list[int]] 原图坐标 [x0,y0,x1,y1]
    copyFeedback = Signal(str)  # 复制成功后的轻量状态提示
    documentEdited = Signal()  # 单元格发生人工编辑后通知主窗口刷新提示

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._doc: Optional[TableDocument] = None
        self._page_bgr: Optional[np.ndarray] = None
        self._populating = False
        self._output_allowed = True
        self._uncertain_cursor = -1
        self._col_buttons: list[QPushButton] = []

        self._build_ui()
        self._refresh_output_controls()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # 1. 顶部紧凑列复制栏（横向可滚动，零拥挤）
        bar = QWidget()
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(2, 0, 2, 0)
        bl.setSpacing(8)

        lbl_quick = QLabel("一键复制列：")
        lbl_quick.setStyleSheet("color: #475569; font-size: 12px; font-weight: 600;")
        bl.addWidget(lbl_quick)

        self._col_scroll = QScrollArea()
        self._col_scroll.setWidgetResizable(True)
        self._col_scroll.setFixedHeight(42)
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
        bl.addWidget(self._col_scroll, 1)

        self._skip_header_on_col_copy = QCheckBox("仅复制数据")
        self._skip_header_on_col_copy.setChecked(False)
        self._skip_header_on_col_copy.setVisible(False)
        self._skip_header_on_col_copy.setToolTip("勾选后点击一键复制列时自动跳过上方表头行，绝不删除表格内容")
        bl.addWidget(self._skip_header_on_col_copy)

        self._copy_sel_btn = QPushButton("复制选区")
        self._copy_sel_btn.setToolTip("复制当前鼠标选中的单元格区域（快捷键 Ctrl+C）")
        self._copy_sel_btn.clicked.connect(lambda _checked=False: self.copy_selection(interactive=True))
        bl.addWidget(self._copy_sel_btn)

        root.addWidget(bar)

        # 2. 主表格（类 Excel 可编辑）
        self._default_edit_triggers = (
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        self._table = QTableWidget(0, 0)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ContiguousSelection)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self._table.setEditTriggers(self._default_edit_triggers)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._show_context_menu)
        self._table.itemChanged.connect(self._on_item_changed)
        self._table.currentCellChanged.connect(self._on_current_cell_changed)
        self._table.installEventFilter(self)
        root.addWidget(self._table, 1)

        # 3. 底部紧凑原图单格放大对照条
        self._crop_strip = QFrame()
        self._crop_strip.setObjectName("CropStrip")
        self._crop_strip.setFixedHeight(64)
        cl = QHBoxLayout(self._crop_strip)
        cl.setContentsMargins(10, 6, 10, 6)
        cl.setSpacing(10)

        self._cell_info_lbl = QLabel("点击任意单元格可查看原图局部放大，双击即可直接修改")
        self._cell_info_lbl.setStyleSheet("color: #475569; font-size: 12px; background: transparent;")
        cl.addWidget(self._cell_info_lbl)

        self._crop_img_lbl = QLabel("")
        self._crop_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._crop_img_lbl.setMinimumWidth(160)
        self._crop_img_lbl.setMaximumHeight(50)
        self._crop_img_lbl.setStyleSheet("background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 4px;")
        cl.addWidget(self._crop_img_lbl, 1)

        self._reset_cell_btn = QPushButton("恢复原值")
        self._reset_cell_btn.setVisible(False)
        self._reset_cell_btn.clicked.connect(lambda _checked=False: self._reset_current_cell())
        cl.addWidget(self._reset_cell_btn)

        root.addWidget(self._crop_strip)

    @property
    def table(self) -> QTableWidget:
        return self._table

    @property
    def document(self) -> Optional[TableDocument]:
        return self._doc

    def can_output(self) -> bool:
        """统一判断当前表格是否允许任何复制/导出操作（严重结构异常一律禁止，普通低置信度允许）。"""
        return (
            self._output_allowed
            and self._doc is not None
            and self._doc.rows_n > 0
            and self._doc.cols_n > 0
            and not self._doc.is_severely_broken
        )

    def set_output_enabled(self, enabled: bool) -> None:
        self._output_allowed = bool(enabled)
        self._refresh_output_controls()

    def _refresh_output_controls(self) -> None:
        can_out = self.can_output()
        for btn in self._col_buttons:
            btn.setEnabled(can_out)
        self._copy_sel_btn.setEnabled(can_out)
        self._skip_header_on_col_copy.setEnabled(can_out)
        is_broken = self._doc is not None and self._doc.is_severely_broken
        self._table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers if is_broken else self._default_edit_triggers
        )

    def _guard_output_allowed(self) -> bool:
        if self.can_output():
            return True
        if self._doc is not None and self._doc.is_severely_broken:
            self.copyFeedback.emit("当前表格结构存在明显异常，已禁用复制，请先使用「手动框选」重新识别")
        return False

    def clear_table(self) -> None:
        self._doc = None
        self._page_bgr = None
        self._uncertain_cursor = -1
        self._populating = True
        self._table.clearSpans()
        self._table.setRowCount(0)
        self._table.setColumnCount(0)
        self._populating = False
        self._rebuild_column_buttons()
        self._skip_header_on_col_copy.setVisible(False)
        self._refresh_output_controls()
        self._crop_img_lbl.clear()
        self._cell_info_lbl.setText("点击任意单元格可查看原图局部放大，双击即可直接修改")
        self._reset_cell_btn.setVisible(False)

    def load_document(self, doc: TableDocument, page_bgr: Optional[np.ndarray]) -> None:
        self._doc = doc
        self._page_bgr = page_bgr
        self._uncertain_cursor = -1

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
            self._table.setColumnWidth(c, max(78, min(w + 18, 260)))

        self._populating = False
        self._rebuild_column_buttons()

        # 若检测到明显表头，清晰标出勾选“仅复制数据”时跳过哪几行（绝不静默删行）
        likely_start = doc.detect_likely_data_start_row()
        if likely_start > 0:
            self._skip_header_on_col_copy.setText(f"仅复制数据（跳过前 {likely_start} 行表头）")
            self._skip_header_on_col_copy.setVisible(True)
        else:
            self._skip_header_on_col_copy.setChecked(False)
            self._skip_header_on_col_copy.setVisible(False)

        self._refresh_output_controls()
        self._crop_img_lbl.clear()
        self._reset_cell_btn.setVisible(False)
        self._cell_info_lbl.setText(f"已载入 {doc.rows_n} 行 × {doc.cols_n} 列 · 点击任意格查看原图对照")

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

        likely_hdr_row = max(0, self._doc.detect_likely_data_start_row() - 1)
        for c in range(self._doc.cols_n):
            letter = get_column_letter(c + 1)
            # 用表头短词提示列名，便于老师直接认出“复制 A列·姓名”
            hint = ""
            if likely_hdr_row < self._doc.rows_n:
                cand = self._doc.grid[likely_hdr_row][c].strip()
                if 0 < len(cand) <= 6:
                    hint = f"·{cand}"
            btn = QPushButton(f"复制 {letter}列{hint}")
            btn.setObjectName("ColCopyBtn")
            btn.clicked.connect(lambda _checked=False, col=c: self.copy_column(col, interactive=True))
            self._col_layout.addWidget(btn)
            self._col_buttons.append(btn)
        self._col_layout.addStretch(1)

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
        """一键竖向复制指定列到剪贴板（以编辑后的当前表格内容为准）。"""
        if not self._guard_output_allowed():
            return False
        assert self._doc is not None
        if col_idx < 0 or col_idx >= self._doc.cols_n:
            return False
        use_skip = self._skip_header_on_col_copy.isChecked() if skip_header is None else bool(skip_header)
        start_row = self._doc.detect_likely_data_start_row() if use_skip else 0
        payload, line_count, formulas = self._doc.format_column_text(col_idx, start_row=start_row)
        if not self._confirm_formula_risk_if_needed(formulas, interactive=interactive):
            return False
        if not self._write_clipboard_text(payload):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        letter = get_column_letter(col_idx + 1)
        scope = f"（第 {start_row + 1}–{self._doc.rows_n} 行）" if start_row > 0 else ""
        self.copyFeedback.emit(f"已复制 {letter} 列共 {line_count} 行{scope}，可直接 Ctrl+V 粘贴到 WPS / Excel")
        return True

    def copy_selection(self, *, interactive: bool = True) -> bool:
        """复制当前选中的任意连续单元格区域（Ctrl+C）。"""
        if not self._guard_output_allowed():
            return False
        assert self._doc is not None
        ranges = self._table.selectedRanges()
        if not ranges:
            r, c = self._table.currentRow(), self._table.currentColumn()
            if r < 0 or c < 0:
                return False
            r0 = r1 = r
            c0 = c1 = c
        else:
            sel = ranges[0]
            r0, r1 = sel.topRow(), sel.bottomRow()
            c0, c1 = sel.leftColumn(), sel.rightColumn()

        payload, rn, cn, formulas = self._doc.format_range_tsv(r0, c0, r1, c1)
        if not self._confirm_formula_risk_if_needed(formulas, interactive=interactive):
            return False
        if not self._write_clipboard_text(payload):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        self.copyFeedback.emit(f"已复制选中区域（{rn} 行 × {cn} 列），可直接 Ctrl+V 粘贴到 WPS / Excel")
        return True

    def copy_whole_table(self, *, interactive: bool = True) -> bool:
        """一键复制整张表格（TSV + CRLF，保留全部空白格与当前编辑内容）。"""
        if not self._guard_output_allowed():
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
        self.copyFeedback.emit(f"已复制整张表格（{rn} 行 × {cn} 列），可直接 Ctrl+V 粘贴到 WPS / Excel")
        return True

    def eventFilter(self, obj, event) -> bool:
        if obj is self._table and event.type() == QEvent.Type.KeyPress:
            ke: QKeyEvent = event
            if ke.matches(QKeySequence.StandardKey.Copy):
                self.copy_selection(interactive=True)
                return True
        return super().eventFilter(obj, event)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating or self._doc is None:
            return
        r, c = item.row(), item.column()
        new_text = item.text()
        try:
            self._doc.edit_cell(r, c, new_text)
        except InvalidCellContentError as exc:
            self._populating = True
            item.setText(self._doc.grid[r][c])
            self._populating = False
            QMessageBox.warning(self, "输入内容不支持换行或制表符", str(exc))
            return

        # 修改后消除浅黄底色并刷新提示
        self._populating = True
        item.setBackground(QBrush(QColor("#F8FAFC" if r == 0 else "#FFFFFF")))
        item.setToolTip("")
        self._populating = False
        self._update_cell_preview(r, c)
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
        orig = self._doc.reset_cell(r, c)
        self._populating = True
        item = self._table.item(r, c)
        if item is not None:
            item.setText(orig)
        self._populating = False
        self._update_cell_preview(r, c)
        self.documentEdited.emit()

    def _build_context_menu(self) -> tuple[QMenu, dict[str, object]]:
        assert self._doc is not None
        can_out = self.can_output()
        menu = QMenu(self)
        act_copy_sel = menu.addAction("复制选中区域 (Ctrl+C)")
        act_copy_sel.setEnabled(can_out)
        col = self._table.currentColumn()
        act_copy_col = menu.addAction(f"复制当前整列 ({get_column_letter(col + 1)} 列)") if col >= 0 else None
        if act_copy_col is not None:
            act_copy_col.setEnabled(can_out)
        act_copy_all = menu.addAction("复制整张表格")
        act_copy_all.setEnabled(can_out)
        menu.addSeparator()
        r, c = self._table.currentRow(), self._table.currentColumn()
        act_reset = None
        if r >= 0 and c >= 0 and self._doc.grid[r][c] != self._doc.original_grid[r][c]:
            act_reset = menu.addAction("恢复该单元格原始识别值")
        return menu, {
            "copy_sel": act_copy_sel,
            "copy_col": act_copy_col,
            "copy_all": act_copy_all,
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
        elif actions["reset"] is not None and chosen == actions["reset"]:
            self._reset_current_cell()
