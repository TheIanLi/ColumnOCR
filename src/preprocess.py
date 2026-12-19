# SPDX-License-Identifier: GPL-3.0-only
"""精简后的非生成式图像预处理：仅保留倾斜校正。"""

from __future__ import annotations

import math

import cv2
import numpy as np


def estimate_skew_angle(image_bgr: np.ndarray, max_angle_deg: float = 8.0) -> float:
    """利用图像中的长直线段估计轻微倾斜角（度）。"""
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape[:2]
    edges = cv2.Canny(gray, 50, 150, apertureSize=3)
    min_len = max(80, int(w * 0.22))
    lines = cv2.HoughLinesP(
        edges,
        rho=1,
        theta=np.pi / 720.0,
        threshold=80,
        minLineLength=min_len,
        maxLineGap=15,
    )
    if lines is None or len(lines) == 0:
        return 0.0

    angles: list[float] = []
    for x1, y1, x2, y2 in lines.reshape(-1, 4):
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) < 20:
            continue
        ang = math.degrees(math.atan2(dy, dx))
        if -max_angle_deg <= ang <= max_angle_deg:
            angles.append(ang)
    if len(angles) < 3:
        return 0.0
    return float(np.median(angles))


def deskew_if_needed(
    image_bgr: np.ndarray, min_angle_deg: float = 0.35, max_angle_deg: float = 7.5
) -> tuple[np.ndarray, float, bool]:
    """仅在检测到明显轻微倾斜时旋转纠偏，避免无谓插值模糊。"""
    angle = estimate_skew_angle(image_bgr, max_angle_deg=max_angle_deg + 0.5)
    if abs(angle) < min_angle_deg or abs(angle) > max_angle_deg:
        return image_bgr, 0.0, False

    h, w = image_bgr.shape[:2]
    matrix = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
    rotated = cv2.warpAffine(
        image_bgr,
        matrix,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return rotated, round(angle, 2), True
