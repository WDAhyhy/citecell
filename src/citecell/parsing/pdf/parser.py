"""PDF 解析器：文件字节 → ParsedDocument。实现 ``interfaces.Parser``。

流程：读取字节 → SHA-256 得 doc_id → 后端逐页取字符 → PdfLayout 分块 → 文档级检查。
* 没有任何可见字符 → ``UnsupportedDocumentError("no text layer")``。
* 页面 /Rotate≠0 → 文档级警告（M1 不支持旋转页，坐标未换算）。
* 私有区/替换字符占比超过阈值 → 文档级 ``TEXT_LAYER_UNRELIABLE`` 警告。
* 日志只记录计数与 doc_id，不记录正文或路径。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from citecell.interfaces import PdfBackend, UnsupportedDocumentError
from citecell.models import DocFormat, DocumentInfo, ParsedDocument, PdfChar
from citecell.parsing.pdf.backends import load_backend
from citecell.parsing.pdf.layout import (
    DEFAULT_MAX_BLOCK_CHARS,
    SUSPECT_RATIO,
    PdfLayoutV1,
    is_suspect_char,
)

logger = logging.getLogger("citecell.parsing.pdf")

PARSER_VERSION = "0.1.0"
DEFAULT_BACKEND = "pypdfium2"
DEFAULT_MAX_PAGES = 2_000
DEFAULT_MAX_CHARS = 2_000_000
_HASH_CHUNK = 1 << 20


def _fingerprint_pdf(path: Path) -> tuple[str, str, int]:
    """流式计算文件 SHA-256 与字节大小，避免一次性读入超大文件。"""
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    sha = h.hexdigest()
    return sha[:16], sha, size


class PdfParser:
    """实现 ``interfaces.Parser``。``backend`` 对应 ``RunConfig.pdf_backend``。"""

    name = "citecell-pdf"
    version = PARSER_VERSION
    formats = frozenset({DocFormat.PDF})

    def __init__(
        self,
        backend: str = DEFAULT_BACKEND,
        *,
        max_block_chars: int = DEFAULT_MAX_BLOCK_CHARS,
        suspect_ratio: float = SUSPECT_RATIO,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_chars: int = DEFAULT_MAX_CHARS,
    ) -> None:
        if max_pages < 1:
            raise ValueError("max_pages 必须为正")
        if max_chars < 1:
            raise ValueError("max_chars 必须为正")
        self.backend_name = backend
        self.layout = PdfLayoutV1(max_block_chars=max_block_chars, suspect_ratio=suspect_ratio)
        self.suspect_ratio = suspect_ratio
        self.max_pages = max_pages
        self.max_chars = max_chars

    def parse(self, path: Path, *, display_name: str | None = None) -> ParsedDocument:
        path = Path(path)
        try:
            doc_id, sha, size_bytes = _fingerprint_pdf(path)
        except OSError as exc:
            logger.warning("pdf read failed err=%s", type(exc).__name__)
            raise UnsupportedDocumentError("PDF 文件无法读取") from None

        backend: PdfBackend = load_backend(self.backend_name)
        try:
            try:
                backend.open(path)
                pages = backend.pages()
                if not pages:
                    raise UnsupportedDocumentError("no pages")
                if len(pages) > self.max_pages:
                    raise UnsupportedDocumentError("PDF 页数超过上限")

                chars_by_page: dict[int, list[PdfChar]] = {}
                total_chars = 0
                for p in pages:
                    page_chars: list[PdfChar] = []
                    it = backend.iter_chars(p.page_number)
                    try:
                        for c in it:
                            total_chars += max(1, len(c.text))
                            if total_chars > self.max_chars:
                                raise UnsupportedDocumentError("PDF 字符数超过上限")
                            page_chars.append(c)
                    finally:
                        close_it = getattr(it, "close", None)
                        if callable(close_it):
                            close_it()
                    chars_by_page[p.page_number] = page_chars
            finally:
                backend.close()

            warnings: list[str] = []
            rotated = [p.page_number for p in pages if p.rotation % 360 != 0]
            if rotated:
                warnings.append(f"PAGE_ROTATION_UNSUPPORTED: pages={rotated}")

            visible = 0
            suspect = 0
            for chars in chars_by_page.values():
                for c in chars:
                    if c.generated or not c.text or c.text.isspace():
                        continue
                    visible += 1
                    if any(is_suspect_char(ch) for ch in c.text):
                        suspect += 1
            if visible == 0:
                raise UnsupportedDocumentError("no text layer")
            if suspect / visible > self.suspect_ratio:
                warnings.append(f"TEXT_LAYER_UNRELIABLE: suspect_ratio={suspect / visible:.3f}")

            blocks = self.layout.build_blocks(doc_id, pages, chars_by_page)
            display = display_name[:255] if display_name else None
            info = DocumentInfo(
                doc_id=doc_id,
                sha256=sha,
                format=DocFormat.PDF,
                size_bytes=size_bytes,
                display_name=display,
                page_count=len(pages),
                sheet_names=None,
                parser_name=self.name,
                parser_version=f"{self.version}+{self.layout.version}/{backend.library_version}",
                warnings=warnings,
            )
            parsed = ParsedDocument(info=info, blocks=blocks)
        except UnsupportedDocumentError:
            raise
        except Exception as exc:
            logger.warning("pdf parse failed doc_id=%s err=%s", doc_id, type(exc).__name__)
            raise UnsupportedDocumentError(f"doc {doc_id}: PDF 解析失败") from None

        logger.info("pdf parsed doc_id=%s pages=%d blocks=%d", doc_id, len(pages), len(blocks))
        return parsed
