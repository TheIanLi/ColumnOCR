# SPDX-License-Identifier: GPL-3.0-only
"""v0.2 GUI 三项缺陷回归测试（纯虚构数据 + 模拟慢任务，完全离线，Qt offscreen）。"""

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

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QTableWidgetSelectionRange

from src.gui.main_window import ColumnOcrWindow
from src.table.types import TableCell, TableDocument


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
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict] = []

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


class TestV02GuiRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_01_severe_broken_blocks_all_outputs_and_low_conf_stays_usable(self) -> None:
        """缺陷1：严重结构异常禁止所有输出入口且剪贴板保持原样；普通低置信度仍可正常复制/导出。"""
        broken_doc = _make_doc(tag="异常", structural_error="wired_grid_text_loss")
        low_conf_doc = _make_doc(
            tag="低置信",
            structural_error=None,
            structural_warnings=["borderless_local_cell_conflicts"],
            low_conf=True,
        )
        docs = [broken_doc, low_conf_doc]
        engine = _ScriptedFakeEngine(lambda idx, _roi, _cc, _prog: docs[idx - 1])
        win = ColumnOcrWindow(engine=engine)
        try:
            win.load_bgr_image(_fake_image(), display_name="虚构异常表.png", auto_recognize=True)
            self.assertTrue(_pump_until(lambda: win._doc is broken_doc and not win._is_running))

            cb = QApplication.clipboard()
            assert cb is not None
            sentinel = "ORIGINAL_CLIPBOARD_KEEP_ME_12345"
            cb.setText(sentinel)

            pane = win._table_pane
            # 1) UI 按钮与右键菜单复制项全部禁用
            self.assertFalse(win._copy_all_btn.isEnabled())
            self.assertFalse(win._export_btn.isEnabled())
            self.assertTrue(len(pane._col_buttons) == 3)
            self.assertTrue(all(not b.isEnabled() for b in pane._col_buttons))
            self.assertFalse(pane._copy_sel_btn.isEnabled())
            self.assertFalse(pane._skip_header_on_col_copy.isEnabled())

            pane.table.setCurrentCell(1, 1)
            menu, actions = pane._build_context_menu()
            self.assertFalse(actions["copy_sel"].isEnabled())
            self.assertFalse(actions["copy_col"].isEnabled())
            self.assertFalse(actions["copy_all"].isEnabled())
            menu.deleteLater()

            # 2) 所有直接/快捷/右键输出入口均被拦截且剪贴板保持原样
            self.assertFalse(pane.copy_column(1, interactive=True))
            self.assertFalse(pane.copy_selection(interactive=True))
            self.assertFalse(pane.copy_whole_table(interactive=True))
            self.assertFalse(win.copy_column(1, interactive=False))
            self.assertFalse(win.copy_selection(interactive=False))
            self.assertFalse(win.copy_whole_table(interactive=False))

            # Ctrl+C 快捷键（单格与多格选区）
            pane.table.setFocus()
            pane.table.setCurrentCell(1, 1)
            pane.table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 2, 2), True)
            QTest.keyClick(pane.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
            self.app.processEvents()
            self.assertEqual(cb.text(), sentinel)

            # 右键菜单强行触发各复制项仍无法绕过
            for key in ("copy_sel", "copy_col", "copy_all"):
                m, acts = pane._build_context_menu()
                with (
                    patch.object(pane, "_build_context_menu", return_value=(m, acts)),
                    patch.object(m, "exec", return_value=acts[key]),
                ):
                    pane._show_context_menu(pane.table.viewport().rect().center())
                m.deleteLater()
                self.assertEqual(cb.text(), sentinel)

            with tempfile.TemporaryDirectory() as td:
                out_xlsx = Path(td) / "blocked.xlsx"
                self.assertIsNone(win.export_excel_to_path(out_xlsx, interactive=False))
                self.assertFalse(out_xlsx.exists())

            self.assertEqual(cb.text(), sentinel)

            # 3) 普通低置信度（非严重结构异常）仍可正常使用全部输出入口
            win.start_recognition(manual_roi=None)
            self.assertTrue(_pump_until(lambda: win._doc is low_conf_doc and not win._is_running))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
