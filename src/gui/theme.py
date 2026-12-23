# SPDX-License-Identifier: MIT
"""列摘 v0.2 现代克制浅色 Windows 办公风主题样式与矢量图标。"""

from __future__ import annotations

import cv2
import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPen, QPixmap


def bgr_to_qpixmap(bgr: np.ndarray) -> QPixmap:
    """将 OpenCV BGR 数组安全转换为独立的 QPixmap。"""
    rgb = np.ascontiguousarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    h, w, ch = rgb.shape
    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


def build_app_icon(size: int = 48) -> QIcon:
    """绘制简洁现代的蓝色表格提取图标。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    pad = size * 0.08
    rect = QRectF(pad, pad, size - 2 * pad, size - 2 * pad)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#2563EB"))
    p.drawRoundedRect(rect, size * 0.22, size * 0.22)

    # 表格网格线
    m = size * 0.24
    gw = size - 2 * m
    p.setPen(QPen(QColor("#FFFFFF"), max(1.5, size * 0.05), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawRoundedRect(QRectF(m, m, gw, gw), size * 0.06, size * 0.06)
    p.drawLine(int(m + gw * 0.42), int(m), int(m + gw * 0.42), int(m + gw))
    p.drawLine(int(m), int(m + gw * 0.34), int(m + gw), int(m + gw * 0.34))
    p.drawLine(int(m), int(m + gw * 0.67), int(m + gw), int(m + gw * 0.67))
    p.end()
    return QIcon(pm)


APP_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #F8FAFC;
    color: #0F172A;
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", sans-serif;
    font-size: 13px;
}

QFrame#TopBar {
    background-color: #FFFFFF;
    border-bottom: 1px solid #E2E8F0;
}
QFrame#TopBar QPushButton {
    padding: 4px 9px;
}
QFrame#TopBar QPushButton#ModeSegBtn {
    padding: 4px 10px;
}

QFrame#PdfPageBar {
    background-color: #F8FAFC;
    border-bottom: 1px solid #E2E8F0;
}
QFrame#PdfPageBar QPushButton {
    padding: 2px 9px;
    font-size: 12px;
    min-height: 18px;
}
QLineEdit#PageJumpInput {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 5px;
    padding: 2px 6px;
    font-size: 12px;
    min-height: 18px;
}
QLineEdit#PageJumpInput:focus {
    border-color: #2563EB;
}
QLineEdit#PageJumpInput:disabled {
    background-color: #F1F5F9;
    color: #94A3B8;
    border-color: #E2E8F0;
}

QFrame#NextStepBar {
    background-color: #F8FAFC;
    border-top: 1px solid #E2E8F0;
}

QFrame#DropZoneCard {
    background-color: #FFFFFF;
    border: 2px dashed #CBD5E1;
    border-radius: 14px;
}
QFrame#DropZoneCard[dragActive="true"] {
    background-color: #EFF6FF;
    border: 2px dashed #2563EB;
}

QFrame#HintBanner {
    background-color: #FEF9C3;
    border: 1px solid #FDE047;
    border-radius: 6px;
}

QFrame#ErrorBanner {
    background-color: #FEF2F2;
    border: 1px solid #FCA5A5;
    border-radius: 6px;
}

QFrame#InfoBanner {
    background-color: #EFF6FF;
    border: 1px solid #BFDBFE;
    border-radius: 6px;
}

QFrame#RoiScopeBar {
    background-color: #FFFBEB;
    border: 1px solid #FCD34D;
    border-radius: 6px;
}

QFrame#CropStrip {
    background-color: #FFFFFF;
    border-top: 1px solid #E2E8F0;
}

QFrame#StatusBarFrame {
    background-color: #FFFFFF;
    border-top: 1px solid #E2E8F0;
}

QPushButton {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 5px 12px;
    min-height: 20px;
}
QPushButton:hover {
    background-color: #F1F5F9;
    border-color: #94A3B8;
}
QPushButton:pressed {
    background-color: #E2E8F0;
}
QPushButton:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border-color: #E2E8F0;
}
QPushButton:checked {
    background-color: #DBEAFE;
    color: #1D4ED8;
    border-color: #3B82F6;
}

QPushButton#PrimaryBtn {
    background-color: #2563EB;
    color: #FFFFFF;
    border: 1px solid #2563EB;
    font-weight: 600;
}
QPushButton#PrimaryBtn:hover {
    background-color: #1D4ED8;
    border-color: #1D4ED8;
}
QPushButton#PrimaryBtn:disabled {
    background-color: #93C5FD;
    border-color: #93C5FD;
    color: #EFF6FF;
}

QPushButton#AccentOutlineBtn {
    background-color: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #93C5FD;
    font-weight: 600;
}
QPushButton#AccentOutlineBtn:hover {
    background-color: #DBEAFE;
}
QPushButton#AccentOutlineBtn:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border: 1px solid #E2E8F0;
    font-weight: 500;
}

QPushButton#DangerBtn {
    background-color: #DC2626;
    color: #FFFFFF;
    border: 1px solid #DC2626;
    font-weight: 600;
}
QPushButton#DangerBtn:hover {
    background-color: #B91C1C;
}

QPushButton#ConfirmRiskBtn {
    background-color: #B45309;
    color: #FFFFFF;
    border: 1px solid #92400E;
    font-weight: 700;
    padding: 5px 14px;
}
QPushButton#ConfirmRiskBtn:hover {
    background-color: #92400E;
    border-color: #78350F;
}
QPushButton#ConfirmRiskBtn:disabled {
    background-color: #FDE68A;
    color: #92400E;
    border-color: #FCD34D;
}

QPushButton#ColCopyBtn {
    background-color: #F8FAFC;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 12px;
    min-height: 18px;
}
QPushButton#ColCopyBtn:hover {
    background-color: #2563EB;
    color: #FFFFFF;
    border-color: #2563EB;
}

QPushButton#InlineActionBtn {
    background-color: #FFFFFF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    border-radius: 5px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
    min-height: 18px;
}
QPushButton#InlineActionBtn:hover {
    background-color: #EFF6FF;
    border-color: #3B82F6;
}
QPushButton#InlineActionBtn:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border-color: #E2E8F0;
    font-weight: 500;
}

QTableWidget {
    background-color: #FFFFFF;
    gridline-color: #E2E8F0;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
}
QHeaderView::section {
    background-color: #F1F5F9;
    color: #334155;
    padding: 5px 8px;
    border: none;
    border-right: 1px solid #E2E8F0;
    border-bottom: 1px solid #CBD5E1;
    font-weight: 600;
    font-size: 12px;
}
QHeaderView::section:horizontal:hover {
    background-color: #DBEAFE;
    color: #1D4ED8;
}
QHeaderView::section:horizontal:pressed {
    background-color: #BFDBFE;
    color: #1E40AF;
}
QCheckBox {
    spacing: 6px;
    color: #334155;
}
QFrame#ModeToggle {
    background-color: #F1F5F9;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
}
QPushButton#ModeSegBtn {
    background-color: transparent;
    color: #475569;
    border: none;
    border-radius: 5px;
    padding: 4px 12px;
    min-height: 20px;
    font-weight: 500;
}
QPushButton#ModeSegBtn:hover {
    color: #0F172A;
    background-color: #E2E8F0;
}
QPushButton#ModeSegBtn:checked {
    background-color: #FFFFFF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    font-weight: 600;
}
QPushButton#ModeSegBtn:disabled {
    color: #94A3B8;
    background-color: transparent;
    border: none;
}
QPlainTextEdit#PlainTextResultEditor {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 10px 12px;
    font-size: 14px;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
}
QSplitter::handle {
    background-color: #E2E8F0;
    width: 3px;
}
QSplitter::handle:hover {
    background-color: #93C5FD;
}
"""
