"""PDF 畸形几何、资源上限与异常隐私回归测试（Issue #3）。"""

from __future__ import annotations

import io
import logging
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from reportlab.pdfgen import canvas

from citecell.interfaces import UnsupportedDocumentError
from citecell.models import BBox, PdfPageInfo
from citecell.parsing.pdf import PdfParser
from citecell.parsing.pdf.backends import load_backend


def _build_patched_pdf(
    path: Path,
    *,
    pagesize: tuple[int, int] = (612, 792),
    mediabox_expr: bytes,
    extra_page_dict: bytes = b"",
    text: str = "Hello Geometry 123",
    x: float = 72.0,
    y: float = 700.0,
) -> Path:
    """用 reportlab 生成未压缩单页 PDF，并等长原地替换 /MediaBox 以保持 xref 偏移有效。"""
    pad_w, pad_h = pagesize
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(pad_w, pad_h), pageCompression=0)
    c.setFont("Helvetica", 12)
    c.drawString(x, y, text)
    c.showPage()
    c.save()
    raw = buf.getvalue()

    orig = f"/MediaBox [ 0 0 {pad_w} {pad_h} ]".encode("ascii")
    assert orig in raw, f"expected {orig!r} in generated PDF"
    replacement_body = b"/MediaBox [" + mediabox_expr + b"]" + (b" " + extra_page_dict if extra_page_dict else b"")
    if len(replacement_body) > len(orig):
        raise AssertionError(f"replacement {replacement_body!r} longer than {orig!r}; use larger pagesize padding")
    padded = replacement_body.ljust(len(orig), b" ")
    patched = raw.replace(orig, padded, 1)
    assert len(patched) == len(raw)
    path.write_bytes(patched)
    return path


def _build_multipage_pdf(path: Path, page_texts: list[str]) -> Path:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792), pageCompression=0)
    for txt in page_texts:
        c.setFont("Helvetica", 12)
        c.drawString(72, 700, txt)
        c.showPage()
    c.save()
    path.write_bytes(buf.getvalue())
    return path


# ---------------------------------------------------------------------------
# 1. 反向 /MediaBox 与 /CropBox（ISO 32000-1 §7.9.5 任意对角顶点）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["pypdfium2", "pdfminer"])
def test_reversed_mediabox_normalizes_to_positive_geometry(tmp_path: Path, backend: str) -> None:
    pdf_path = _build_patched_pdf(
        tmp_path / "reversed_mediabox.pdf",
        pagesize=(612, 792),
        mediabox_expr=b" 612 792 0 0 ",
        text="Hello Geometry 123",
        x=72.0,
        y=700.0,
    )
    doc = PdfParser(backend).parse(pdf_path)
    assert doc.info.page_count == 1
    assert [b.text for b in doc.blocks] == ["Hello Geometry 123"]
    loc = doc.blocks[0].locator
    assert loc.page_width == pytest.approx(612.0)
    assert loc.page_height == pytest.approx(792.0)
    for reg in loc.regions:
        assert 0.0 <= reg.x0 <= reg.x1 <= 612.0
        assert 0.0 <= reg.y0 <= reg.y1 <= 792.0
    for frag in doc.blocks[0].fragments:
        assert 0.0 <= frag.bbox.x0 <= frag.bbox.x1 <= 612.0
        assert 0.0 <= frag.bbox.y0 <= frag.bbox.y1 <= 792.0


def test_reversed_mediabox_backends_agree_on_geometry(tmp_path: Path) -> None:
    pdf_path = _build_patched_pdf(
        tmp_path / "reversed_agree.pdf",
        pagesize=(612, 792),
        mediabox_expr=b" 612 792 0 0 ",
        text="HelloAgreement",
        x=72.0,
        y=700.0,
    )
    doc_a = PdfParser("pypdfium2").parse(pdf_path)
    doc_b = PdfParser("pdfminer").parse(pdf_path)
    assert [b.text for b in doc_a.blocks] == [b.text for b in doc_b.blocks] == ["HelloAgreement"]
    loc_a = doc_a.blocks[0].locator
    loc_b = doc_b.blocks[0].locator
    assert loc_a.page_width == pytest.approx(loc_b.page_width)
    assert loc_a.page_height == pytest.approx(loc_b.page_height)
    assert loc_a.regions[0].x0 == pytest.approx(72.0, abs=1.0)
    assert loc_b.regions[0].x0 == pytest.approx(72.0, abs=1.0)
    assert loc_a.regions[0].y0 == pytest.approx(loc_b.regions[0].y0, abs=3.0)


