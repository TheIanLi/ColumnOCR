# SPDX-License-Identifier: MIT
"""v0.2 GUI 三项缺陷回归测试（纯虚构数据 + 模拟慢任务，完全离线，Qt offscreen）。"""

from __future__ import annotations

import datetime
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

import numpy as np
from pypdf import PdfWriter
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QTableWidgetSelectionRange

from src.gui.main_window import ColumnOcrWindow
from src.gui.worker import MODE_TABLE, MODE_TEXT
from src.table.types import TableCell, TableDocument
from src.text_extract import TextDocument, TextLine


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


def _fake_image() -> np.ndarray:
    return np.full((240, 320, 3), 255, dtype=np.uint8)


def _make_doc(
    *,
    tag: str = "初版",
    structural_error: str | None = None,
    structural_warnings: list[str] | None = None,
    low_conf: bool = False,
) -> TableDocument:
    grid = [
        ["序号", "代号", "分值"],
        ["001", f"甲项-{tag}", "95"],
        ["002", f"乙项-{tag}", "88"],
    ]
    cells = []
    for r, row in enumerate(grid):
        for c, val in enumerate(row):
            is_unc = bool(low_conf and r == 1 and c == 1)
            cells.append(
                TableCell(
                    r0=r,
                    c0=c,
                    text=val,
                    raw_text=val,
                    confidence=0.62 if is_unc else 0.99,
                    bbox=[10 + c * 80, 10 + r * 40, 80 + c * 80, 44 + r * 40],
                    uncertain=is_unc,
                    reasons=["low_confidence"] if is_unc else [],
                )
            )
    return TableDocument(
        rows_n=3,
        cols_n=3,
        grid=grid,
        cells=cells,
        table_bbox=[8, 8, 250, 130],
        structural_warnings=list(structural_warnings or []),
        structural_error=structural_error,
        elapsed_sec=0.05,
        route_used="fake",
    )


class _ScriptedFakeEngine:
    def __init__(self, handler, text_handler=None) -> None:
        self._handler = handler
        self._text_handler = text_handler or (
            lambda idx, _roi, _cc, _prog: TextDocument(text=f"虚构文本-{idx}\n编号：001")
        )
        self.calls: list[dict] = []
        self.text_calls: list[dict] = []

    def recognize_image(
        self,
        image_bgr: np.ndarray,
        manual_roi=None,
        cancel_check=None,
        on_progress=None,
    ) -> TableDocument:
        rec = {"manual_roi": list(manual_roi) if manual_roi is not None else None}
        self.calls.append(rec)
        return self._handler(len(self.calls), manual_roi, cancel_check, on_progress)

    def recognize_pdf_page(
        self,
        pdf_path,
        page_index: int = 0,
        preloaded_bgr=None,
        manual_roi=None,
        cancel_check=None,
        on_progress=None,
    ) -> TableDocument:
        rec = {"page_index": page_index, "manual_roi": list(manual_roi) if manual_roi is not None else None}
        self.calls.append(rec)
        return self._handler(len(self.calls), manual_roi, cancel_check, on_progress)

    def recognize_text_image(
        self,
        image_bgr: np.ndarray,
        manual_roi=None,
        cancel_check=None,
        on_progress=None,
    ) -> TextDocument:
        rec = {"manual_roi": list(manual_roi) if manual_roi is not None else None}
        self.text_calls.append(rec)
        return self._text_handler(len(self.text_calls), manual_roi, cancel_check, on_progress)


class _MemClipboard:
    def __init__(self) -> None:
        self._text = ""

    def setText(self, text: str) -> None:
        self._text = text

    def text(self) -> str:
        return self._text


def _make_blank_pdf(out_path: Path, pages: int = 2) -> None:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=320, height=240)
    with out_path.open("wb") as f:
        writer.write(f)


