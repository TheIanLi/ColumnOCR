# SPDX-License-Identifier: MIT
"""左侧原图预览组件：支持缩放、平移、适应窗口、自动表框/单元格定位高亮及备用手动框选。"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QKeyEvent, QMouseEvent, QPainter, QPen, QPixmap, QWheelEvent
from PySide6.QtWidgets import QGraphicsPixmapItem, QGraphicsRectItem, QGraphicsScene, QGraphicsView


class PreviewCanvas(QGraphicsView):
    """左侧原始图片/PDF 页面预览与备用框选画布。"""

    manualRoiSelected = Signal(object)  # [x0, y0, x1, y1] 原图像素坐标
    roiModeExited = Signal()
    roiTooSmall = Signal(int, int)
    roiCancelled = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor("#F1F5F9")))
        self.setFrameShape(QGraphicsView.Shape.StyledPanel)

        self._pixmap_item: Optional[QGraphicsPixmapItem] = None
        self._table_box_item: Optional[QGraphicsRectItem] = None
        self._active_roi_item: Optional[QGraphicsRectItem] = None
        self._focus_box_item: Optional[QGraphicsRectItem] = None
        self._roi_rect_item: Optional[QGraphicsRectItem] = None

        self._img_w = 0
        self._img_h = 0
        self._active_roi: Optional[list[int]] = None
        self._roi_mode = False
        self._dragging_roi = False
        self._roi_origin: Optional[QPointF] = None

    @property
    def image_size(self) -> tuple[int, int]:
        return self._img_w, self._img_h

    @property
    def active_roi(self) -> Optional[list[int]]:
        return list(self._active_roi) if self._active_roi is not None else None

    def set_pixmap(self, pixmap: QPixmap) -> None:
        self._scene.clear()
        self._table_box_item = None
        self._active_roi_item = None
        self._focus_box_item = None
        self._roi_rect_item = None
        self._active_roi = None

        self._pixmap_item = self._scene.addPixmap(pixmap)
        self._img_w = pixmap.width()
        self._img_h = pixmap.height()
        self._scene.setSceneRect(0, 0, self._img_w, self._img_h)
        self.fit_to_view()

    def clear_preview(self) -> None:
        """清空预览原图、所有叠加框与手动框选状态。"""
        self.set_roi_mode(False)
        self._scene.clear()
        self._pixmap_item = None
        self._table_box_item = None
        self._active_roi_item = None
        self._focus_box_item = None
        self._roi_rect_item = None
        self._active_roi = None
        self._img_w = 0
        self._img_h = 0
        self._scene.setSceneRect(0, 0, 0, 0)
        self.resetTransform()

    def fit_to_view(self) -> None:
        if self._pixmap_item is None or self._img_w <= 0 or self._img_h <= 0:
            return
        self.resetTransform()
        self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def zoom_by(self, factor: float) -> None:
        if self._pixmap_item is None:
            return
        cur_scale = self.transform().m11()
        target = cur_scale * factor
        if 0.08 <= target <= 8.0:
            self.scale(factor, factor)

    def set_table_bbox(self, bbox: Optional[list[int]]) -> None:
        if self._table_box_item is not None:
            self._scene.removeItem(self._table_box_item)
            self._table_box_item = None
        if bbox is None or len(bbox) != 4 or self._pixmap_item is None:
            return
        x0, y0, x1, y1 = bbox
        pen = QPen(QColor("#16A34A"), 2.5)
        pen.setCosmetic(True)
        self._table_box_item = self._scene.addRect(
            QRectF(x0, y0, max(1, x1 - x0), max(1, y1 - y0)),
            pen,
            QBrush(QColor(22, 163, 74, 14)),
        )
        self._table_box_item.setZValue(5)

    def set_active_roi(self, roi: Optional[list[int]]) -> None:
        """在原图上持久显示或清除当前生效的局部框选范围框。"""
        if self._active_roi_item is not None:
            self._scene.removeItem(self._active_roi_item)
            self._active_roi_item = None
        if roi is None or len(roi) != 4 or self._pixmap_item is None:
            self._active_roi = None
            return
        x0, y0, x1, y1 = [int(v) for v in roi]
        self._active_roi = [x0, y0, x1, y1]
        pen = QPen(QColor("#D97706"), 2.4, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        self._active_roi_item = self._scene.addRect(
            QRectF(x0, y0, max(1, x1 - x0), max(1, y1 - y0)),
            pen,
            QBrush(QColor(217, 119, 6, 18)),
        )
        self._active_roi_item.setZValue(8)

    def highlight_cell_bbox(self, bbox: Optional[list[int]], center_on: bool = True) -> None:
        if self._focus_box_item is not None:
            self._scene.removeItem(self._focus_box_item)
            self._focus_box_item = None
        if bbox is None or len(bbox) != 4 or self._pixmap_item is None:
            return
        x0, y0, x1, y1 = bbox
        rect = QRectF(x0, y0, max(2, x1 - x0), max(2, y1 - y0))
        pen = QPen(QColor("#2563EB"), 2.5)
        pen.setCosmetic(True)
        self._focus_box_item = self._scene.addRect(rect, pen, QBrush(QColor(254, 240, 138, 95)))
        self._focus_box_item.setZValue(10)
        if center_on:
            self.ensureVisible(rect, 60, 60)

    def set_roi_mode(self, enabled: bool) -> None:
        """进入或退出备用手动框选模式。"""
        self._roi_mode = bool(enabled)
        self._dragging_roi = False
        self._roi_origin = None
        if self._roi_mode:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.viewport().unsetCursor()
            self.clear_manual_roi_rect()

    def clear_manual_roi_rect(self) -> None:
        if self._roi_rect_item is not None:
            self._scene.removeItem(self._roi_rect_item)
            self._roi_rect_item = None

    def _clamp_scene_pt(self, pt: QPointF) -> QPointF:
        return QPointF(
            max(0.0, min(float(self._img_w), pt.x())),
            max(0.0, min(float(self._img_h), pt.y())),
        )

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._pixmap_item is None:
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y()
        if delta > 0:
            self.zoom_by(1.15)
        elif delta < 0:
            self.zoom_by(1.0 / 1.15)
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._roi_mode and event.button() == Qt.MouseButton.LeftButton and self._pixmap_item is not None:
            pt = self._clamp_scene_pt(self.mapToScene(event.position().toPoint()))
            self._roi_origin = pt
            self._dragging_roi = True
            self.clear_manual_roi_rect()
            pen = QPen(QColor("#2563EB"), 2.0, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            self._roi_rect_item = self._scene.addRect(
                QRectF(pt, pt), pen, QBrush(QColor(37, 99, 235, 36))
            )
            self._roi_rect_item.setZValue(20)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging_roi and self._roi_origin is not None and self._roi_rect_item is not None:
            pt = self._clamp_scene_pt(self.mapToScene(event.position().toPoint()))
            self._roi_rect_item.setRect(QRectF(self._roi_origin, pt).normalized())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._roi_mode:
            self.set_roi_mode(False)
            self.roiModeExited.emit()
            self.roiCancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging_roi and event.button() == Qt.MouseButton.LeftButton and self._roi_rect_item is not None:
            self._dragging_roi = False
            if self._roi_origin is not None:
                pt = self._clamp_scene_pt(self.mapToScene(event.position().toPoint()))
                self._roi_rect_item.setRect(QRectF(self._roi_origin, pt).normalized())
            rect = self._roi_rect_item.rect().normalized()
            if rect.width() >= 24 and rect.height() >= 24:
                roi = [
                    int(round(rect.left())),
                    int(round(rect.top())),
                    int(round(rect.right())),
                    int(round(rect.bottom())),
                ]
                self.set_roi_mode(False)
                self.roiModeExited.emit()
                self.manualRoiSelected.emit(roi)
            else:
                self.clear_manual_roi_rect()
                self.roiTooSmall.emit(int(round(rect.width())), int(round(rect.height())))
            event.accept()
            return
        super().mouseReleaseEvent(event)