@pytest.mark.parametrize("backend", ["pypdfium2", "pdfminer"])
def test_reversed_cropbox_normalizes_to_positive_geometry(tmp_path: Path, backend: str) -> None:
    # 使用大号数字占位的初始 MediaBox 以便塞入同时含 /MediaBox 与反向 /CropBox 的页字典项
    pdf_path = _build_patched_pdf(
        tmp_path / "reversed_cropbox.pdf",
        pagesize=(1000000000000000, 1000000000000000),
        mediabox_expr=b"0 0 612 792",
        extra_page_dict=b"/CropBox [612 792 0 0]",
        text="CropBoxText",
        x=72.0,
        y=700.0,
    )
    doc = PdfParser(backend).parse(pdf_path)
    assert [b.text for b in doc.blocks] == ["CropBoxText"]
    loc = doc.blocks[0].locator
    assert loc.page_width == pytest.approx(612.0)
    assert loc.page_height == pytest.approx(792.0)
    assert 0.0 <= loc.regions[0].x0 <= loc.regions[0].x1 <= 612.0
    assert 0.0 <= loc.regions[0].y0 <= loc.regions[0].y1 <= 792.0


def test_shifted_reversed_mediabox_backends_agree_on_geometry(tmp_path: Path) -> None:
    # 非零起点的反向矩形 [712 892 100 100]，绘制点 (172, 800) 在框内偏移应为 x≈72, y≈80..92
    pdf_path = _build_patched_pdf(
        tmp_path / "shifted_reversed.pdf",
        pagesize=(100000, 100000),
        mediabox_expr=b"712 892 100 100",
        text="ShiftedOriginText",
        x=172.0,
        y=800.0,
    )
    doc_a = PdfParser("pypdfium2").parse(pdf_path)
    doc_b = PdfParser("pdfminer").parse(pdf_path)
    assert [b.text for b in doc_a.blocks] == [b.text for b in doc_b.blocks] == ["ShiftedOriginText"]
    assert doc_a.blocks[0].locator.page_width == pytest.approx(612.0)
    assert doc_b.blocks[0].locator.page_width == pytest.approx(612.0)
    assert doc_a.blocks[0].locator.regions[0].x0 == pytest.approx(72.0, abs=1.0)
    assert doc_b.blocks[0].locator.regions[0].x0 == pytest.approx(72.0, abs=1.0)
    assert doc_a.blocks[0].locator.regions[0].y0 == pytest.approx(doc_b.blocks[0].locator.regions[0].y0, abs=3.0)


