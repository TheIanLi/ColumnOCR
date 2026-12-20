# SPDX-License-Identifier: MIT
"""右侧可编辑纯文字面板：支持直接编辑、恢复原文、复制选中与一键复制全部。"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEvent, Signal
from PySide6.QtGui import QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..text_extract import TextDocument


class EditableTextPane(QWidget):
    """右侧纯文字编辑与复制面板，与左侧原图预览左右对照。"""

    copyFeedback = Signal(str)
    documentEdited = Signal()
    selectionChangedState = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._doc: Optional[TextDocument] = None
        self._populating = False
        self._output_allowed = True

        self._build_ui()
        self._refresh_controls()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        bar = QWidget()
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(2, 0, 2, 0)
        bl.setSpacing(8)

        self._info_lbl = QLabel("纯文字结果（可直接编辑）")
        self._info_lbl.setStyleSheet("color: #475569; font-size: 12px; font-weight: 600;")
        bl.addWidget(self._info_lbl, 1)

        self._reset_btn = QPushButton("恢复原文")
        self._reset_btn.setVisible(False)
        self._reset_btn.setToolTip("放弃当前手动修改，恢复本次 OCR 原始提取结果")
        self._reset_btn.clicked.connect(lambda _checked=False: self.reset_to_original())
        bl.addWidget(self._reset_btn)

        root.addWidget(bar)

        self._editor = QPlainTextEdit()
        self._editor.setObjectName("PlainTextResultEditor")
        self._editor.setPlaceholderText("提取后的纯文字将显示在这里，可直接编辑、选中复制或一键复制全部")
        self._editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._editor.textChanged.connect(self._on_text_changed)
        self._editor.selectionChanged.connect(self._on_selection_changed)
        self._editor.installEventFilter(self)
        root.addWidget(self._editor, 1)

    @property
    def editor(self) -> QPlainTextEdit:
        return self._editor

    @property
    def document(self) -> Optional[TextDocument]:
        return self._doc

    def current_text(self) -> str:
        return self._editor.toPlainText()

    def has_selection(self) -> bool:
        return self._editor.textCursor().hasSelection()

    def can_copy_all(self) -> bool:
        return self._output_allowed and self._doc is not None and len(self.current_text()) > 0

    def can_copy_selection(self) -> bool:
        return self._output_allowed and self._doc is not None and self.has_selection()

    def set_output_enabled(self, enabled: bool) -> None:
        self._output_allowed = bool(enabled)
        self._refresh_controls()

    def clear_text(self) -> None:
        self._doc = None
        self._populating = True
        self._editor.clear()
        self._populating = False
        self._info_lbl.setText("纯文字结果（可直接编辑）")
        self._reset_btn.setVisible(False)
        self._refresh_controls()
        self.selectionChangedState.emit(False)

    def load_document(self, doc: TextDocument) -> None:
        self._doc = doc
        self._populating = True
        self._editor.setPlainText(doc.text)
        self._populating = False
        self._update_header_info()
        self._refresh_controls()
        self.selectionChangedState.emit(self.has_selection())

    def reset_to_original(self) -> None:
        if self._doc is None:
            return
        orig = self._doc.reset_text()
        self._populating = True
        self._editor.setPlainText(orig)
        self._populating = False
        self._update_header_info()
        self._refresh_controls()
        self.documentEdited.emit()

    def _write_clipboard_text(self, text: str) -> bool:
        try:
            cb = QApplication.clipboard()
            if cb is None:
                return False
            cb.setText(text)
            return True
        except Exception:
            return False

    def copy_selection(self, *, interactive: bool = True) -> bool:
        """复制当前选中的纯文本（将 Qt 段落分隔符还原为标准换行符）。"""
        if not self._output_allowed or self._doc is None:
            return False
        cursor = self._editor.textCursor()
        if not cursor.hasSelection():
            self.copyFeedback.emit("请先在右侧选中需要复制的文字")
            return False
        selected = cursor.selectedText().replace("\u2029", "\n")
        if not self._write_clipboard_text(selected):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        self.copyFeedback.emit(f"已复制选中文字（{len(selected)} 字）")
        return True

    def copy_all(self, *, interactive: bool = True) -> bool:
        """一键复制全部当前编辑后的纯文本。"""
        if not self.can_copy_all():
            return False
        assert self._doc is not None
        payload = self.current_text()
        self._doc.set_text(payload)
        if not self._write_clipboard_text(payload):
            if interactive:
                QMessageBox.warning(self, "复制失败", "剪贴板可能被其他程序占用，请稍后重试。")
            return False
        self._doc.mark_saved()
        self._update_header_info()
        self.copyFeedback.emit(f"已复制全部文字（{self._doc.line_count} 行，{len(payload)} 字）")
        return True

    def eventFilter(self, obj, event) -> bool:
        if obj is self._editor and event.type() == QEvent.Type.KeyPress:
            ke: QKeyEvent = event
            if ke.matches(QKeySequence.StandardKey.Copy):
                if self.has_selection():
                    self.copy_selection(interactive=True)
                return True
        return super().eventFilter(obj, event)

    def _on_text_changed(self) -> None:
        if self._populating or self._doc is None:
            return
        self._doc.set_text(self._editor.toPlainText())
        self._update_header_info()
        self._refresh_controls()
        self.documentEdited.emit()

    def _on_selection_changed(self) -> None:
        self.selectionChangedState.emit(self.has_selection())

    def _update_header_info(self) -> None:
        if self._doc is None:
            self._info_lbl.setText("纯文字结果（可直接编辑）")
            self._reset_btn.setVisible(False)
            return
        edited_tag = " · 已手动修改" if self._doc.is_edited else ""
        if self._doc.char_count == 0:
            self._info_lbl.setText(f"未识别到文字，可直接在下方编辑{edited_tag}")
        else:
            self._info_lbl.setText(
                f"纯文字结果 · {self._doc.line_count} 行 / {self._doc.char_count} 字{edited_tag}"
            )
        self._reset_btn.setVisible(self._doc.is_edited)

    def _refresh_controls(self) -> None:
        self._editor.setReadOnly(not self._output_allowed)
        self._reset_btn.setEnabled(self._output_allowed and self._doc is not None and self._doc.is_edited)
