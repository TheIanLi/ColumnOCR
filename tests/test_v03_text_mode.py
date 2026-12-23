# SPDX-License-Identifier: MIT
"""v0.3.0 纯文字提取核心与 GUI 回归测试（仅虚构数据、离线 Qt offscreen、不碰系统剪贴板与弹窗）。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent, QImage, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox, QPushButton

from src.gui.main_window import ColumnOcrWindow
from src.gui.worker import MODE_TABLE, MODE_TEXT
from src.ocr_engine import OcrBox, OfflineOcrEngine
from src.table.engine import TableRecognitionEngine, TaskCancelledError
from src.table.types import TableCell, TableDocument
from src.text_extract import TextDocument, TextLine, assemble_plain_text


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _pump_until(pred, timeout_sec: float = 5.0) -> bool:
    app = _get_qapp()
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(pred())


class _FakeClipboard:
    """内存伪剪贴板，确保单测绝不触碰宿主机系统剪贴板。"""

    def __init__(self) -> None:
        self._text: str = ""
        self._image: QImage = QImage()

    def setText(self, text: str) -> None:
        self._text = text

    def text(self) -> str:
        return self._text

    def setImage(self, image: QImage) -> None:
        self._image = image

    def image(self) -> QImage:
        return self._image


def _fake_image(color: int = 250) -> np.ndarray:
    return np.full((240, 360, 3), color, dtype=np.uint8)


def _make_box(text: str, x0: float, y0: float, x1: float, y1: float, conf: float = 0.98) -> OcrBox:
    pts = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)
    return OcrBox(
        raw_text=text,
        text=text,
        confidence=conf,
        pts=pts,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        cx=0.5 * (x0 + x1),
        cy=0.5 * (y0 + y1),
    )


def _make_table_doc(tag: str = "初版", structural_error: str | None = None) -> TableDocument:
    grid = [
        ["编号", "项目", "数量"],
        ["001", f"示例甲-{tag}", "10"],
        ["002", f"示例乙-{tag}", "20"],
    ]
    cells = [
        TableCell(
            r0=r,
            c0=c,
            text=val,
            raw_text=val,
            confidence=0.99,
            bbox=[10 + c * 80, 10 + r * 40, 80 + c * 80, 44 + r * 40],
        )
        for r, row in enumerate(grid)
        for c, val in enumerate(row)
    ]
    return TableDocument(
        rows_n=3,
        cols_n=3,
        grid=grid,
        cells=cells,
        table_bbox=[8, 8, 250, 130],
        structural_error=structural_error,
        elapsed_sec=0.04,
        route_used="fake_table",
    )


def _make_text_doc(text: str = "Hello World\n编号：00123\n批次：00042") -> TextDocument:
    lines = [
        TextLine(text=ln, bbox=[10, 10 + i * 32, 260, 36 + i * 32], box_count=1, avg_confidence=0.99)
        for i, ln in enumerate(text.splitlines())
    ]
    return TextDocument(text=text, lines=lines, elapsed_sec=0.03, route_used="ocr_text")


def _make_two_page_fictional_pdf(out_path: Path) -> None:
    writer = PdfWriter()
    for idx, lines in enumerate(
        [
            ["Fictional Page 1 Header", "Order ID: 00123  Batch: 00042", "Alpha Beta Gamma"],
            ["Fictional Page 2 Header", "Serial: 00999  Status: OK"],
        ]
    ):
        page = writer.add_blank_page(width=420, height=280)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)})}
        )
        ops = ["0 0 0 rg"]
        y = 220
        for ln in lines:
            safe = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"BT /F1 14 Tf 30 {y} Td ({safe}) Tj ET")
            y -= 36
        stream = DecodedStreamObject()
        stream.set_data("\n".join(ops).encode("latin1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    with out_path.open("wb") as f:
        writer.write(f)


class _DualModeFakeEngine:
    def __init__(self, table_handler=None, text_handler=None) -> None:
        self._table_handler = table_handler or (lambda idx, _roi, _cc, _prog: _make_table_doc(tag=f"t{idx}"))
        self._text_handler = text_handler or (lambda idx, _roi, _cc, _prog: _make_text_doc(f"第{idx}次提取\nID: 00123"))
        self.table_calls: list[dict] = []
        self.pdf_table_calls: list[dict] = []
        self.text_calls: list[dict] = []

    def recognize_image(self, image_bgr, manual_roi=None, cancel_check=None, on_progress=None) -> TableDocument:
        self.table_calls.append({"manual_roi": list(manual_roi) if manual_roi is not None else None})
        return self._table_handler(len(self.table_calls), manual_roi, cancel_check, on_progress)

    def recognize_pdf_page(
        self, pdf_path, page_index=0, preloaded_bgr=None, manual_roi=None, cancel_check=None, on_progress=None
    ) -> TableDocument:
        self.pdf_table_calls.append({"page_index": page_index, "manual_roi": manual_roi})
        return self._table_handler(len(self.pdf_table_calls), manual_roi, cancel_check, on_progress)

    def recognize_text_image(self, image_bgr, manual_roi=None, cancel_check=None, on_progress=None) -> TextDocument:
        self.text_calls.append(
            {
                "shape": tuple(image_bgr.shape),
                "manual_roi": list(manual_roi) if manual_roi is not None else None,
            }
        )
        return self._text_handler(len(self.text_calls), manual_roi, cancel_check, on_progress)


class TestV03TextMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_01_assemble_plain_text_reading_order_spaces_and_leading_zeros(self) -> None:
        """按基本阅读顺序拼装纯文本：保留换行、英文空格、前导零，不破坏中文连续性。"""
        # 故意打乱输入顺序，并包含同行轻微 y 抖动、中英混排、双列间距与前导零
        boxes = [
            _make_box("World", 120, 22, 195, 46),
            _make_box("Hello", 30, 20, 108, 44),
            _make_box("00042", 260, 74, 340, 98),
            _make_box("编号：00123", 30, 72, 165, 96),
            _make_box("第二段", 104, 126, 178, 150),
            _make_box("中文", 30, 125, 100, 149),
            _make_box("Code: 0755-80001234", 30, 178, 280, 202),
        ]
        text, lines = assemble_plain_text(boxes, bbox_offset=(10, 5))
        self.assertEqual(
            text,
            "Hello World\n编号：00123 00042\n中文第二段\nCode: 0755-80001234",
        )
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0].bbox, [40, 25, 205, 51])

        # TextDocument 编辑追踪（含初始空文本边界）
        empty_doc = TextDocument(text="")
        self.assertFalse(empty_doc.has_unsaved_edits())
        self.assertFalse(empty_doc.is_edited)
        empty_doc.set_text("001 新增")
        self.assertTrue(empty_doc.has_unsaved_edits())
        self.assertTrue(empty_doc.is_edited)
        empty_doc.mark_saved()
        self.assertFalse(empty_doc.has_unsaved_edits())
        self.assertTrue(empty_doc.is_edited)
        self.assertEqual(empty_doc.reset_text(), "")
        self.assertFalse(empty_doc.is_edited)

    def test_13_two_columns_and_numbered_list(self) -> None:
        pairs = []
        for i in range(4):
            y = 90 + 40 * i
            pairs.extend([_make_box(f"左侧正文这是第{i}段内容", 10, y, 360, y+22),
                          _make_box(f"右侧正文这是第{i}段内容", 460, y+3, 810, y+25)])
        boxes = [_make_box("跨栏标题", 10, 5, 810, 30), *pairs,
                 _make_box("3/16", 750, 290, 810, 310)]
        text, lines = assemble_plain_text(boxes[::-1], bbox_offset=(5, 7))
        self.assertEqual(text.splitlines(), [boxes[0].text] + [b.text for b in pairs[::2]+pairs[1::2]] + ["3/16"])
        self.assertEqual(lines[5].bbox, [465, 100, 815, 122])
        self.assertEqual(sum(line.box_count for line in lines), len(boxes))
        ids = [_make_box(f"{i:04d}", 460, 90+40*i, 540, 112+40*i) for i in range(4)]
        text, lines = assemble_plain_text(pairs[::2]+ids)
        self.assertEqual(len(lines), 4)
        self.assertTrue(all(row.text.endswith(ids[i].text) for i, row in enumerate(lines)))
        # 穿过中缝的正文不可被切断或重排。
        joined = [_make_box("一整行从左一直写到右边", 10, 90+40*i, 810, 112+40*i) for i in range(4)]
        self.assertEqual(assemble_plain_text(joined)[0], "\n".join(b.text for b in joined))

    def test_02_engine_recognize_text_skips_table_structure_and_supports_roi_and_cancel(self) -> None:
        """文字模式直接调用 OCR，跳过表格结构检测且绝不加载表格 DL 模型。"""

        class _FakeOcr:
            def __init__(self) -> None:
                self.seen_shapes: list[tuple[int, ...]] = []

            def detect_and_recognize(self, image_bgr):
                self.seen_shapes.append(tuple(image_bgr.shape))
                return [_make_box("Order 00108", 12, 14, 140, 38)], None, 0.01

        fake_ocr = _FakeOcr()
        engine = TableRecognitionEngine(ocr_engine=fake_ocr)
        with (
            patch("src.table.engine.detect_all_wired_grids", side_effect=AssertionError("不得调用表格网格检测")),
            patch.object(engine, "_get_rapid_layout", side_effect=AssertionError("不得加载版面模型")),
            patch.object(engine, "_get_rapid_table", side_effect=AssertionError("不得加载表格结构模型")),
        ):
            doc = engine.recognize_text_image(_fake_image(), manual_roi=[20, 30, 220, 130])
            self.assertEqual(doc.text, "Order 00108")
            self.assertEqual(doc.route_used, "ocr_text")
            self.assertFalse(engine.dl_table_models_loaded)
            self.assertEqual(fake_ocr.seen_shapes[-1], (100, 200, 3))
            self.assertEqual(doc.lines[0].bbox, [32, 44, 160, 68])

            with self.assertRaises(TaskCancelledError):
                engine.recognize_text_image(_fake_image(), cancel_check=lambda: True)

    def test_03_home_preselect_text_then_paste_drop_and_pdf_current_page(self) -> None:
        """默认表格识别；首页先选纯文字后，粘贴截图、拖入图片与打开 PDF 当前页均直接走文字 OCR。"""
        fake_cb = _FakeClipboard()
        engine = _DualModeFakeEngine()
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                # 默认自动表格识别
                self.assertEqual(win.mode, MODE_TABLE)
                self.assertTrue(win._home_table_mode_btn.isChecked())
                self.assertFalse(win._home_text_mode_btn.isChecked())
                self.assertTrue(win._ws_table_mode_btn.isChecked())

                # 首页先选纯文字模式
                win._home_text_mode_btn.click()
                self.app.processEvents()
                self.assertEqual(win.mode, MODE_TEXT)
                self.assertTrue(win._home_text_mode_btn.isChecked())
                self.assertTrue(win._ws_text_mode_btn.isChecked())

                # 1) 粘贴截图 -> 直接进入文字模式提取
                qimg = QImage(160, 100, QImage.Format.Format_RGB32)
                qimg.fill(Qt.GlobalColor.white)
                fake_cb.setImage(qimg)
                self.assertTrue(win.paste_from_clipboard(auto_recognize=True))
                self.assertTrue(_pump_until(lambda: len(engine.text_calls) == 1 and not win._is_running))
                self.assertEqual(len(engine.table_calls), 0)
                self.assertEqual(win._right_stack.currentWidget(), win._text_pane)
                self.assertIn("ID: 00123", win._text_pane.current_text())

                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    # 2) 拖入虚构图片 -> 仍在文字模式提取
                    png_path = root / "fictional_note.png"
                    cv2.imwrite(str(png_path), _fake_image(245))
                    mime = QMimeData()
                    mime.setUrls([QUrl.fromLocalFile(str(png_path))])
                    drop_ev = QDropEvent(
                        QPointF(100, 100),
                        Qt.DropAction.CopyAction,
                        mime,
                        Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,
                    )
                    win.dropEvent(drop_ev)
                    self.assertTrue(_pump_until(lambda: len(engine.text_calls) == 2 and not win._is_running))
                    self.assertEqual(len(engine.table_calls), 0)
                    self.assertEqual(win._source.display_name, "fictional_note.png")

                    # 3) 打开虚构 2 页 PDF -> 当前页直接走文字 OCR，翻页仅识别新当前页，不合并多页
                    pdf_path = root / "fictional_2pages.pdf"
                    _make_two_page_fictional_pdf(pdf_path)
                    self.assertTrue(win.load_file(pdf_path, page_index=0, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: len(engine.text_calls) == 3 and not win._is_running))
                    self.assertEqual(len(engine.pdf_table_calls), 0)
                    self.assertEqual(win._source.page_index, 0)
                    self.assertEqual(win._source.page_count, 2)

                    win._next_page_btn.click()
                    self.assertTrue(_pump_until(lambda: len(engine.text_calls) == 4 and not win._is_running))
                    self.assertEqual(len(engine.pdf_table_calls), 0)
                    self.assertEqual(win._source.page_index, 1)
                    self.assertEqual(win._text_pane.current_text(), "第4次提取\nID: 00123")
            finally:
                win.close()
                _pump_until(lambda: not win._all_workers())

    def test_04_table_failure_switches_to_text_on_same_original_image(self) -> None:
        """表格识别失败（严重结构异常或异常抛出）后，可在同一原图直接切换提取纯文字。"""
        table_outcomes = [
            lambda: TableDocument(rows_n=0, cols_n=0, grid=[], structural_error="borderless_no_valid_table"),
            lambda: (_ for _ in ()).throw(RuntimeError("模拟表格结构模型不可用")),
        ]
        engine = _DualModeFakeEngine(
            table_handler=lambda idx, _roi, _cc, _prog: table_outcomes[idx - 1](),
            text_handler=lambda idx, _roi, _cc, _prog: _make_text_doc(f"Fallback Text {idx}\nCode: 0007"),
        )
        win = ColumnOcrWindow(engine=engine)
        try:
            src_img = _fake_image(232)
            win.load_bgr_image(src_img, display_name="非表格截图.png", auto_recognize=True)
            self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
            self.assertTrue(win._doc.is_severely_broken)
            self.assertFalse(win._error_banner.isHidden())
            self.assertFalse(win._err_to_text_btn.isHidden())
            self.assertFalse(win._copy_all_btn.isEnabled())
            self.assertFalse(win._export_btn.isEnabled())

            # 情形 1：严重结构异常 -> 点击错误横幅「切换提取纯文字」，同一原图不丢失
            orig_source = win._source
            win._err_to_text_btn.click()
            self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
            self.assertEqual(win.mode, MODE_TEXT)
            self.assertIs(win._source, orig_source)
            self.assertIsNone(win._doc)
            self.assertTrue(win._error_banner.isHidden())
            self.assertEqual(win._text_pane.current_text(), "Fallback Text 1\nCode: 0007")

            # 情形 2：切回表格并触发异常失败 -> 同样可在同一原图一键切回提取纯文字
            win._ws_table_mode_btn.click()
            self.assertTrue(_pump_until(lambda: win._last_error_msg is not None and not win._is_running))
            self.assertEqual(win.mode, MODE_TABLE)
            self.assertIsNone(win._doc)
            self.assertFalse(win._error_banner.isHidden())
            self.assertFalse(win._err_to_text_btn.isHidden())

            win._err_to_text_btn.click()
            self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
            self.assertEqual(win.mode, MODE_TEXT)
            self.assertIs(win._source, orig_source)
            self.assertTrue(win._error_banner.isHidden())
            self.assertEqual(len(engine.text_calls), 1, "同原图切回已有纯文字结果不得重复识别")
            self.assertEqual(win._text_pane.current_text(), "Fallback Text 1\nCode: 0007")
        finally:
            win.close()
            _pump_until(lambda: not win._all_workers())

    def test_05_text_edit_copy_selection_copy_all_and_unsaved_edit_guards(self) -> None:
        """纯文本可编辑、复制选中与一键复制全部（当前编辑结果），切换/重识/关闭均不得静默丢失已编辑内容。"""
        fake_cb = _FakeClipboard()
        engine = _DualModeFakeEngine(
            text_handler=lambda idx, _roi, _cc, _prog: _make_text_doc(
                f"Hello World v{idx}\n编号：00123\n批次：00042"
            ),
        )
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.set_mode(MODE_TEXT, auto_recognize=False)
                win.load_bgr_image(_fake_image(), display_name="虚构纯文本.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))

                # 编辑纯文本
                edited_text = "Hello World v1 (已校对)\n编号：00123\n批次：00042-修订"
                win._text_pane.editor.setPlainText(edited_text)
                self.app.processEvents()
                assert win._text_doc is not None
                self.assertTrue(win._text_doc.has_unsaved_edits())
                self.assertEqual(win._text_doc.text, edited_text)

                # 选中跨行片段并复制选中 -> 保留 \n（非 \u2029），且不清除未保存状态
                cursor = win._text_pane.editor.textCursor()
                start_pos = edited_text.index("00123")
                end_pos = edited_text.index("00042") + len("00042")
                cursor.setPosition(start_pos)
                cursor.setPosition(end_pos, QTextCursor.MoveMode.KeepAnchor)
                win._text_pane.editor.setTextCursor(cursor)
                self.app.processEvents()
                self.assertTrue(win._copy_text_sel_btn.isEnabled())
                win._copy_text_sel_btn.click()
                self.app.processEvents()
                self.assertEqual(fake_cb.text(), "00123\n批次：00042")
                self.assertNotIn("\u2029", fake_cb.text())
                self.assertTrue(win._text_doc.has_unsaved_edits())

                # 未复制全部时点击重新识别 / 手动框选 / 导入新图 / 关闭窗口 -> 拒绝时均保留编辑
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_warn:
                    win._rerun_btn.click()
                    win._canvas.manualRoiSelected.emit([10, 10, 180, 120])
                    self.assertFalse(win.load_bgr_image(_fake_image(200), display_name="新图.png"))
                    self.assertFalse(win.close())
                    self.app.processEvents()
                    self.assertEqual(mock_warn.call_count, 4)
                self.assertEqual(len(engine.text_calls), 1)
                self.assertEqual(win._text_pane.current_text(), edited_text)

                # 一键复制全部 -> 复制的是当前编辑结果，并标记已保存
                win._copy_text_all_btn.click()
                self.app.processEvents()
                self.assertEqual(fake_cb.text(), edited_text)
                self.assertFalse(win._text_doc.has_unsaved_edits())

                # RC4：同源同页再次编辑后切换表格模式 -> 保留纯文字修改且不弹窗，表格首次识别
                edited_more = edited_text + "\n追加行"
                win._text_pane.editor.setPlainText(edited_more)
                self.app.processEvents()
                self.assertTrue(win._text_doc.has_unsaved_edits())
                with patch.object(QMessageBox, "warning") as mock_warn:
                    win._ws_table_mode_btn.click()
                    self.assertEqual(mock_warn.call_count, 0)
                self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                self.assertEqual(win.mode, MODE_TABLE)
                self.assertIsNone(win._text_doc)
                self.assertEqual(len(engine.table_calls), 1)

                # 当前在表格模式未改，但已保留的纯文字有未保存修改 -> 换图/返回首页/关闭仍弹窗保护，拒绝不丢
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_guard:
                    self.assertFalse(win.load_bgr_image(_fake_image(200), display_name="新图2.png"))
                    self.assertFalse(win.return_to_home())
                    self.assertFalse(win.close())
                    self.assertEqual(mock_guard.call_count, 3)

                # 表格模式下编辑单元格 -> 切回纯文字不弹窗、不重复识别、保留文字修改；再切回表格也不重复识别且保留表格修改
                item = win._table_pane.table.item(1, 1)
                assert item is not None
                item.setText("表格手工修订")
                self.app.processEvents()
                assert win._doc is not None
                self.assertTrue(win._doc.has_unsaved_edits())
                with patch.object(QMessageBox, "warning") as mock_warn:
                    win._ws_text_mode_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(win.mode, MODE_TEXT)
                self.assertIsNone(win._doc)
                self.assertEqual(len(engine.text_calls), 1)
                self.assertEqual(win._text_pane.current_text(), edited_more)

                with patch.object(QMessageBox, "warning") as mock_warn:
                    win._ws_table_mode_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(win.mode, MODE_TABLE)
                self.assertEqual(len(engine.table_calls), 1)
                self.assertEqual(win._doc.grid[1][1], "表格手工修订")

                # 两模式均有未保存修改时返回首页被拒 -> 提示包含两模式，且两模式均不丢
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_both:
                    self.assertFalse(win.return_to_home())
                    self.assertEqual(mock_both.call_count, 1)
                    self.assertIn("表格模式", mock_both.call_args.args[2])
                    self.assertIn("纯文字模式", mock_both.call_args.args[2])
                self.assertEqual(win._doc.grid[1][1], "表格手工修订")
                self.assertEqual(win._text_pane.current_text(), edited_more)
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_06_stale_result_isolation_across_mode_switches(self) -> None:
        """慢任务运行中快速切换模式：旧任务滞后返回必须被严格丢弃，绝不污染新模式结果。"""
        table_started = threading.Event()
        table_release = threading.Event()
        text_started = threading.Event()
        text_release = threading.Event()

        def _table_handler(idx, _roi, _cc, _prog):
            if idx == 1:
                table_started.set()
                table_release.wait(timeout=5.0)
                return _make_table_doc(tag="滞后旧表格")
            return _make_table_doc(tag="新表格-正常")

        def _text_handler(idx, _roi, _cc, _prog):
            if idx == 1:
                return _make_text_doc("快速文字结果 001")
            text_started.set()
            text_release.wait(timeout=5.0)
            return _make_text_doc("滞后旧文字")

        engine = _DualModeFakeEngine(table_handler=_table_handler, text_handler=_text_handler)
        win = ColumnOcrWindow(engine=engine)
        try:
            # 1) 启动慢表格任务 -> 运行中切到纯文字模式 -> 放行慢表格任务 -> 文字结果不被污染
            win.load_bgr_image(_fake_image(), display_name="竞态图.png", auto_recognize=True)
            self.assertTrue(table_started.wait(timeout=2.0))
            self.assertTrue(win.set_mode(MODE_TEXT))
            table_release.set()
            self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running and not win._retired_workers))
            self.assertEqual(win.mode, MODE_TEXT)
            self.assertIsNone(win._doc)
            self.assertEqual(win._text_pane.current_text(), "快速文字结果 001")

            # 2) 启动慢文字任务 -> 运行中切回表格模式 -> 放行慢文字任务 -> 表格结果不被污染
            self.assertTrue(win.start_recognition(manual_roi=None))
            self.assertTrue(text_started.wait(timeout=2.0))
            self.assertTrue(win.set_mode(MODE_TABLE))
            text_release.set()
            self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running and not win._retired_workers))
            self.assertEqual(win.mode, MODE_TABLE)
            self.assertIsNone(win._text_doc)
            self.assertEqual(win._doc.grid[1][1], "示例甲-新表格-正常")
        finally:
            table_release.set()
            text_release.set()
            win.close()
            _pump_until(lambda: not win._all_workers())

    def test_07_subprocess_close_while_text_running_exits_zero_no_crash(self) -> None:
        """文字模式慢任务运行超过 1500ms 时关闭窗口，进程正常退出 0，不触发 QThread 销毁崩溃。"""
        script = r"""