# ---------------------------------------------------------------------------
# 2. 退化页面框（零宽 / 零高）抛 UnsupportedDocumentError 且不泄露路径或正文
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["pypdfium2", "pdfminer"])
@pytest.mark.parametrize(
    "box_expr",
    [
        b"0 0 0 0",
        b"100 100 100 200",
        b"100 200 300 200",
    ],
    ids=["zero-box", "zero-width", "zero-height"],
)
def test_degenerate_mediabox_raises_unsupported_without_leaking_path_or_text(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    backend: str,
    box_expr: bytes,
) -> None:
    secret_dir = tmp_path / "secret_dir_alpha99"
    secret_dir.mkdir()
    secret_text = "CONFIDENTIAL_TEXT_PAYLOAD_8848"
    pdf_path = _build_patched_pdf(
        secret_dir / "private_contract_file.pdf",
        pagesize=(100000, 100000),
        mediabox_expr=box_expr,
        text=secret_text,
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(UnsupportedDocumentError) as exc_info:
            PdfParser(backend).parse(pdf_path)
    assert not isinstance(exc_info.value, ValidationError)
    msg = str(exc_info.value)
    assert "secret_dir_alpha99" not in msg
    assert "private_contract_file" not in msg
    assert secret_text not in msg
    for rec in caplog.records:
        rendered = rec.getMessage()
        assert "secret_dir_alpha99" not in rendered
        assert "private_contract_file" not in rendered
        assert secret_text not in rendered


# ---------------------------------------------------------------------------
# 3. 倒置字符框与非有限坐标（NaN / Inf）防护
# ---------------------------------------------------------------------------


def test_inverted_charbox_in_pypdfium2_is_normalized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdfium2 as pdfium

    pdf_path = _build_multipage_pdf(tmp_path / "inv_char_pdfium.pdf", ["InvertedBox"])
    real_get_charbox = pdfium.PdfTextPage.get_charbox

    def inverted_charbox(self, index: int, loose: bool = False):
        fx0, fbottom, fx1, ftop = real_get_charbox(self, index, loose=loose)
        # 故意把左右、上下颠倒，模拟异常字体矩阵
        return (fx1, ftop, fx0, fbottom)

    monkeypatch.setattr(pdfium.PdfTextPage, "get_charbox", inverted_charbox)
    doc = PdfParser("pypdfium2").parse(pdf_path)
    assert [b.text for b in doc.blocks] == ["InvertedBox"]
    for frag in doc.blocks[0].fragments:
        assert frag.bbox.x0 <= frag.bbox.x1
        assert frag.bbox.y0 <= frag.bbox.y1


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_charbox_in_pypdfium2_raises_unsupported_document_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_val: float,
) -> None:
    import pypdfium2 as pdfium

    pdf_path = _build_multipage_pdf(tmp_path / "nan_char_pdfium.pdf", ["SomeText"])
    monkeypatch.setattr(pdfium.PdfTextPage, "get_charbox", lambda self, index, loose=False: (bad_val, 700.0, 80.0, 712.0))
    with pytest.raises(UnsupportedDocumentError):
        PdfParser("pypdfium2").parse(pdf_path)


def test_inverted_charbox_in_pdfminer_is_normalized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pdfminer.layout import LTChar

    pdf_path = _build_multipage_pdf(tmp_path / "inv_char_pdfminer.pdf", ["InvertedBox"])
    orig_init = LTChar.__init__

    def inverted_ltchar_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        x0, y0, x1, y1 = self.bbox
        self.bbox = (x1, y1, x0, y0)

    monkeypatch.setattr(LTChar, "__init__", inverted_ltchar_init)
    doc = PdfParser("pdfminer").parse(pdf_path)
    assert [b.text for b in doc.blocks] == ["InvertedBox"]
    for frag in doc.blocks[0].fragments:
        assert frag.bbox.x0 <= frag.bbox.x1
        assert frag.bbox.y0 <= frag.bbox.y1


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_charbox_raises_unsupported_document_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_val: float,
) -> None:
    from pdfminer.layout import LTChar

    pdf_path = _build_multipage_pdf(tmp_path / "nan_char.pdf", ["SomeText"])
    orig_init = LTChar.__init__

    def bad_ltchar_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.bbox = (bad_val, 700.0, 80.0, 712.0)

    monkeypatch.setattr(LTChar, "__init__", bad_ltchar_init)
    with pytest.raises(UnsupportedDocumentError):
        PdfParser("pdfminer").parse(pdf_path)


# ---------------------------------------------------------------------------
# 4. 资源上限（max_pages / max_chars）与异常安全包装
# ---------------------------------------------------------------------------


def test_pdf_parser_default_resource_bounds() -> None:
    parser = PdfParser()
    assert parser.max_pages == 2_000
    assert parser.max_chars == 2_000_000


