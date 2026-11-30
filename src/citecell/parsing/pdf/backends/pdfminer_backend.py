"""PDF 字符后端：pdfminer.six（MIT）。定位为交叉校验后端，不是默认后端。

使用 ``laparams=None`` 取得原始 LTChar 流（不做 pdfminer 自身的分行/分词），
因此不会产生 LTAnno 虚拟字符；``generated`` 恒为 False。
这意味着两后端在"源文件中没有空格、但渲染间距很大"的文本上会不一致（pypdfium2 会插入
虚拟空格，pdfminer 不会）；交叉校验测试只使用不含此情形的样本。
"""

from __future__ import annotations

from pathlib import Path

from pdfminer.converter import PDFPageAggregator
from pdfminer.layout import LTChar, LTContainer
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage

from citecell.interfaces import UnsupportedDocumentError
from citecell.models import PdfChar, PdfPageInfo
from citecell.parsing.pdf.backends._geometry import (
    normalize_char_bbox,
    normalize_font_size,
    normalize_page_box,
)


class PdfminerBackend:
    """实现 ``interfaces.PdfBackend``。"""

    name = "pdfminer"

    def __init__(self) -> None:
        import pdfminer

        self.library_version = f"pdfminer.six {getattr(pdfminer, '__version__', 'unknown')}"
        self._fp = None
        self._pages: list = []  # pdfminer PDFPage 对象（含 cropbox/rotate）

    def open(self, path: Path) -> None:
        try:
            self._fp = open(path, "rb")
            self._pages = list(PDFPage.get_pages(self._fp))
        except UnsupportedDocumentError:
            self.close()
            raise
        except Exception:
            self.close()
            raise UnsupportedDocumentError("PDF 无法打开（加密、损坏或格式不受支持）") from None

    def pages(self) -> list[PdfPageInfo]:
        try:
            out: list[PdfPageInfo] = []
            for i, page in enumerate(self._pages):
                raw_box = page.cropbox if page.cropbox is not None else page.mediabox
                left, bottom, right, top = normalize_page_box(raw_box)
                out.append(
                    PdfPageInfo(
                        page_number=i + 1,
                        width=float(right - left),
                        height=float(top - bottom),
                        rotation=int(page.rotate or 0) % 360,
                    )
                )
            return out
        except UnsupportedDocumentError:
            raise
        except Exception:
            raise UnsupportedDocumentError("PDF 页面尺寸无效") from None

    def iter_chars(self, page_number: int):
        try:
            page = self._pages[page_number - 1]
            raw_box = page.cropbox if page.cropbox is not None else page.mediabox
            left, bottom, right, top = normalize_page_box(raw_box)
            page.mediabox = (left, bottom, right, top)
            rsrc = PDFResourceManager()
            device = PDFPageAggregator(rsrc, laparams=None)
            interp = PDFPageInterpreter(rsrc, device)
            # 使用恒等 CTM 保持原始 PDF 用户空间坐标，避免 pdfminer 按 mediabox 起点重复平移或旋转。
            ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
            device.begin_page(page, ctm)
            interp.render_contents(page.resources, page.contents, ctm=ctm)
            device.end_page(page)
            layout = device.get_result()
        except UnsupportedDocumentError:
            raise
        except Exception:
            raise UnsupportedDocumentError("PDF 页面解析失败") from None

        def walk(obj):
            if isinstance(obj, LTChar):
                yield obj
            elif isinstance(obj, LTContainer):
                for child in obj:
                    yield from walk(child)

        for ch in walk(layout):
            try:
                x0, y0, x1, y1 = ch.bbox
                bbox = normalize_char_bbox(x0, y0, x1, y1, left=left, top=top)
                char_obj = PdfChar(
                    text=ch.get_text(),
                    bbox=bbox,
                    font_size=normalize_font_size(ch.size),
                    font_name=str(ch.fontname) if ch.fontname else None,
                    generated=False,
                )
            except UnsupportedDocumentError:
                raise
            except Exception:
                raise UnsupportedDocumentError("PDF 页面解析失败") from None
            yield char_obj

    def close(self) -> None:
        if self._fp is not None:
            fp = self._fp
            self._fp = None
            try:
                fp.close()
            except Exception:
                pass
        self._pages = []