class TestV02GuiRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_01_severe_broken_blocks_all_outputs_and_low_conf_stays_usable(self) -> None:
        """缺陷1 + RC3 门禁：无有效表/空白表全面禁用；未确认异常表非交互与拒绝确认均拦截；普通低置信度仍可正常复制/导出。"""
        empty_doc = TableDocument(rows_n=0, cols_n=0, grid=[], structural_error="no_ocr_text")
        blank_doc = TableDocument(rows_n=2, cols_n=2, grid=[["", "  "], ["", ""]], structural_error=None)
        broken_doc = _make_doc(tag="异常", structural_error="wired_grid_text_loss")
        low_conf_doc = _make_doc(
            tag="低置信",
            structural_error=None,
            structural_warnings=["borderless_local_cell_conflicts"],
            low_conf=True,
        )
        docs = [empty_doc, blank_doc, broken_doc, low_conf_doc]
        engine = _ScriptedFakeEngine(lambda idx, _roi, _cc, _prog: docs[idx - 1])
        win = ColumnOcrWindow(engine=engine)
        try:
            cb = QApplication.clipboard()
            assert cb is not None
            sentinel = "ORIGINAL_CLIPBOARD_KEEP_ME_12345"
            cb.setText(sentinel)

            # 0) 无有效表 (0x0) 与全空白表 -> 全部按钮/菜单/确认入口均禁用，不弹窗直接拦截
            win.load_bgr_image(_fake_image(), display_name="虚构空表.png", auto_recognize=True)
            self.assertTrue(_pump_until(lambda: win._doc is empty_doc and not win._is_running))
            pane = win._table_pane
            self.assertFalse(win._copy_all_btn.isEnabled())
            self.assertFalse(win._export_btn.isEnabled())
            self.assertTrue(win._confirm_risk_btn.isHidden())
            self.assertFalse(pane._copy_sel_btn.isEnabled())
            self.assertFalse(win.copy_whole_table(interactive=True))
            self.assertEqual(cb.text(), sentinel)

            win.start_recognition(manual_roi=None)
            self.assertTrue(_pump_until(lambda: win._doc is blank_doc and not win._is_running))
            self.assertFalse(win._copy_all_btn.isEnabled())
            self.assertFalse(win._export_btn.isEnabled())
            self.assertTrue(all(not b.isEnabled() for b in pane._col_buttons))
            self.assertFalse(pane._copy_sel_btn.isEnabled())
            pane.table.setCurrentCell(0, 0)
            menu_b, actions_b = pane._build_context_menu()
            self.assertFalse(actions_b["copy_sel"].isEnabled())
            self.assertFalse(actions_b["copy_col"].isEnabled())
            self.assertFalse(actions_b["copy_all"].isEnabled())
            menu_b.deleteLater()
            self.assertEqual(cb.text(), sentinel)

            # 1) 有可用表格但存在严重结构异常 -> 顶部显眼确认按钮；未确认前非交互与拒绝确认均拦截
            win.start_recognition(manual_roi=None)
            self.assertTrue(_pump_until(lambda: win._doc is broken_doc and not win._is_running))
            self.assertFalse(win._error_banner.isHidden())
            self.assertFalse(win._confirm_risk_btn.isHidden())
            self.assertEqual(win._confirm_risk_btn.text(), "我已核对，允许复制和导出")

            # 非交互调用绝不绕过、不弹窗、剪贴板保持原样
            with patch.object(QMessageBox, "warning") as mock_warn:
                self.assertFalse(pane.copy_column(1, interactive=False))
                self.assertFalse(pane.copy_selection(interactive=False))
                self.assertFalse(pane.copy_whole_table(interactive=False))
                self.assertFalse(win.copy_column(1, interactive=False))
                self.assertFalse(win.copy_selection(interactive=False))
                self.assertFalse(win.copy_whole_table(interactive=False))
                with tempfile.TemporaryDirectory() as td:
                    out_xlsx = Path(td) / "blocked.xlsx"
                    self.assertIsNone(win.export_excel_to_path(out_xlsx, interactive=False))
                    self.assertFalse(out_xlsx.exists())
                self.assertEqual(mock_warn.call_count, 0)
            self.assertEqual(cb.text(), sentinel)

            # 未确认时所有交互入口点击若拒绝确认（No）均拦截且剪贴板保持原样
            pane.table.setFocus()
            pane.table.setCurrentCell(1, 1)
            pane.table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 2, 2), True)
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
                self.assertFalse(pane.copy_column(1, interactive=True))
                self.assertFalse(pane.copy_selection(interactive=True))
                self.assertFalse(pane.copy_whole_table(interactive=True))
                QTest.keyClick(pane.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                for key in ("copy_sel", "copy_col", "copy_all"):
                    m, acts = pane._build_context_menu()
                    with (
                        patch.object(pane, "_build_context_menu", return_value=(m, acts)),
                        patch.object(m, "exec", return_value=acts[key]),
                    ):
                        pane._show_context_menu(pane.table.viewport().rect().center())
                    m.deleteLater()
                with tempfile.TemporaryDirectory() as td:
                    out_xlsx2 = Path(td) / "blocked_no.xlsx"
                    self.assertIsNone(win.export_excel_to_path(out_xlsx2, interactive=True))
                    self.assertFalse(out_xlsx2.exists())
                self.assertEqual(mock_no.call_count, 8)
            self.assertEqual(cb.text(), sentinel)
            self.assertFalse(win._is_current_doc_confirmed())

            # 3) 普通低置信度（非严重结构异常）仍可正常使用全部输出入口
            win.start_recognition(manual_roi=None)
            self.assertTrue(_pump_until(lambda: win._doc is low_conf_doc and not win._is_running))
            self.assertTrue(win._confirm_risk_btn.isHidden())

            self.assertTrue(win._copy_all_btn.isEnabled())
            self.assertTrue(win._export_btn.isEnabled())
            self.assertTrue(all(b.isEnabled() for b in pane._col_buttons))
            self.assertTrue(pane._copy_sel_btn.isEnabled())

            pane.table.setCurrentCell(1, 1)
            menu2, actions2 = pane._build_context_menu()
            self.assertTrue(actions2["copy_sel"].isEnabled())
            self.assertTrue(actions2["copy_col"].isEnabled())
            self.assertTrue(actions2["copy_all"].isEnabled())
            menu2.deleteLater()

            # 点击单列按钮复制第 2 列
            pane._col_buttons[1].click()
            self.app.processEvents()
            self.assertEqual(cb.text(), "代号\r\n甲项-低置信\r\n乙项-低置信")

            # Ctrl+C 复制选区
            pane.table.clearSelection()
            pane.table.setCurrentCell(1, 1)
            QTest.keyClick(pane.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
            self.app.processEvents()
            self.assertEqual(cb.text(), "甲项-低置信")

            # 右键菜单在普通低置信度下仍可用
            m_ok, acts_ok = pane._build_context_menu()
            with (
                patch.object(pane, "_build_context_menu", return_value=(m_ok, acts_ok)),
                patch.object(m_ok, "exec", return_value=acts_ok["copy_all"]),
            ):
                pane._show_context_menu(pane.table.viewport().rect().center())
            m_ok.deleteLater()
            self.assertIn("乙项-低置信", cb.text())

            # 整表复制与导出 Excel 均可用
            self.assertTrue(win.copy_whole_table(interactive=False))
            self.assertIn("乙项-低置信", cb.text())
            with tempfile.TemporaryDirectory() as td:
                out_ok = Path(td) / "low_conf_ok.xlsx"
                self.assertEqual(win.export_excel_to_path(out_ok, interactive=False), out_ok)
                self.assertTrue(out_ok.is_file())
        finally:
            win.close()
            _pump_until(lambda: not win._all_workers())

    def test_02_edit_then_rerun_or_manual_roi_confirms_before_overwrite(self) -> None:
        """缺陷2：修改单元格后重新识别或手动框选需确认；拒绝时保留修改且不启动任务。"""
        engine = _ScriptedFakeEngine(lambda idx, _roi, _cc, _prog: _make_doc(tag=f"v{idx}"))
        win = ColumnOcrWindow(engine=engine)
        try:
            win.load_bgr_image(_fake_image(), display_name="虚构编辑表.png", auto_recognize=True)
            self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
            self.assertEqual(len(engine.calls), 1)

            # 修改单元格
            item = win._table_pane.table.item(1, 1)
            assert item is not None
            item.setText("手工订正值")
            self.app.processEvents()
            assert win._doc is not None
            self.assertTrue(win._doc.has_unsaved_edits())
            self.assertEqual(win._doc.grid[1][1], "手工订正值")

            # 1) 重新识别被拒绝 -> 保留修改，不启动任务
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_warn:
                win._rerun_btn.click()
                self.app.processEvents()
                self.assertEqual(mock_warn.call_count, 1)
            self.assertFalse(win._is_running)
            self.assertIsNone(win._active_worker)
            self.assertEqual(len(engine.calls), 1)
            self.assertEqual(win._doc.grid[1][1], "手工订正值")
            self.assertEqual(win._table_pane.table.item(1, 1).text(), "手工订正值")

            # 2) 手动框选被拒绝 -> 保留修改，不启动任务，不改写 _last_manual_roi
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_warn:
                win._canvas.manualRoiSelected.emit([12, 16, 180, 140])
                self.app.processEvents()
                self.assertEqual(mock_warn.call_count, 1)
            self.assertFalse(win._is_running)
            self.assertIsNone(win._active_worker)
            self.assertEqual(len(engine.calls), 1)
            self.assertIsNone(win._last_manual_roi)
            self.assertEqual(win._doc.grid[1][1], "手工订正值")
            self.assertEqual(win._table_pane.table.item(1, 1).text(), "手工订正值")

            # 3) 确认放弃后 -> 正常按手动框选启动并覆盖为新结果
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_warn:
                win._canvas.manualRoiSelected.emit([12, 16, 180, 140])
                self.assertEqual(mock_warn.call_count, 1)
            self.assertTrue(_pump_until(lambda: len(engine.calls) == 2 and not win._is_running))
            self.assertEqual(engine.calls[1]["manual_roi"], [12, 16, 180, 140])
            self.assertEqual(win._doc.grid[1][1], "甲项-v2")
            self.assertFalse(win._doc.has_unsaved_edits())

            # 4) 未修改时重新识别 -> 不弹窗直接启动
            with patch.object(QMessageBox, "warning") as mock_warn:
                win._rerun_btn.click()
                self.assertTrue(_pump_until(lambda: len(engine.calls) == 3 and not win._is_running))
                self.assertEqual(mock_warn.call_count, 0)
        finally:
            win.close()
            _pump_until(lambda: not win._all_workers())

    def test_03_close_while_running_waits_async_nonblocking_no_duplicate_prompt(self) -> None:
        """缺陷3：识别中关闭窗口异步等待线程结束、不阻塞 UI、不重复提示、等待全部线程结束。"""
        started_1 = threading.Event()
        release_1 = threading.Event()
        started_2 = threading.Event()
        release_2 = threading.Event()

        def _handler(idx, _roi, _cc, _prog):
            if idx == 1:
                return _make_doc(tag="初版")
            if idx == 2:
                started_1.set()
                release_1.wait(timeout=5.0)
                return _make_doc(tag="慢任务1")
            started_2.set()
            release_2.wait(timeout=5.0)
            return _make_doc(tag="慢任务2")

        engine = _ScriptedFakeEngine(_handler)
        win = ColumnOcrWindow(engine=engine)
        win.load_bgr_image(_fake_image(), display_name="虚构慢任务.png", auto_recognize=True)
        self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))

        # 编辑单元格制造未保存状态
        win._table_pane.table.item(1, 1).setText("未保存内容")
        self.app.processEvents()
        self.assertTrue(win._doc.has_unsaved_edits())

        # 启动慢任务 1（跳过本次启动确认，保留旧 doc 的未保存状态）
        finished_order: list[str] = []
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(win.start_recognition(manual_roi=None))
        self.assertTrue(started_1.wait(timeout=2.0))
        w1 = win._active_worker
        assert w1 is not None
        w1.finished.connect(lambda: finished_order.append("w1"))

        # 取消慢任务 1（退入 retired）并启动慢任务 2，验证需等待全部线程
        win.cancel_recognition()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(win.start_recognition(manual_roi=None))
        w2 = win._active_worker
        assert w2 is not None
        w2.finished.connect(lambda: finished_order.append("w2"))

        # 先拒绝关闭：不取消、不进入 closing
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
            self.assertFalse(win.close())
            self.assertEqual(mock_no.call_count, 1)
            self.assertFalse(win._closing)
            self.assertFalse(w2.is_cancelled())

        # 确认关闭：立即返回（不阻塞）、只提示一次、再次点击关闭不重复提醒
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_yes:
            t0 = time.monotonic()
            closed_now = win.close()
            elapsed = time.monotonic() - t0
            self.assertFalse(closed_now)
            self.assertLess(elapsed, 0.25, "closeEvent 不得阻塞 GUI 主线程")
            self.assertTrue(win._closing)
            self.assertTrue(w1.is_cancelled())
            self.assertTrue(w2.is_cancelled())
            self.assertEqual(mock_yes.call_count, 1)

            # 关闭等待期间再次点击关闭 -> 绝不重复提示
            self.assertFalse(win.close())
            self.assertEqual(mock_yes.call_count, 1)

            # 验证等待期间事件循环保持活跃（界面不卡死）
            ticks = 0

            def _tick() -> None:
                nonlocal ticks
                ticks += 1

            timer = QTimer()
            timer.timeout.connect(_tick)
            timer.start(20)
            self.assertTrue(_pump_until(lambda: ticks >= 4, timeout_sec=1.0))
            timer.stop()
            self.assertFalse(win._close_accepted)

            # 放行慢任务 1（之后慢任务 2 拿到锁看到 cancel 立即退出）
            release_2.set()
            release_1.set()
            self.assertTrue(_pump_until(lambda: win._close_accepted, timeout_sec=3.0))
            self.assertEqual(win._all_workers(), [])
            self.assertEqual(set(finished_order), {"w1", "w2"})
            # 最终自动关闭也不重复提示
            self.assertEqual(mock_yes.call_count, 1)

    def test_04_subprocess_close_over_1500ms_exits_zero_no_sigabrt(self) -> None:
        """缺陷3端到端验证：识别耗时超过原 1500ms 阈值时关闭窗口，进程正常退出 0（非 134）。"""
        script = r"""
import os, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from src.gui.main_window import ColumnOcrWindow
from src.table.types import TableDocument

class SlowEngine:
    def recognize_image(self, image_bgr, manual_roi=None, cancel_check=None, on_progress=None):
        # 故意持续 1.85 秒不立即响应 cancel_check，超过旧版 closeEvent 的 1500ms wait
        time.sleep(1.85)
        return TableDocument(rows_n=2, cols_n=2, grid=[["列1", "列2"], ["值1", "值2"]])

app = QApplication([])
win = ColumnOcrWindow(engine=SlowEngine())
win.show()
win.load_bgr_image(np.full((120, 160, 3), 255, dtype=np.uint8), display_name="慢任务.png", auto_recognize=True)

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
print(f"OK ticks={len(ticks)}")
"""
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        proc = subprocess.run(
            [sys.executable, "-c", script],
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
        self.assertIn("OK ticks=", proc.stdout)
        self.assertNotIn("Destroyed while thread is still running", proc.stderr)

    def test_05_manual_confirmation_all_entries_binding_formula_and_partial_copy(self) -> None:
        """RC3 需求1：未确认点击弹窗确认后立即执行原操作一次；编辑不自动确认；换源/页/模式/新结果不继承；保留公式提示与部分复制未保存保护。"""
        fake_cb = _MemClipboard()
        multi_err = (
            "bottom_edge_cropped_near_text(ext_px=18,med_rh=40.0); "
            "orphaned_aligned_row_below_table(boxes=2); "
            "header_declared_count_mismatch(declared=8,actual=3)"
        )

        def _make_formula_broken(tag: str) -> TableDocument:
            doc = _make_doc(tag=tag, structural_error=multi_err, low_conf=True)
            doc.grid[1][2] = "=SUM(A1:A2)"
            doc.original_grid[1][2] = "=SUM(A1:A2)"
            doc._saved_grid_snapshot[1][2] = "=SUM(A1:A2)"
            doc.cells[5].text = "=SUM(A1:A2)"
            return doc

        engine = _ScriptedFakeEngine(lambda idx, _roi, _cc, _prog: _make_formula_broken(f"r{idx}"))
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.load_bgr_image(_fake_image(), display_name="多重异常.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))

                # 1) 多重严重问题全部展示在红色横幅中
                err_txt = win._error_lbl.text()
                self.assertIn("共 3 项", err_txt)
                self.assertIn("裁切", err_txt)
                self.assertIn("遗漏的数据行", err_txt)
                self.assertIn("标题标注共 8 行", err_txt)
                self.assertFalse(win._confirm_risk_btn.isHidden())
                self.assertFalse(win._hint_banner.isHidden())

                # 2) 编辑单元格绝不自动确认
                win._table_pane.table.item(1, 1).setText("编辑不确认")
                self.app.processEvents()
                self.assertTrue(win._doc.has_unsaved_edits())
                self.assertFalse(win._is_current_doc_confirmed())
                self.assertFalse(win.copy_whole_table(interactive=False))

                # 3) 未确认点击单列复制 -> 确认弹窗 + 公式前缀提示（选 Yes）-> 立即执行复制且不清除未保存标志
                win._table_pane.table.setCurrentCell(1, 2)
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_warn:
                    win._table_pane._col_buttons[2].click()
                    self.app.processEvents()
                    # 第1次：结构风险确认；第2次：公式前缀提示
                    self.assertEqual(mock_warn.call_count, 2)
                    self.assertIn("核对确认", mock_warn.call_args_list[0].args[1])
                    self.assertIn("公式前缀", mock_warn.call_args_list[1].args[1])
                self.assertTrue(win._is_current_doc_confirmed())
                self.assertIn("=SUM(A1:A2)", fake_cb.text())
                self.assertTrue(win._doc.has_unsaved_edits(), "单列部分复制不得清除未保存标志")
                self.assertTrue(win._partial_copied_since_edit)

                # 优化未完整保存提示：提示语明确指出刚才仅部分复制、尚未复制整表或导出 Excel
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_unsaved:
                    self.assertFalse(win.return_to_home())
                    self.assertEqual(mock_unsaved.call_count, 1)
                    self.assertIn("仅复制了单列或选区", mock_unsaved.call_args.args[2])
                    self.assertIn("复制整表或导出 Excel", mock_unsaved.call_args.args[2])

                # 4) 逐一验证其余未确认入口（整表、选区、Ctrl+C、右键、Excel）确认后均立即执行原操作一次，且新结果不继承确认
                # 4a) 整表复制（新结果不继承确认）
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: len(engine.calls) == 2 and not win._is_running))
                self.assertFalse(win._is_current_doc_confirmed(), "新识别结果不得继承旧确认")
                fake_cb.setText("")
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_warn:
                    win._copy_all_btn.click()
                    self.app.processEvents()
                    self.assertEqual(mock_warn.call_count, 2)  # 确认 + 公式提示
                self.assertTrue(win._is_current_doc_confirmed())
                self.assertIn("甲项-r2", fake_cb.text())

                # 4b) Ctrl+C（新结果不继承）
                self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: len(engine.calls) == 3 and not win._is_running))
                self.assertFalse(win._is_current_doc_confirmed())
                fake_cb.setText("")
                win._table_pane.table.setFocus()
                win._table_pane.table.clearSelection()
                win._table_pane.table.setCurrentCell(1, 1)
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_warn:
                    QTest.keyClick(win._table_pane.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
                    self.app.processEvents()
                    self.assertEqual(mock_warn.call_count, 1)
                self.assertTrue(win._is_current_doc_confirmed())
                self.assertEqual(fake_cb.text(), "甲项-r3")

                # 4c) 右键菜单（新结果不继承）
                self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: len(engine.calls) == 4 and not win._is_running))
                self.assertFalse(win._is_current_doc_confirmed())
                fake_cb.setText("")
                win._table_pane.table.setCurrentCell(2, 1)
                m, acts = win._table_pane._build_context_menu()
                with (
                    patch.object(win._table_pane, "_build_context_menu", return_value=(m, acts)),
                    patch.object(m, "exec", return_value=acts["copy_sel"]),
                    patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_warn,
                ):
                    win._table_pane._show_context_menu(win._table_pane.table.viewport().rect().center())
                    self.assertEqual(mock_warn.call_count, 1)
                m.deleteLater()
                self.assertTrue(win._is_current_doc_confirmed())
                self.assertEqual(fake_cb.text(), "乙项-r4")

                # 4d) 导出 Excel（通过对话框入口，确认后立即执行导出一次）
                self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: len(engine.calls) == 5 and not win._is_running))
                self.assertFalse(win._is_current_doc_confirmed())
                with tempfile.TemporaryDirectory() as td:
                    out_path = Path(td) / "confirmed_once.xlsx"
                    with (
                        patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_warn,
                        patch.object(QFileDialog, "getSaveFileName", return_value=(str(out_path), "Excel 文件 (*.xlsx)")),
                    ):
                        exported = win.export_excel_dialog()
                        self.assertEqual(mock_warn.call_count, 1)
                    self.assertEqual(exported, out_path)
                    self.assertTrue(out_path.is_file())
                    self.assertTrue(win._is_current_doc_confirmed())

                    # 5) 换文件、换页、换模式均不继承确认
                    pdf_path = Path(td) / "two_pages.pdf"
                    _make_blank_pdf(pdf_path, pages=2)
                    self.assertTrue(win.load_file(pdf_path, page_index=0, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: len(engine.calls) == 6 and not win._is_running))
                    self.assertFalse(win._is_current_doc_confirmed())
                    win._confirm_risk_btn.click()
                    self.app.processEvents()
                    self.assertTrue(win._is_current_doc_confirmed())
                    self.assertTrue(win._error_banner.isHidden())

                    # 换页不继承
                    win.switch_pdf_page(1)
                    self.assertTrue(_pump_until(lambda: len(engine.calls) == 7 and not win._is_running))
                    self.assertFalse(win._is_current_doc_confirmed())
                    win._confirm_risk_btn.click()
                    self.assertTrue(win._is_current_doc_confirmed())
                    confirmed_doc_p2 = win._doc

                    # RC4：同来源同页切模式再切回不重复识别；文本模式下不生效，切回同一有效结果保留绑定，重识产生新结果不继承
                    self.assertTrue(win.set_mode(MODE_TEXT))
                    self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
                    self.assertFalse(win._is_current_doc_confirmed())
                    self.assertTrue(win.set_mode(MODE_TABLE))
                    self.app.processEvents()
                    self.assertEqual(len(engine.calls), 7, "同页切回表格模式不得重复识别")
                    self.assertIs(win._doc, confirmed_doc_p2)
                    self.assertTrue(win._is_current_doc_confirmed(), "同一有效结果应保留其绑定确认")

                    # 重新识别得到新结果后绝不继承旧确认
                    self.assertTrue(win.start_recognition(manual_roi=None))
                    self.assertTrue(_pump_until(lambda: len(engine.calls) == 8 and not win._is_running))
                    self.assertIsNot(win._doc, confirmed_doc_p2)
                    self.assertFalse(win._is_current_doc_confirmed())
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_06_same_context_rerun_preserves_state_and_blocks_late_cross_source(self) -> None:
        """RC3 需求2：同文件同页同模式重跑失败/空结果/取消保留上次有效结果、手改、确认与原范围；换页/换源旧任务绝不串用。"""
        slow_started = threading.Event()
        slow_release = threading.Event()
        script_mode = {"step": "ok_broken"}

        def _table_handler(idx, roi, cc, prog):
            mode = script_mode["step"]
            if mode == "ok_broken":
                return _make_doc(tag=f"有效-{idx}", structural_error="wired_grid_text_loss")
            if mode == "fail":
                raise RuntimeError("模拟重跑失败")
            if mode == "empty":
                return TableDocument(rows_n=0, cols_n=0, grid=[], structural_error="no_ocr_text")
            if mode == "cancel":
                slow_started.set()
                slow_release.wait(timeout=5.0)
                return _make_doc(tag="被取消的新结果")
            if mode == "slow_page1":
                slow_started.set()
                slow_release.wait(timeout=5.0)
                return _make_doc(tag="旧页迟到结果")
            return _make_doc(tag=f"正常-{idx}")

        def _text_handler(idx, roi, cc, prog):
            mode = script_mode["step"]
            if mode == "text_ok":
                return TextDocument(text=f"有效文字-{idx}\n编号：001")
            if mode == "text_fail":
                raise RuntimeError("文字重跑失败")
            if mode == "text_empty":
                return TextDocument(text="   ")
            return TextDocument(text=f"文字-{idx}")

        engine = _ScriptedFakeEngine(_table_handler, text_handler=_text_handler)
        win = ColumnOcrWindow(engine=engine)
        try:
            # 1) 表格模式：建立有效结果 + 局部 ROI + 手动修改 + 人工确认
            win.load_bgr_image(_fake_image(), display_name="同源保留.png", auto_recognize=True)
            self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
            orig_roi = [15, 20, 220, 160]
            win._canvas.manualRoiSelected.emit(orig_roi)
            self.assertTrue(_pump_until(lambda: win._last_manual_roi == orig_roi and not win._is_running))
            saved_doc = win._doc
            assert saved_doc is not None
            win._table_pane.table.item(1, 1).setText("重要手工值")
            self.app.processEvents()
            win._confirm_risk_btn.click()
            self.app.processEvents()
            self.assertTrue(win._is_current_doc_confirmed())
            self.assertEqual(win._canvas.active_roi, orig_roi)

            # 1a) 重跑失败 -> 保留上次有效结果、手改、确认、原范围并明确提示
            script_mode["step"] = "fail"
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                win._canvas.manualRoiSelected.emit([180, 140, 300, 220])
            self.assertTrue(_pump_until(lambda: not win._is_running))
            self.assertIs(win._doc, saved_doc)
            self.assertEqual(win._doc.grid[1][1], "重要手工值")
            self.assertTrue(win._is_current_doc_confirmed())
            self.assertEqual(win._last_manual_roi, orig_roi)
            self.assertEqual(win._canvas.active_roi, orig_roi)
            self.assertFalse(win._info_banner.isHidden())
            self.assertIn("已保留上次有效结果", win._info_lbl.text())

            # 1b) 重跑返回无有效表格 (0x0) -> 同样全部保留并明确提示
            script_mode["step"] = "empty"
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                win._rerun_btn.click()
            self.assertTrue(_pump_until(lambda: not win._is_running))
            self.assertIs(win._doc, saved_doc)
            self.assertEqual(win._doc.grid[1][1], "重要手工值")
            self.assertTrue(win._is_current_doc_confirmed())
            self.assertEqual(win._last_manual_roi, orig_roi)
            self.assertIn("未找到有效表格", win._info_lbl.text())

            # 1c) 重跑中途取消 -> 同样全部保留并明确提示（且繁忙时禁用输出）
            script_mode["step"] = "cancel"
            slow_started.clear()
            slow_release.clear()
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                win._canvas.manualRoiSelected.emit([30, 30, 200, 120])
            self.assertTrue(slow_started.wait(timeout=2.0))
            self.assertFalse(win._copy_all_btn.isEnabled(), "忙碌时必须禁用复制")
            self.assertFalse(win._export_btn.isEnabled(), "忙碌时必须禁用导出")
            win._rerun_btn.click()  # 点击「取消识别」
            slow_release.set()
            self.assertTrue(_pump_until(lambda: not win._is_running and not win._retired_workers))
            self.assertIs(win._doc, saved_doc)
            self.assertEqual(win._doc.grid[1][1], "重要手工值")
            self.assertTrue(win._is_current_doc_confirmed())
            self.assertEqual(win._last_manual_roi, orig_roi)
            self.assertEqual(win._canvas.active_roi, orig_roi)
            self.assertIn("已取消本次重新识别", win._info_lbl.text())

            # 2) 纯文字模式：重跑失败与空结果均保留上次有效文字与手改
            script_mode["step"] = "text_ok"
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                self.assertTrue(win.set_mode(MODE_TEXT))
            self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
            win._text_pane.editor.setPlainText("文字手工校对 009")
            self.app.processEvents()
            saved_text_doc = win._text_doc

            script_mode["step"] = "text_fail"
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                win._rerun_btn.click()
            self.assertTrue(_pump_until(lambda: not win._is_running))
            self.assertIs(win._text_doc, saved_text_doc)
            self.assertEqual(win._text_pane.current_text(), "文字手工校对 009")
            self.assertIn("已保留上次有效结果", win._info_lbl.text())

            script_mode["step"] = "text_empty"
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                win._rerun_btn.click()
            self.assertTrue(_pump_until(lambda: not win._is_running))
            self.assertIs(win._text_doc, saved_text_doc)
            self.assertEqual(win._text_pane.current_text(), "文字手工校对 009")
            self.assertIn("未提取到有效文字", win._info_lbl.text())

            # 3) 防旧任务迟到、换页换源串用
            with tempfile.TemporaryDirectory() as td:
                pdf_path = Path(td) / "race_2p.pdf"
                _make_blank_pdf(pdf_path, pages=2)
                script_mode["step"] = "slow_page1"
                slow_started.clear()
                slow_release.clear()
                # RC4：切回表格模式保留两模式未保存修改，因此换文件 load_file 必须弹出保护确认
                self.assertTrue(win.set_mode(MODE_TABLE, auto_recognize=False))
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_switch_file:
                    self.assertTrue(win.load_file(pdf_path, page_index=0, auto_recognize=True))
                    self.assertEqual(mock_switch_file.call_count, 1)
                self.assertTrue(slow_started.wait(timeout=2.0))

                # 在第1页慢任务仍在跑时直接切到第2页
                script_mode["step"] = "normal"
                win.switch_pdf_page(1)
                slow_release.set()
                self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running and not win._retired_workers))
                self.assertEqual(win._source.page_index, 1)
                self.assertNotIn("旧页迟到", win._doc.grid[1][1])
        finally:
            slow_release.set()
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                win.close()
            _pump_until(lambda: not win._all_workers())

    def test_07_roi_scope_ux_table_undo_redo_and_compact_layout(self) -> None:
        """RC3 需求3+4：局部范围条/原图范围框/重新框选/恢复整页/框太小提示/Esc取消；表格 Ctrl+Z/Y 撤销重做（含单格还原/疑点/脏态/清栈）与 960px 布局。"""
        fake_cb = _MemClipboard()
        engine = _ScriptedFakeEngine(
            lambda idx, _roi, _cc, _prog: _make_doc(
                tag=f"u{idx}",
                structural_error="wired_grid_text_loss; orphaned_aligned_row_below_table(boxes=2)" if idx == 3 else None,
                low_conf=True,
            )
        )
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.resize(960, 620)
                win.show()
                win.load_bgr_image(_fake_image(), display_name="范围与撤销.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                self.assertTrue(win._roi_scope_bar.isHidden())
                self.assertIsNone(win._canvas.active_roi)

                # 1) 框选生效 -> 显示局部范围条 + 原图保留范围框
                roi1 = [20, 25, 240, 190]
                win._canvas.manualRoiSelected.emit(roi1)
                self.assertTrue(_pump_until(lambda: win._last_manual_roi == roi1 and not win._is_running))
                self.app.processEvents()
                self.assertFalse(win._roi_scope_bar.isHidden())
                self.assertIn("20, 25", win._roi_scope_lbl.text())
                self.assertEqual(win._canvas.active_roi, roi1)

                # 2) 点击「重新框选」-> 真实在画布上拖出过小框 (<24px) 提示且保留原范围框 -> 按 Esc 取消框选仍保留原范围框
                win._reselect_roi_btn.click()
                self.app.processEvents()
                self.assertTrue(win._manual_roi_btn.isChecked())
                vp = win._canvas.viewport()
                QTest.mousePress(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(40, 40))
                QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(44, 44))
                self.app.processEvents()
                self.assertTrue(win._manual_roi_btn.isChecked(), "框选过小后应保持框选模式便于继续重拖")
                self.assertIn("过小", win._status_lbl.text())
                self.assertEqual(win._canvas.active_roi, roi1)

                QTest.keyClick(win._canvas, Qt.Key.Key_Escape)
                self.app.processEvents()
                self.assertFalse(win._manual_roi_btn.isChecked())
                self.assertIn("已取消手动框选", win._status_lbl.text())
                self.assertEqual(win._canvas.active_roi, roi1)

                # 3) 表格 Ctrl+Z / Ctrl+Y 撤销重做（含疑点恢复、单格还原、脏态）
                pane = win._table_pane
                doc = win._doc
                assert doc is not None
                self.assertEqual(doc.uncertain_cell_count, 1)
                self.assertFalse(doc.has_unsaved_edits())

                # 3a) 修改浅黄疑点单元格 (1, 1)
                pane.table.setFocus()
                pane.table.setCurrentCell(1, 1)
                pane.table.item(1, 1).setText("改后值")
                self.app.processEvents()
                self.assertEqual(doc.grid[1][1], "改后值")
                self.assertEqual(doc.uncertain_cell_count, 0)
                self.assertTrue(doc.has_unsaved_edits())
                self.assertTrue(pane.can_undo())

                # Ctrl+Z 撤销 -> 文本、疑点计数与浅黄提示恢复，脏态归零
                QTest.keyClick(pane.table, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertEqual(doc.grid[1][1], "甲项-u2")
                self.assertEqual(doc.uncertain_cell_count, 1)
                self.assertFalse(doc.has_unsaved_edits())
                self.assertFalse(win._hint_banner.isHidden())
                self.assertTrue(pane.can_redo())

                # Ctrl+Y 重做 -> 重新应用修改与脏态
                QTest.keyClick(pane.table, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertEqual(doc.grid[1][1], "改后值")
                self.assertEqual(doc.uncertain_cell_count, 0)
                self.assertTrue(doc.has_unsaved_edits())

                # 3b) 还原单格（「恢复原值」）同样可被 Ctrl+Z 撤销与 Ctrl+Y 重做
                pane._reset_current_cell()
                self.app.processEvents()
                self.assertEqual(doc.grid[1][1], "甲项-u2")
                self.assertEqual(doc.uncertain_cell_count, 1)
                self.assertFalse(doc.has_unsaved_edits())

                QTest.keyClick(pane.table, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertEqual(doc.grid[1][1], "改后值")
                self.assertTrue(doc.has_unsaved_edits())

                # 整表保存后再撤销 -> 重新变脏，重做后恢复干净
                self.assertTrue(win.copy_whole_table(interactive=False))
                self.assertFalse(doc.has_unsaved_edits())
                QTest.keyClick(pane.table, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertTrue(doc.has_unsaved_edits())
                QTest.keyClick(pane.table, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertFalse(doc.has_unsaved_edits())

                # 4) 点击「恢复整页」-> 清空局部范围框与范围条、切换新结果后清空撤销重做栈，且 960px 布局不越界
                win._restore_full_page_btn.click()
                self.assertTrue(_pump_until(lambda: len(engine.calls) == 3 and not win._is_running))
                self.app.processEvents()
                self.assertIsNone(win._last_manual_roi)
                self.assertIsNone(win._canvas.active_roi)
                self.assertTrue(win._roi_scope_bar.isHidden())
                self.assertFalse(pane.can_undo(), "切换新结果后必须清空撤销栈")
                self.assertFalse(pane.can_redo(), "切换新结果后必须清空重做栈")
                # 960px 宽度下含多重异常横幅与确认按钮也不溢出
                self.assertFalse(win._error_banner.isHidden())
                self.assertLessEqual(win._export_btn.geometry().right(), win._open_btn.parentWidget().width())
                self.assertLessEqual(
                    win._confirm_risk_btn.geometry().right(),
                    win._error_banner.width(),
                )
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_08_rc4_column_header_quick_copy_realtime_sync_wide_table_and_safety_gate(self) -> None:
        """RC4 需求2+5：列头快捷复制、宽表可滚动不挤压、表头编辑实时同步、无表头用列号、明确跳过表头与行数、统一安全门与空白表异常出口。"""
        fake_cb = _MemClipboard()

        # 1) 14 列宽表（含表头）
        wide_headers = ["序号", "代号", "分值"] + [f"科目{i}" for i in range(1, 12)]
        wide_row1 = ["001", "甲项", "95"] + [str(80 + i) for i in range(1, 12)]
        wide_row2 = ["002", "乙项", "88"] + [str(70 + i) for i in range(1, 12)]
        wide_doc = TableDocument(
            rows_n=3,
            cols_n=14,
            grid=[wide_headers, wide_row1, wide_row2],
            cells=[
                TableCell(r0=r, c0=c, text=val, raw_text=val, confidence=0.99, bbox=[10, 10, 40, 30])
                for r, row in enumerate([wide_headers, wide_row1, wide_row2])
                for c, val in enumerate(row)
            ],
        )

        # 2) 无表头纯数据表
        no_header_doc = TableDocument(
            rows_n=2,
            cols_n=3,
            grid=[["001", "测试甲", "95"], ["002", "测试乙", "88"]],
        )

        # 3) 严重结构异常 + 公式前缀表
        broken_formula_doc = _make_doc(tag="门禁", structural_error="wired_grid_text_loss")
        broken_formula_doc.grid[1][2] = "=SUM(A1:A2)"
        broken_formula_doc.original_grid[1][2] = "=SUM(A1:A2)"
        broken_formula_doc._saved_grid_snapshot[1][2] = "=SUM(A1:A2)"

        # 4) 全空白无有效表格（structural_error=None）
        blank_doc = TableDocument(rows_n=2, cols_n=2, grid=[["", " "], ["", ""]])

        docs = [wide_doc, no_header_doc, broken_formula_doc, blank_doc]
        engine = _ScriptedFakeEngine(lambda idx, _roi, _cc, _prog: docs[idx - 1])
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.resize(960, 620)
                win.show()
                win.load_bgr_image(_fake_image(), display_name="宽表测试.png", auto_recognize=True)
                self.assertTrue(_pump_until(lambda: win._doc is wide_doc and not win._is_running))
                self.app.processEvents()

                pane = win._table_pane
                hh = pane.table.horizontalHeader()

                # 宽表列复制条与表格均横向可滚动且不挤压
                self.assertEqual(len(pane._col_buttons), 14)
                self.assertEqual(pane._col_buttons[1].text(), "复制 B列·代号")
                self.assertEqual(pane.table.horizontalHeaderItem(1).text(), "B列·代号")
                self.assertTrue(_pump_until(lambda: pane._col_scroll.horizontalScrollBar().maximum() > 0, timeout_sec=1.0))
                self.assertTrue(all(b.width() >= b.sizeHint().width() - 2 for b in pane._col_buttons))
                self.assertTrue(all(pane.table.columnWidth(c) >= 76 for c in range(14)))
                self.assertFalse(pane._skip_header_on_col_copy.isHidden())
                self.assertIn("跳过前 1 行表头", pane._skip_header_on_col_copy.text())
                self.assertIn("复制 2 行", pane._skip_header_on_col_copy.text())

                # 表头编辑实时更新按钮、列头与提示；清空回退列号；Ctrl+Z 撤销同步还原
                pane.table.item(0, 1).setText("学员姓名")
                self.app.processEvents()
                self.assertEqual(pane._col_buttons[1].text(), "复制 B列·学员姓名")
                self.assertEqual(pane.table.horizontalHeaderItem(1).text(), "B列·学员姓名")

                pane.table.item(0, 1).setText("")
                self.app.processEvents()
                self.assertEqual(pane._col_buttons[1].text(), "复制 B列")
                self.assertEqual(pane.table.horizontalHeaderItem(1).text(), "B 列")

                self.assertTrue(pane.undo())
                self.app.processEvents()
                self.assertEqual(pane._col_buttons[1].text(), "复制 B列·学员姓名")
                self.assertEqual(pane.table.horizontalHeaderItem(1).text(), "B列·学员姓名")

                # 点击列头快捷复制（未勾选跳过表头 -> 含表头共 3 行；勾选后 -> 跳过前 1 行表头共 2 行）
                hh.sectionClicked.emit(1)
                self.app.processEvents()
                self.assertEqual(fake_cb.text(), "学员姓名\r\n甲项\r\n乙项")
                self.assertIn("共 3 行", win._status_lbl.text())
                self.assertIn("含表头", win._status_lbl.text())

                pane._skip_header_on_col_copy.setChecked(True)
                self.app.processEvents()
                hh.sectionClicked.emit(1)
                self.app.processEvents()
                self.assertEqual(fake_cb.text(), "甲项\r\n乙项")
                self.assertIn("共 2 行", win._status_lbl.text())
                self.assertIn("已跳过前 1 行表头", win._status_lbl.text())
                self.assertTrue(win._doc.has_unsaved_edits(), "列头复制属部分复制，不得清除未保存标记")

                # 2) 无表头表格：仅用列号，隐藏跳过表头复选框
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: win._doc is no_header_doc and not win._is_running))
                self.app.processEvents()
                self.assertEqual(pane._col_buttons[0].text(), "复制 A列")
                self.assertEqual(pane._col_buttons[1].text(), "复制 B列")
                self.assertEqual(pane.table.horizontalHeaderItem(0).text(), "A 列")
                self.assertEqual(pane.table.horizontalHeaderItem(1).text(), "B 列")
                self.assertTrue(pane._skip_header_on_col_copy.isHidden())
                hh.sectionClicked.emit(0)
                self.app.processEvents()
                self.assertEqual(fake_cb.text(), "001\r\n002")
                self.assertIn("共 2 行", win._status_lbl.text())

                # 3) 严重异常表：列头快捷复制与所有入口共享统一安全门禁（非交互拦截 / 拒绝拦截 / 确认后立即复制+公式提示）
                self.assertTrue(win.start_recognition(manual_roi=None))
                self.assertTrue(_pump_until(lambda: win._doc is broken_formula_doc and not win._is_running))
                fake_cb.setText("KEEP_SENTINEL")
                with patch.object(QMessageBox, "warning") as mock_warn:
                    self.assertFalse(pane.copy_column_from_header(2, interactive=False))
                    self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(fake_cb.text(), "KEEP_SENTINEL")

                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
                    hh.sectionClicked.emit(2)
                    self.app.processEvents()
                    self.assertEqual(mock_no.call_count, 1)
                self.assertEqual(fake_cb.text(), "KEEP_SENTINEL")
                self.assertFalse(win._is_current_doc_confirmed())

                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_yes:
                    hh.sectionClicked.emit(2)
                    self.app.processEvents()
                    self.assertEqual(mock_yes.call_count, 2)  # 异常确认 + 公式前缀提示
                self.assertTrue(win._is_current_doc_confirmed())
                self.assertIn("=SUM(A1:A2)", fake_cb.text())

                # 4) 全空白无有效表格（新图首次识别）：列头不可点击且有禁用提示，并展示异常出口（手动框选重识 / 切换提取纯文字）
                self.assertTrue(win.load_bgr_image(_fake_image(), display_name="空白表测试.png", auto_recognize=True))
                self.assertTrue(_pump_until(lambda: win._doc is blank_doc and not win._is_running))
                self.app.processEvents()
                self.assertFalse(hh.sectionsClickable())
                self.assertTrue(bool(hh.toolTip()))
                self.assertTrue(bool(win._export_btn.toolTip()))
                self.assertFalse(win._error_banner.isHidden())
                self.assertTrue(win._confirm_risk_btn.isHidden())
                self.assertFalse(win._err_roi_btn.isHidden())
                self.assertFalse(win._err_to_text_btn.isHidden())
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())

    def test_09_rc4_pdf_pager_jump_debounce_edit_guard_and_excel_suggested_names(self) -> None:
        """RC4 需求3+4+5：PDF 当前页/总页数、输入跳转、连续翻页防抖、双模式修改保护、程序接口兼容、Excel 建议名与小屏布局。"""
        fake_cb = _MemClipboard()
        engine = _ScriptedFakeEngine(
            lambda idx, _roi, _cc, _prog: _make_doc(tag=f"p{idx}"),
            text_handler=lambda idx, _roi, _cc, _prog: TextDocument(text=f"页文字-{idx}\n001"),
        )
        with patch.object(QApplication, "clipboard", return_value=fake_cb):
            win = ColumnOcrWindow(engine=engine)
            try:
                win.resize(960, 620)
                win.show()
                win._page_nav_debounce_ms = 90

                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    pdf5 = root / "very_long_fictional_school_roster_report_2026_final_v4.pdf"
                    pdf1 = root / "single_page.pdf"
                    _make_blank_pdf(pdf5, pages=5)
                    _make_blank_pdf(pdf1, pages=1)

                    # 1) 5 页 PDF 加载：当前页/总页数、禁用提示、960px 不溢出
                    self.assertTrue(win.load_file(pdf5, page_index=0, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: len(engine.calls) == 1 and not win._is_running))
                    self.app.processEvents()
                    self.assertFalse(win._page_nav.isHidden())
                    self.assertEqual(win._page_lbl.text(), "第 1 / 5 页")
                    self.assertFalse(win._prev_page_btn.isEnabled())
                    self.assertIn("第 1 页", win._prev_page_btn.toolTip())
                    self.assertTrue(win._next_page_btn.isEnabled())
                    self.assertLessEqual(win._export_btn.geometry().right(), win._open_btn.parentWidget().width())
                    self.assertLessEqual(win._page_jump_btn.geometry().right(), win._page_nav.width())

                    # 2) 连续快速点击下一页 3 次（1 -> 2 -> 3 -> 4）：防抖后只识别第 4 页一次
                    calls_before = len(engine.calls)
                    win._next_page_btn.click()
                    win._next_page_btn.click()
                    win._next_page_btn.click()
                    self.app.processEvents()
                    self.assertEqual(win._page_lbl.text(), "第 4 / 5 页")
                    self.assertTrue(win._page_nav_timer.isActive())
                    self.assertTrue(
                        _pump_until(
                            lambda: win._source is not None
                            and win._source.page_index == 3
                            and len(engine.calls) == calls_before + 1
                            and not win._is_running
                        )
                    )
                    self.assertEqual(engine.calls[-1]["page_index"], 3)
                    self.assertEqual(win._page_lbl.text(), "第 4 / 5 页")

                    # 3) 快速翻页又翻回当前页（4 -> 5 -> 4）：取消防抖，不触发识别
                    calls_before = len(engine.calls)
                    win._next_page_btn.click()
                    win._prev_page_btn.click()
                    self.app.processEvents()
                    self.assertFalse(win._page_nav_timer.isActive())
                    time.sleep(0.12)
                    self.app.processEvents()
                    self.assertEqual(len(engine.calls), calls_before)
                    self.assertEqual(win._source.page_index, 3)

                    # 4) 输入页码跳转与非法页码拦截（不阻塞弹窗）
                    win._page_jump_input.setText("2")
                    win._page_jump_btn.click()
                    self.assertTrue(
                        _pump_until(
                            lambda: win._source is not None and win._source.page_index == 1 and not win._is_running
                        )
                    )
                    self.assertEqual(win._page_lbl.text(), "第 2 / 5 页")

                    calls_before = len(engine.calls)
                    with patch.object(QMessageBox, "warning") as mock_warn:
                        for bad in ("0", "99", "abc", ""):
                            win._page_jump_input.setText(bad)
                            win._page_jump_btn.click()
                            self.app.processEvents()
                        self.assertEqual(mock_warn.call_count, 0)
                    self.assertEqual(win._source.page_index, 1)
                    self.assertEqual(win._page_jump_input.text(), "2")
                    self.assertEqual(len(engine.calls), calls_before)

                    # 跳到当前页本身 -> 不重识
                    self.assertTrue(win.jump_to_pdf_page(2))
                    self.assertEqual(len(engine.calls), calls_before)

                    # 5) 保护修改防跨页（即使当前在表格模式未改，但纯文字模式已手改，跳页拒绝时不丢两模式内容）
                    self.assertTrue(win.set_mode(MODE_TEXT))
                    self.assertTrue(_pump_until(lambda: win._text_doc is not None and not win._is_running))
                    win._text_pane.editor.setPlainText("第2页已手改纯文字")
                    self.app.processEvents()
                    self.assertTrue(win.set_mode(MODE_TABLE))
                    self.app.processEvents()

                    with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No) as mock_no:
                        self.assertFalse(win.jump_to_pdf_page(5))
                        self.assertEqual(mock_no.call_count, 1)
                        self.assertIn("纯文字", mock_no.call_args.args[2])
                    self.assertEqual(win._source.page_index, 1)
                    self.assertEqual(win._page_lbl.text(), "第 2 / 5 页")
                    self.assertTrue(win.set_mode(MODE_TEXT))
                    self.assertEqual(win._text_pane.current_text(), "第2页已手改纯文字")

                    # 兼容现有程序接口 switch_pdf_page(1) 立即切到第 3 页
                    self.assertTrue(win.set_mode(MODE_TABLE))
                    with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes) as mock_yes:
                        self.assertTrue(win.switch_pdf_page(1))
                        self.assertEqual(mock_yes.call_count, 1)
                    self.assertTrue(
                        _pump_until(
                            lambda: win._source is not None and win._source.page_index == 2 and not win._is_running
                        )
                    )
                    self.assertEqual(win._page_lbl.text(), "第 3 / 5 页")

                    # 6) Excel 建议名：PDF 加页码、同名递增、不覆盖、安全导出不变
                    s1 = win.suggest_excel_export_path(target_dir=root)
                    self.assertEqual(s1.name, f"{pdf5.stem}_第3页_识别结果.xlsx")
                    exported1 = win.export_excel_to_path(s1, interactive=False)
                    self.assertEqual(exported1, s1)
                    self.assertTrue(s1.is_file())
                    orig_bytes = s1.read_bytes()

                    # 同目录同名自动递增 _2、_3，不覆盖已有文件
                    s2 = win.suggest_excel_export_path(target_dir=root)
                    self.assertEqual(s2.name, f"{pdf5.stem}_第3页_识别结果_2.xlsx")
                    with patch.object(
                        QFileDialog,
                        "getSaveFileName",
                        return_value=(str(s2), "Excel 文件 (*.xlsx)"),
                    ) as mock_save:
                        exported2 = win.export_excel_dialog()
                        self.assertEqual(Path(mock_save.call_args.args[2]).name, s2.name)
                    self.assertEqual(exported2, s2)
                    self.assertTrue(s2.is_file())

                    s3 = win.suggest_excel_export_path(target_dir=root)
                    self.assertEqual(s3.name, f"{pdf5.stem}_第3页_识别结果_3.xlsx")

                    # 强制传已存在路径给 export_excel_to_path -> 安全导出仍拒绝覆盖
                    self.assertIsNone(win.export_excel_to_path(s1, interactive=False))
                    self.assertEqual(s1.read_bytes(), orig_bytes)

                    # 7) 单页 PDF：显示第 1 / 1 页，翻页与跳转禁用并有禁用提示
                    self.assertTrue(win.load_file(pdf1, page_index=0, auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: win._source is not None and win._source.display_name == "single_page.pdf" and not win._is_running))
                    self.assertFalse(win._page_nav.isHidden())
                    self.assertEqual(win._page_lbl.text(), "第 1 / 1 页")
                    self.assertFalse(win._prev_page_btn.isEnabled())
                    self.assertFalse(win._next_page_btn.isEnabled())
                    self.assertFalse(win._page_jump_input.isEnabled())
                    self.assertFalse(win._page_jump_btn.isEnabled())
                    self.assertIn("共 1 页", win._next_page_btn.toolTip())

                    # 8) 截图来源 Excel 建议名：带日期时间，同名递增
                    self.assertTrue(win.load_bgr_image(_fake_image(), display_name="剪贴板截图", auto_recognize=True))
                    self.assertTrue(_pump_until(lambda: win._doc is not None and not win._is_running))
                    self.assertTrue(win._page_nav.isHidden())
                    fixed_now = datetime.datetime(2026, 12, 20, 19, 48, 50)
                    shot1 = win.suggest_excel_export_path(target_dir=root, now=fixed_now)
                    self.assertEqual(shot1.name, "列摘截图_20261220_194850.xlsx")
                    self.assertEqual(win.export_excel_to_path(shot1, interactive=False), shot1)
                    shot2 = win.suggest_excel_export_path(target_dir=root, now=fixed_now)
                    self.assertEqual(shot2.name, "列摘截图_20261220_194850_2.xlsx")
            finally:
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
                    win.close()
                _pump_until(lambda: not win._all_workers())


if __name__ == "__main__":
    unittest.main(verbosity=2)
