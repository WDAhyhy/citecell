"""PDF 字符后端：pypdfium2（PDFium，BSD-3-Clause 包装，默认后端，见 docs/VERIFICATION_T0.md）。

只负责产出字符流与页面信息，坐标换算到 PDF_COORDS_V1（CropBox 左上角为原点，y 向下）。
虚拟字符标记使用 ``FPDFText_IsGenerated``：换行符 ``\\r\\n`` 与自动插入的空格都会被标记。
几何使用 ``loose=True`` 的字体度量框：同一行的字符 y 范围一致，x 起点与绘制原点一致
（T4 实测：tight 框的 x0 比绘制原点偏移约 0.9pt，loose 框 x0 与原点相等）。
"""

from __future__ import annotations

import logging
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from citecell.interfaces import UnsupportedDocumentError
from citecell.models import PdfChar, PdfPageInfo
from citecell.parsing.pdf.backends._geometry import (
    normalize_char_bbox,
    normalize_font_size,
    normalize_page_box,
)

logger = logging.getLogger("citecell.parsing.pdf")

_HIGH_SURROGATE = range(0xD800, 0xDC00)


class Pypdfium2Backend:
    """实现 ``interfaces.PdfBackend``。"""

    name = "pypdfium2"

    def __init__(self) -> None:
        self.library_version = f"pypdfium2 {pdfium.version.PYPDFIUM_INFO} / pdfium {pdfium.version.PDFIUM_INFO}"
        self._doc: pdfium.PdfDocument | None = None

    def open(self, path: Path) -> None:
        try:
            self._doc = pdfium.PdfDocument(str(path))
        except UnsupportedDocumentError:
            raise
        except Exception:
            # 异常信息里可能含路径，统一替换为通用说明（隐私，ARCH §12）。
            raise UnsupportedDocumentError("PDF 无法打开（加密、损坏或格式不受支持）") from None

    def _require(self) -> pdfium.PdfDocument:
        if self._doc is None:
            raise RuntimeError("backend not opened")
        return self._doc

    def pages(self) -> list[PdfPageInfo]:
        doc = self._require()
        try:
            out: list[PdfPageInfo] = []
            for i in range(len(doc)):
                page = doc[i]
                left, bottom, right, top = normalize_page_box(page.get_cropbox())
                out.append(
                    PdfPageInfo(
                        page_number=i + 1,
                        width=float(right - left),
                        height=float(top - bottom),
                        rotation=int(page.get_rotation()),
                    )
                )
            return out
        except UnsupportedDocumentError:
            raise
        except Exception:
            raise UnsupportedDocumentError("PDF 页面尺寸无效") from None

    def iter_chars(self, page_number: int):
        doc = self._require()
        try:
            page = doc[page_number - 1]
            left, _bottom, _right, top = normalize_page_box(page.get_cropbox())
            textpage = page.get_textpage()
        except UnsupportedDocumentError:
            raise
        except Exception:
            raise UnsupportedDocumentError("PDF 页面解析失败") from None

        try:
            n = textpage.count_chars()
            i = 0
            while i < n:
                try:
                    text = textpage.get_text_range(i, 1)
                    step = 1
                    # PDFium 按 UTF-16 代码单元计数：非 BMP 字符以代理对出现，需要合并。
                    # 未用真实非 BMP 字体验证（T4 测试未覆盖），见最终回复的已知缺陷。
                    if text and ord(text[0]) in _HIGH_SURROGATE and i + 1 < n:
                        pair = text + textpage.get_text_range(i + 1, 1)
                        text = pair.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
                        step = 2
                    generated = bool(pdfium_c.FPDFText_IsGenerated(textpage.raw, i))
                    fx0, fbottom, fx1, ftop = textpage.get_charbox(i, loose=True)
                    raw_size = pdfium_c.FPDFText_GetFontSize(textpage.raw, i)
                    bbox = normalize_char_bbox(fx0, fbottom, fx1, ftop, left=left, top=top)
                    char_obj = PdfChar(
                        text=text,
                        bbox=bbox,
                        font_size=normalize_font_size(raw_size),
                        generated=generated,
                    )
                except UnsupportedDocumentError:
                    raise
                except Exception:
                    raise UnsupportedDocumentError("PDF 页面解析失败") from None
                yield char_obj
                i += step
        finally:
            try:
                textpage.close()
            except Exception:
                pass

    def close(self) -> None:
        if self._doc is not None:
            doc = self._doc
            self._doc = None
            try:
                doc.close()
            except Exception:
                pass