import os, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from src.gui.main_window import ColumnOcrWindow
from src.gui.worker import MODE_TEXT
from src.text_extract import TextDocument

class SlowTextEngine:
    def recognize_text_image(self, image_bgr, manual_roi=None, cancel_check=None, on_progress=None):
        time.sleep(1.85)
        return TextDocument(text="Slow text result 00123")

app = QApplication([])
win = ColumnOcrWindow(engine=SlowTextEngine())
win.show()
win.set_mode(MODE_TEXT, auto_recognize=False)
win.load_bgr_image(np.full((120, 160, 3), 255, dtype=np.uint8), display_name="慢文字.png", auto_recognize=True)

ticks = []
tick_timer = QTimer()
tick_timer.timeout.connect(lambda: ticks.append(time.monotonic()))
tick_timer.start(50)

def trigger_close():
    t0 = time.monotonic()
    res = win.close()
    dt = time.monotonic() - t0
    assert res is False, f"expected deferred close, got {res}"
    assert dt < 0.25, f"closeEvent blocked UI for {dt:.3f}s"

QTimer.singleShot(120, trigger_close)
QTimer.singleShot(6000, lambda: app.exit(99))
rc = app.exec()
tick_timer.stop()
assert rc == 0, f"unexpected app.exec rc={rc}"
assert len(ticks) >= 10, f"event loop seemed blocked, ticks={len(ticks)}"
assert not win._all_workers(), "workers still tracked after exit"
print(f"OK text_close ticks={len(ticks)}")
"""
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"子进程未正常退出(rc={proc.returncode})\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("OK text_close ticks=", proc.stdout)
        self.assertNotIn("Destroyed while thread is still running", proc.stderr)

    @unittest.skipUnless(
        os.environ.get("COLOCR_TEST_OCR_MODEL_DIR"),
        "仅在显式提供离线只读模型目录 COLOCR_TEST_OCR_MODEL_DIR 时执行真实 OCR 模型集成测试",
    )
    def test_08_real_offline_ocr_models_text_extraction_and_pdf(self) -> None:
        """离线只读实测 PP-OCRv6 Small：保留换行、英文空格、前导零，且不加载表格 DL 模型。"""
        model_dir = Path(os.environ["COLOCR_TEST_OCR_MODEL_DIR"])
        ocr = OfflineOcrEngine(model_dir=model_dir, num_threads=2)
        engine = TableRecognitionEngine(ocr_engine=ocr)

        font_candidates = [
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
        font_path = next((p for p in font_candidates if Path(p).is_file()), None)
        font = ImageFont.truetype(font_path, 26) if font_path else ImageFont.load_default()

        pil_img = Image.new("RGB", (880, 320), (255, 255, 255))
        draw = ImageDraw.Draw(pil_img)
        fictional_lines = [
            "Hello World Plain Text Check",
            "Order ID: 00123 Batch: 00042",
            "虚构测试记录 编号007 正常",
            "Alpha Beta Gamma 0099",
        ]
        y = 32
        for ln in fictional_lines:
            draw.text((36, y), ln, fill=(15, 23, 42), font=font)
            y += 64
        bgr = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)

        doc = engine.recognize_text_image(bgr)
        self.assertFalse(engine.dl_table_models_loaded)
        self.assertEqual(doc.route_used, "ocr_text")
        out_lines = doc.text.splitlines()
        self.assertEqual(len(out_lines), 4, f"实际识别文本：\n{doc.text}")
        self.assertIn("Hello World", out_lines[0])
        self.assertIn("00123", out_lines[1])
        self.assertIn("00042", out_lines[1])
        self.assertIn("007", out_lines[2])
        self.assertIn("Alpha Beta Gamma", out_lines[3])
        self.assertIn("0099", out_lines[3])

    def test_09_return_to_home_clears_state_guards_edits_and_blocks_stale_workers(self) -> None:
        """左上「← 返回首页」清空任务/预览/PDF/ROI/结果，未保存编辑需确认，旧 worker 绝不污染。"""
        fake_cb = _FakeClipboard()
        table_started = threading.Event()
        table_release = threading.Event()
        text_started = threading.Event()
        text_release = threading.Event()
        slow_flags = {"table": False, "text_fail": False}

        def _table_handler(idx, _roi, _cc, _prog):
            if slow_flags["table"]:
                table_started.set()
                table_release.wait(timeout=5.0)
                return _make_table_doc(tag="滞后旧表格")
            return _make_table_doc(tag=f"t{idx}")

        def _text_handler(idx, _roi, _cc, _prog):
            if slow_flags["text_fail"]:
                text_started.set()
                text_release.wait(timeout=5.0)
                raise RuntimeError("滞后旧文字异常")
            return _make_text_doc(f"文字结果 v{idx}\n编号：00123")

        engine = _DualModeFakeEngine(table_handler=_table_handler, text_handler=_text_handler)
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                # 1) 文案、tooltip 与控件约束：左上「← 返回首页」、无「上传」、无额外清除按钮
                self.assertEqual(win._back_home_btn.text(), "← 返回首页")
                self.assertEqual(
                    win._back_home_btn.toolTip(),
                    "清空当前识别结果，返回首页，不会删除原文件",
                )
                top_bar = win._back_home_btn.parentWidget()
                assert top_bar is not None and top_bar.layout() is not None
                self.assertIs(top_bar.layout().itemAt(0).widget(), win._back_home_btn)
                all_btns = win.findChildren(QPushButton)
                self.assertFalse(any("清除" in b.text() or "清空" in b.text() for b in all_btns))
                all_texts = [w.text() for w in win.findChildren(QLabel)] + [b.text() for b in all_btns]
                self.assertFalse(any("上传" in t for t in all_texts))

                # 2) 表格模式：多页 PDF + ROI + 隐藏原图，无编辑直接返回并彻底清空
                with tempfile.TemporaryDirectory() as td:
                    pdf_path = Path(td) / "fictional_home_reset.pdf"
                    _make_two_page_fictional_pdf(pdf_path)
                    self.assertTrue(win.load_file(pdf_path, page_index=0, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                    win._next_page_btn.click()
                    self.assertTrue(_pump_until(lambda: win._source is not None and win._source.page_index == 1 and not win._is_running))
                    win._canvas.manualRoiSelected.emit([10, 10, 180, 120])
                    self.assertTrue(_pump_until(lambda: win._last_manual_roi == [10, 10, 180, 120] and not win._is_running))
                    win._toggle_preview_btn.setChecked(True)
                    self.app.processEvents()

                    with patch.object(QMessageBox, "warning") as mock_warn:
                        win._back_home_btn.click()
                        self.app.processEvents()
                        self.assertEqual(mock_warn.call_count, 0)

                    self.assertEqual(win._stack.currentIndex(), 0)
                    self.assertIsNone(win._source)
                    self.assertIsNone(win._doc)
                    self.assertIsNone(win._text_doc)
                    self.assertIsNone(win._last_manual_roi)
                    self.assertEqual(win._canvas.image_size, (0, 0))
                    self.assertTrue(win._page_nav.isHidden())
                    self.assertFalse(win._toggle_preview_btn.isChecked())
                    self.assertTrue(win._next_step_bar.isHidden())
                    self.assertEqual(win._summary_lbl.text(), "")
                    self.assertEqual(win.windowTitle(), "列摘 · 离线表格与文字识别工具")

                # 3) 复制其他列不解除保护，复制整表后直接返回
                win.load_bgr_image(_fake_image(), display_name="编辑保护表.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                win._table_pane.table.item(1, 1).setText("待保存改动")
                self.app.processEvents()
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
                    win._back_home_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_no.call_count, 1)
                self.assertEqual(win._stack.currentIndex(), 1)
                self.assertEqual(win._doc.grid[1][1], "待保存改动")

                win._table_pane._col_buttons[0].click()
                self.assertTrue(win._doc.has_unsaved_edits())
                self.assertTrue(win.copy_column(0, interactive=False))
                self.assertTrue(win._doc.has_unsaved_edits())
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No):
                    self.assertFalse(win.return_to_home())
                self.assertEqual(win._doc.grid[1][1], "待保存改动")
                self.assertTrue(win._table_pane.copy_whole_table(interactive=False))
                self.app.processEvents()
                self.assertFalse(win._doc.has_unsaved_edits())
                with patch.object(QMessageBox, "warning") as mock_warn:
                    win._back_home_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(win._stack.currentIndex(), 0)

                # 4) 纯文字模式有编辑未复制 -> 取消保留，确认返回并清空（保留文字模式）
                win.set_mode(MODE_TEXT, auto_recognize=False)
                win.load_bgr_image(_fake_image(), display_name="编辑保护文.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
                win._text_pane.editor.setPlainText("手动校对文本 001")
                self.app.processEvents()
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
                    win._back_home_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_no.call_count, 1)
                self.assertEqual(win._stack.currentIndex(), 1)
                self.assertEqual(win._text_pane.current_text(), "手动校对文本 001")

                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_yes:
                    win._back_home_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_yes.call_count, 1)
                self.assertEqual(win._stack.currentIndex(), 0)
                self.assertEqual(win.mode, MODE_TEXT)
                self.assertIsNone(win._source)
                self.assertIsNone(win._text_doc)
                self.assertEqual(win._text_pane.current_text(), "")

                # 5) 旧 worker 防污染：表格慢任务返回成功 & 文字慢任务抛出异常，返回首页后均不得污染
                win.set_mode(MODE_TABLE, auto_recognize=False)
                slow_flags["table"] = True
                win.load_bgr_image(_fake_image(), display_name="慢表.png", auto_recognize=True)
                self.assertTrue(table_started.wait(timeout=2.0))
                self.assertTrue(win.return_to_home())
                table_release.set()
                self.assertTrue(_pump_until(lambda: not win._retired_workers))
                self.assertEqual(win._stack.currentIndex(), 0)
                self.assertIsNone(win._source)
                self.assertIsNone(win._doc)
                self.assertTrue(win._next_step_bar.isHidden())
                self.assertEqual(win._summary_lbl.text(), "")

                win.set_mode(MODE_TEXT, auto_recognize=False)
                slow_flags["text_fail"] = True
                win.load_bgr_image(_fake_image(), display_name="慢文异常.png", auto_recognize=True)
                self.assertTrue(text_started.wait(timeout=2.0))
                self.assertTrue(win.return_to_home())
                text_release.set()
                self.assertTrue(_pump_until(lambda: not win._retired_workers))
                self.assertEqual(win._stack.currentIndex(), 0)
                self.assertIsNone(win._source)
                self.assertIsNone(win._text_doc)
                self.assertIsNone(win._last_error_msg)
                self.assertTrue(win._error_banner.isHidden())
                self.assertTrue(win._next_step_bar.isHidden())
            finally:
                table_release.set()
                text_release.set()
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_10_open_new_file_preserves_mode_cancel_keeps_state_and_next_step_bar(self) -> None:
        """工作区「打开新文件」保留模式、取消文件框保原态；完成后底部引导条双模式统一且不遮挡不挤。"""
        fake_cb = _FakeClipboard()
        def fresh_result(idx, _roi, _cc, _prog):
            doc = _make_table_doc(tag="含提示")
            doc.cells[4].uncertain = True
            doc.structural_warnings = ["borderless_local_cell_conflicts"]
            return doc

        engine = _DualModeFakeEngine(
            table_handler=fresh_result,
            text_handler=lambda idx, _roi, _cc, _prog: _make_text_doc(f"文字任务 {idx}\n编号：0099"),
        )
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.resize(960, 620)
                win.show()
                self.app.processEvents()

                self.assertEqual(win._open_btn.text(), "打开新文件")
                self.assertEqual(win._next_open_btn.text(), "打开新文件")
                self.assertIn("拖入图片、PDF", win._next_step_lbl.text())
                self.assertIn("Ctrl+V", win._next_step_lbl.text())

                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    img1 = root / "doc_a.png"
                    img2 = root / "doc_b.png"
                    pdf2 = root / "multi_2p.pdf"
                    cv2.imwrite(str(img1), _fake_image(245))
                    cv2.imwrite(str(img2), _fake_image(235))
                    _make_two_page_fictional_pdf(pdf2)

                    # 1) 表格模式识别完成（含浅黄疑点提示与浅蓝结构提醒）：底部引导条可见且不遮挡警告和状态栏
                    self.assertTrue(win.load_file(img1, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                    self.app.processEvents()

                    self.assertFalse(win._next_step_bar.isHidden())
                    self.assertFalse(win._hint_banner.isHidden())
                    self.assertFalse(win._info_banner.isHidden())
                    # 小屏 960x620 下顶部与底部布局不越界、引导条不遮挡警告横幅与状态栏
                    self.assertLessEqual(win._export_btn.geometry().right(), win._open_btn.parentWidget().width())
                    self.assertLess(
                        win._info_banner.mapTo(win, win._info_banner.rect().bottomLeft()).y(),
                        win._next_step_bar.mapTo(win, win._next_step_bar.rect().topLeft()).y(),
                    )
                    self.assertLessEqual(
                        win._next_step_bar.mapTo(win, win._next_step_bar.rect().bottomLeft()).y(),
                        win._status_lbl.parentWidget().mapTo(win, win._status_lbl.parentWidget().rect().topLeft()).y(),
                    )

                    # 2) 编辑单元格后取消文件对话框 -> 保留原模式、原文件与修改，不弹丢弃确认
                    win._table_pane.table.item(1, 1).setText("保留中的编辑")
                    self.app.processEvents()
                    with (
                        patch.object(QFileDialog, "getOpenFileName", return_value=("", "")),
                        patch.object(QMessageBox, "warning") as mock_warn,
                    ):
                        win._open_btn.click()
                        win._next_open_btn.click()
                        self.app.processEvents()
                        self.assertEqual(mock_warn.call_count, 0)
                    self.assertEqual(win.mode, MODE_TABLE)
                    self.assertEqual(win._source.display_name, "doc_a.png")
                    self.assertEqual(win._doc.grid[1][1], "保留中的编辑")

                    # 3) 选择新文件且拒绝丢弃 -> 保留原态；确认后加载多页 PDF 且保持表格模式，960px 工具栏不溢出
                    with (
                        patch.object(QFileDialog, "getOpenFileName", return_value=(str(pdf2), "")),
                        patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no,
                    ):
                        win._next_open_btn.click()
                        self.app.processEvents()
                        self.assertEqual(mock_no.call_count, 1)
                    self.assertEqual(win._source.display_name, "doc_a.png")
                    self.assertEqual(win._doc.grid[1][1], "保留中的编辑")

                    with (
                        patch.object(QFileDialog, "getOpenFileName", return_value=(str(pdf2), "")),
                        patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_yes,
                    ):
                        win._open_btn.click()
                        self.assertEqual(mock_yes.call_count, 1)
                    self.assertTrue(_pump_until(lambda: win._source is not None and win._source.display_name == "multi_2p.pdf" and not win._is_running))
                    self.app.processEvents()
                    self.assertEqual(win.mode, MODE_TABLE)
                    self.assertFalse(win._page_nav.isHidden())
                    self.assertLessEqual(win._export_btn.geometry().right(), win._open_btn.parentWidget().width())

                    # 4) 切到纯文字模式 -> 完成后底部引导条同样显示 -> 通过底部「打开新文件」打开新图仍保持文字模式
                    self.assertTrue(win.set_mode(MODE_TEXT))
                    self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
                    self.app.processEvents()
                    self.assertFalse(win._next_step_bar.isHidden())

                    # 取消文件框保留当前文字结果
                    with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")):
                        win._next_open_btn.click()
                        self.app.processEvents()
                    self.assertEqual(win.mode, MODE_TEXT)
                    self.assertEqual(win._source.display_name, "multi_2p.pdf")

                    # 选择新图片 -> 保留纯文字模式并识别新图
                    with patch.object(QFileDialog, "getOpenFileName", return_value=(str(img2), "")):
                        win._next_open_btn.click()
                    self.assertTrue(_pump_until(lambda: win._source is not None and win._source.display_name == "doc_b.png" and not win._is_running))
                    self.assertEqual(win.mode, MODE_TEXT)
                    self.assertEqual(len(engine.text_calls), 2)
                    self.assertFalse(win._next_step_bar.isHidden())
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_11_text_mode_native_undo_redo_reset_confirm_and_incomplete_save_prompt(self) -> None:
        """RC3 需求4：纯文字保留原生撤销重做；恢复原文弹窗防误触且可 Ctrl+Z 撤回；部分复制后未完整保存提示清晰。"""
        fake_cb = _FakeClipboard()
        engine = _DualModeFakeEngine(
            text_handler=lambda idx, _roi, _cc, _prog: _make_text_doc(f"原始文本 v{idx}\n编号：00123"),
        )
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.set_mode(MODE_TEXT, auto_recognize=False)
                win.load_bgr_image(_fake_image(), display_name="纯文撤销.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
                pane = win._text_pane
                ed = pane.editor
                orig = "原始文本 v1\n编号：00123"
                self.assertEqual(pane.current_text(), orig)

                # 1) 原生输入与 Ctrl+Z / Ctrl+Y 撤销重做
                ed.setFocus()
                cur = ed.textCursor()
                cur.movePosition(QTextCursor.MoveOperation.End)
                ed.setTextCursor(cur)
                ed.insertPlainText("\n手工补充行")
                self.app.processEvents()
                edited = orig + "\n手工补充行"
                self.assertEqual(pane.current_text(), edited)
                self.assertTrue(win._text_doc.is_edited)
                self.assertFalse(pane._reset_btn.isHidden())

                QTest.keyClick(ed, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertEqual(pane.current_text(), orig)

                QTest.keyClick(ed, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertEqual(pane.current_text(), edited)

                # 2) 「恢复原文」防误触：拒绝时保留编辑；确认后恢复原文，且可按 Ctrl+Z 撤回恢复！
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
                    pane._reset_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_no.call_count, 1)
                self.assertEqual(pane.current_text(), edited)

                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_yes:
                    pane._reset_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_yes.call_count, 1)
                self.assertEqual(pane.current_text(), orig)
                self.assertFalse(win._text_doc.is_edited)

                # 恢复原文后按 Ctrl+Z 可撤销恢复，回到 edited
                QTest.keyClick(ed, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertEqual(pane.current_text(), edited)
                self.assertTrue(win._text_doc.is_edited)
                self.assertTrue(win._text_doc.has_unsaved_edits())

                # 3) 仅复制选中片段不清除未保存标志，并优化未完整保存提示文案
                sel_cur = ed.textCursor()
                sel_cur.setPosition(0)
                sel_cur.setPosition(4, QTextCursor.MoveMode.KeepAnchor)
                ed.setTextCursor(sel_cur)
                self.assertTrue(win.copy_text_selection(interactive=True))
                self.assertTrue(win._text_doc.has_unsaved_edits())
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_unsaved:
                    self.assertFalse(win.return_to_home())
                    self.assertEqual(mock_unsaved.call_count, 1)
                    self.assertIn("选中片段", mock_unsaved.call_args.args[2])
                    self.assertIn("复制全部", mock_unsaved.call_args.args[2])

                # 4) 重新识别得到新结果后，原生撤销栈已清空
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: len(engine.text_calls) == 2 and not win._is_running))
                self.assertFalse(ed.document().isUndoAvailable())
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_12_rc4_dual_mode_memory_preservation_roi_undo_shortcuts_and_late_isolation(self) -> None:
        """RC4 需求1+5：同源同页双模式分别保留结果/手改/撤销/ROI/未保存标记与确认绑定，防迟到覆盖，保留 RC3 重试保护，快捷键与禁用提示一致。"""
        fake_cb = _FakeClipboard()
        slow_started = threading.Event()
        slow_release = threading.Event()
        step = {"table": "broken_ok", "text": "ok"}

        def _table_handler(idx, roi, cc, prog):
            mode = step["table"]
            if mode == "broken_ok":
                return _make_table_doc(tag=f"tb{idx}", structural_error="wired_grid_text_loss")
            if mode == "fail":
                raise RuntimeError("模拟表格重试失败")
            if mode == "slow_late":
                slow_started.set()
                slow_release.wait(timeout=5.0)
                return _make_table_doc(tag="迟到覆盖表格")
            return _make_table_doc(tag=f"tb{idx}")

        def _text_handler(idx, roi, cc, prog):
            if step["text"] == "fail":
                raise RuntimeError("模拟文字重试失败")
            return _make_text_doc(f"文字版本-{idx}\n编号：00123")

        engine = _DualModeFakeEngine(table_handler=_table_handler, text_handler=_text_handler)
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.show()
                # 1) 表格模式：建立带 ROI_table 的有效异常表 -> 手改 -> 确认
                win.load_bgr_image(_fake_image(), display_name="双模式同页.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                roi_table = [12, 16, 200, 140]
                win._canvas.manualRoiSelected.emit(roi_table)
                self.assertTrue(_pump_until(lambda: win._last_manual_roi == roi_table and not win._is_running))
                self.assertEqual(len(engine.table_calls), 2)
                table_doc_ref = win._doc
                assert table_doc_ref is not None

                win._table_pane.table.item(1, 1).setText("表格独有修改")
                self.app.processEvents()
                win._confirm_risk_btn.click()
                self.app.processEvents()
                self.assertTrue(win._is_current_doc_confirmed())
                self.assertTrue(win._table_pane.can_undo())

                # 2) 切到文字模式：不弹窗；文字首次整页识别（不借用表格 ROI）；再画 ROI_text 并手改
                with patch.object(QMessageBox, "warning") as mock_warn:
                    self.assertTrue(win.set_mode(MODE_TEXT))
                    self.assertEqual(mock_warn.call_count, 0)
                self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
                self.assertEqual(len(engine.text_calls), 1)
                self.assertIsNone(engine.text_calls[0]["manual_roi"])
                self.assertIsNone(win._canvas.active_roi)

                roi_text = [40, 44, 280, 190]
                win._canvas.manualRoiSelected.emit(roi_text)
                self.assertTrue(_pump_until(lambda: win._last_manual_roi == roi_text and not win._is_running))
                self.assertEqual(len(engine.text_calls), 2)
                ed = win._text_pane.editor
                ed.setFocus()
                cur = ed.textCursor()
                cur.movePosition(QTextCursor.MoveOperation.End)
                ed.setTextCursor(cur)
                ed.insertPlainText("\n文字独有修改")
                self.app.processEvents()
                text_edited = win._text_pane.current_text()
                self.assertIn("文字独有修改", text_edited)
                self.assertTrue(win._text_pane.can_undo())

                # 未选中文字时复制选中按钮禁用且有明确中文提示
                self.assertFalse(win._copy_text_sel_btn.isEnabled())
                self.assertIn("拖选", win._copy_text_sel_btn.toolTip())

                # 3) 切回表格模式：不重复识别，保留结果/手改/撤销栈/ROI_table/确认绑定
                self.assertTrue(win.set_mode(MODE_TABLE))
                self.app.processEvents()
                self.assertEqual(len(engine.table_calls), 2)
                self.assertIs(win._doc, table_doc_ref)
                self.assertEqual(win._doc.grid[1][1], "表格独有修改")
                self.assertEqual(win._last_manual_roi, roi_table)
                self.assertEqual(win._canvas.active_roi, roi_table)
                self.assertTrue(win._table_pane.can_undo())
                self.assertTrue(win._is_current_doc_confirmed())

                # 表格撤销/重做仍有效
                self.assertTrue(win._table_pane.undo())
                self.assertNotEqual(win._doc.grid[1][1], "表格独有修改")
                self.assertTrue(win._table_pane.redo())
                self.assertEqual(win._doc.grid[1][1], "表格独有修改")

                # 4) RC3 重试保护 + 不影响文字模式：表格重跑失败时保留表格一切，文字也原封不动
                step["table"] = "fail"
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    self.assertTrue(win.start_recognition(manual_roi=[20, 20, 150, 120]))
                self.assertTrue(_pump_until(lambda: not win._is_running))
                self.assertIs(win._doc, table_doc_ref)
                self.assertEqual(win._doc.grid[1][1], "表格独有修改")
                self.assertEqual(win._last_manual_roi, roi_table)
                self.assertTrue(win._is_current_doc_confirmed())

                # 5) 迟到覆盖防护：表格慢重跑进行中切去文字模式，放行旧任务绝不覆盖任何模式
                step["table"] = "slow_late"
                slow_started.clear()
                slow_release.clear()
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(slow_started.wait(timeout=2.0))
                self.assertTrue(win.set_mode(MODE_TEXT))
                slow_release.set()
                self.assertTrue(_pump_until(lambda: not win._retired_workers))
                self.assertEqual(win.mode, MODE_TEXT)
                self.assertEqual(len(engine.text_calls), 2, "切回文字模式不得重复识别")
                self.assertEqual(win._text_pane.current_text(), text_edited)
                self.assertEqual(win._last_manual_roi, roi_text)
                self.assertEqual(win._canvas.active_roi, roi_text)
                self.assertEqual(win._table_state.doc.grid[1][1], "表格独有修改")

                # 6) 快捷键一致性：即使焦点不在纯文字编辑器（如点完工具栏按钮后），主窗口 Ctrl+Z / Ctrl+Shift+Z 仍可撤销/重做纯文字
                win._back_home_btn.setFocus()
                self.app.processEvents()
                QTest.keyClick(win._back_home_btn, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertNotIn("文字独有修改", win._text_pane.current_text())
                QTest.keyClick(
                    win._back_home_btn,
                    Qt.Key.Key_Z,
                    Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
                )
                self.app.processEvents()
                self.assertEqual(win._text_pane.current_text(), text_edited)

                # 仅复制全部纯文字后，纯文字已干净但保留的表格仍有未保存修改 -> 关闭仍弹窗保护
                win._copy_text_all_btn.click()
                self.app.processEvents()
                self.assertFalse(win._text_doc.has_unsaved_edits())
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_close:
                    self.assertFalse(win.close())
                    self.assertEqual(mock_close.call_count, 1)
                    self.assertIn("表格模式", mock_close.call_args.args[2])

                # 7) 仅内存：返回首页清空两模式状态；重新导入后重新识别
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    self.assertTrue(win.return_to_home())
                self.assertIsNone(win._table_state.doc)
                self.assertIsNone(win._text_state.text_doc)
                self.assertIsNone(win._table_state.manual_roi)
                self.assertIsNone(win._text_state.manual_roi)

                # Ctrl+V 在 QLineEdit（跳页框）有焦点时粘贴文本而不触发整图粘贴
                with tempfile.TemporaryDirectory() as td:
                    pdf_p = Path(td) / "shortcut_2p.pdf"
                    _make_two_page_fictional_pdf(pdf_p)
                    step["table"] = "ok"
                    win.set_mode(MODE_TABLE, auto_recognize=False)
                    self.assertTrue(win.load_file(pdf_p, page_index=0, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                    fake_cb.setText("2")
                    win._page_jump_input.setFocus()
                    win._page_jump_input.selectAll()
                    self.app.processEvents()
                    win._on_paste_shortcut()
                    self.app.processEvents()
                    self.assertEqual(win._page_jump_input.text(), "2")
                    # Esc 退出跳页编辑并还原为当前页码 "1"
                    QTest.keyClick(win._page_jump_input, Qt.Key.Key_Escape)
                    self.app.processEvents()
                    self.assertEqual(win._page_jump_input.text(), "1")
            finally:
                slow_release.set()
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())


if __name__ == "__main__":
    unittest.main(verbosity=2)
