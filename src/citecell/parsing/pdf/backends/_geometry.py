"""PDF 几何归一化与有限性校验公共函数（不导入任何第三方 PDF 库）。

依据 ISO 32000-1 §7.9.5（Rectangles），PDF 矩形数组 ``[x1 y1 x2 y2]`` 可给出任意一对对角顶点，
因此须先通过 ``min`` / ``max`` 归一化为 ``(left, bottom, right, top)``，再换算到 ``PDF_COORDS_V1``。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from citecell.interfaces import UnsupportedDocumentError
from citecell.models import BBox


def normalize_page_box(raw_box: Sequence[Any] | None) -> tuple[float, float, float, float]:
    """把原始 MediaBox/CropBox 4 元组归一化为 ``(left, bottom, right, top)``。

    若坐标非有限（NaN/Inf）或宽高 ≤ 0，统一抛 ``UnsupportedDocumentError("PDF 页面尺寸无效")``。
    """
    if raw_box is None:
        raise UnsupportedDocumentError("PDF 页面尺寸无效")
    try:
        x1_raw, y1_raw, x2_raw, y2_raw = raw_box
        x1, y1, x2, y2 = float(x1_raw), float(y1_raw), float(x2_raw), float(y2_raw)
    except (TypeError, ValueError, OverflowError):
        raise UnsupportedDocumentError("PDF 页面尺寸无效") from None

    if not (math.isfinite(x1) and math.isfinite(y1) and math.isfinite(x2) and math.isfinite(y2)):
        raise UnsupportedDocumentError("PDF 页面尺寸无效")

    left, right = min(x1, x2), max(x1, x2)
    bottom, top = min(y1, y2), max(y1, y2)
    width = float(right - left)
    height = float(top - bottom)
    if not (math.isfinite(width) and math.isfinite(height)) or width <= 0.0 or height <= 0.0:
        raise UnsupportedDocumentError("PDF 页面尺寸无效")
    return left, bottom, right, top


def normalize_char_bbox(
    fx0: Any,
    fbottom: Any,
    fx1: Any,
    ftop: Any,
    *,
    left: float,
    top: float,
) -> BBox:
    """把后端左下原点字符框归一化并换算到 ``PDF_COORDS_V1``（左上原点）。

    * 非有限坐标（NaN/Inf）抛 ``UnsupportedDocumentError("PDF 字符坐标无效")``（不静默丢字以免篡改数值）。
    * 倒置字符框（异常字体/文本矩阵导致 ``fx1 < fx0`` 或 ``ftop < fbottom``）以 ``min``/``max`` 纠正。
    """
    try:
        rx0, ry0, rx1, ry1 = float(fx0), float(fbottom), float(fx1), float(ftop)
    except (TypeError, ValueError, OverflowError):
        raise UnsupportedDocumentError("PDF 字符坐标无效") from None

    if not (math.isfinite(rx0) and math.isfinite(ry0) and math.isfinite(rx1) and math.isfinite(ry1)):
        raise UnsupportedDocumentError("PDF 字符坐标无效")

    cx0, cx1 = min(rx0, rx1), max(rx0, rx1)
    cy0, cy1 = min(ry0, ry1), max(ry0, ry1)
    bx0 = float(cx0 - left)
    bx1 = float(cx1 - left)
    by0 = float(top - cy1)
    by1 = float(top - cy0)
    if not (math.isfinite(bx0) and math.isfinite(by0) and math.isfinite(bx1) and math.isfinite(by1)):
        raise UnsupportedDocumentError("PDF 字符坐标无效")

    return BBox(
        x0=min(bx0, bx1),
        y0=min(by0, by1),
        x1=max(bx0, bx1),
        y1=max(by0, by1),
    )


def normalize_font_size(raw_size: Any) -> float | None:
    """将后端报告的字号规范为有限正浮点数；非正或非有限值返回 ``None``。"""
    if raw_size is None:
        return None
    try:
        val = float(raw_size)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) and val > 0.0 else None
