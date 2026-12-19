# SPDX-License-Identifier: GPL-3.0-only
"""列摘（Column OCR）v0.2 桌面程序入口。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from .gui.main_window import ColumnOcrWindow
from .gui.theme import build_app_icon


def _ensure_safe_stdio_when_windowed() -> None:
    """防止 Windows 无控制台窗口模式（--windowed）下日志库写入 None 报错。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _ensure_safe_stdio_when_windowed()
    parser = argparse.ArgumentParser(description="列摘（Column OCR）— 离线自动整表识别工具")
    parser.add_argument("file", nargs="?", type=Path, default=None, help="启动时可选自动打开的图片或 PDF 文件")
    args = parser.parse_args(argv)

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv[:1])
    app.setApplicationName("列摘")
    app.setOrganizationName("ColumnOCR")
    app.setWindowIcon(build_app_icon(48))

    win = ColumnOcrWindow()
    win.show()

    if args.file is not None and args.file.exists():
        win.load_file(args.file)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