def test_max_pages_exceeded_raises_unsupported_document_error(tmp_path: Path) -> None:
    pdf_path = _build_multipage_pdf(tmp_path / "three_pages.pdf", ["Page 1", "Page 2", "Page 3"])
    assert PdfParser(max_pages=3).parse(pdf_path).info.page_count == 3
    with pytest.raises(UnsupportedDocumentError, match="PDF 页数超过上限"):
        PdfParser(max_pages=2).parse(pdf_path)


@pytest.mark.parametrize("backend", ["pypdfium2", "pdfminer"])
def test_max_chars_exceeded_streams_and_raises_unsupported(tmp_path: Path, backend: str) -> None:
    pdf_path = _build_multipage_pdf(
        tmp_path / "many_chars.pdf",
        ["ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"],
    )
    with pytest.raises(UnsupportedDocumentError, match="PDF 字符数超过上限"):
        PdfParser(backend, max_chars=20).parse(pdf_path)


def test_max_chars_stops_streaming_early_and_closes_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = _build_multipage_pdf(tmp_path / "stream_bound.pdf", ["Hello"])
    yielded = 0
    closed = False

    class HugeStreamBackend:
        name = "huge"
        library_version = "huge 1.0"

        def open(self, path: Path) -> None:
            pass

        def pages(self) -> list[PdfPageInfo]:
            return [PdfPageInfo(page_number=1, width=612.0, height=792.0, rotation=0)]

        def iter_chars(self, page_number: int):
            nonlocal yielded
            from citecell.models import PdfChar

            for idx in range(1_000_000):
                yielded += 1
                yield PdfChar(text="A", bbox=BBox(x0=10.0, y0=10.0, x1=15.0, y1=20.0))

        def close(self) -> None:
            nonlocal closed
            closed = True

    monkeypatch.setattr("citecell.parsing.pdf.parser.load_backend", lambda _name: HugeStreamBackend())
    with pytest.raises(UnsupportedDocumentError, match="PDF 字符数超过上限"):
        PdfParser(max_chars=20).parse(pdf_path)
    assert yielded == 21
    assert closed is True


@pytest.mark.parametrize(
    "exc_to_raise",
    [
        ZeroDivisionError("division by zero with SECRET_BODY_TEXT"),
        OverflowError("float overflow at /secret/path/doc.pdf"),
        ValueError("bad value SECRET_BODY_TEXT"),
        RuntimeError("unexpected crash /secret/path/doc.pdf"),
    ],
)
def test_unexpected_exceptions_in_parse_are_wrapped_without_leaking_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc_to_raise: Exception,
) -> None:
    secret_dir = tmp_path / "classified_folder"
    secret_dir.mkdir()
    pdf_path = _build_multipage_pdf(secret_dir / "sensitive_name.pdf", ["SECRET_BODY_TEXT"])
    parser = PdfParser()
    monkeypatch.setattr(parser.layout, "build_blocks", lambda *a, **kw: (_ for _ in ()).throw(exc_to_raise))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(UnsupportedDocumentError) as exc_info:
            parser.parse(pdf_path)

    err_text = str(exc_info.value)
    assert "classified_folder" not in err_text
    assert "sensitive_name" not in err_text
    assert "SECRET_BODY_TEXT" not in err_text
    assert "/secret/path/doc.pdf" not in err_text
    assert exc_info.value.__cause__ is None

    logged = " ".join(r.getMessage() for r in caplog.records)
    assert type(exc_to_raise).__name__ in logged
    assert "classified_folder" not in logged
    assert "sensitive_name" not in logged
    assert "SECRET_BODY_TEXT" not in logged
    assert "/secret/path/doc.pdf" not in logged


# ---------------------------------------------------------------------------
# 5. 许可证隔离：不得导入 fitz / pymupdf
# ---------------------------------------------------------------------------


def test_no_fitz_or_pymupdf_in_sys_modules() -> None:
    import citecell.parsing.pdf  # noqa: F401

    assert not ({"fitz", "pymupdf"} & set(sys.modules))
