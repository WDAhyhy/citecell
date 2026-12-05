"""Unit & regression tests for v2 deterministic value-normalization and verifier hardening.

Covers general real-world CJK document patterns without altering any M1 safety guarantees:
- Traditional Chinese numerals, money (人民幣/萬元/億元/圓), units (個/日曆天), and enum/boolean folding
- Single-codepoint CJK compatibility ideographs (e.g., U+F98E 年 -> 年) preserving 1-to-1 offsets
- PDF layout spacing inside Chinese dates and between money numbers and scale/unit
- Trailing currency markers (e.g., 14.28亿元人民币, 2.5億元人民幣)
- Calendar-day unit synonyms (日历天 / 日曆天 / 自然天)
- Exact unit conversions (年 -> 月 ×12, 周 -> 天 ×7) while keeping ambiguous/bare mismatches rejected
- Numeric quote-boundary check distinguishing Chinese clause commas from thousands separators
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from citecell.interfaces import ValueParseError
from citecell.models import (
    Block,
    BlockKind,
    Candidate,
    DateValue,
    DocFormat,
    DocumentInfo,
    DocxLocator,
    EnumOption,
    EnumValue,
    EvidenceClaim,
    ExtractionMethod,
    IssueCode,
    KeySpec,
    MoneyValue,
    NumberValue,
    ParsedDocument,
    Status,
    ValueType,
)
from citecell.values import ValueNormalizerV1
from citecell.values._common import t2s_fold, width_fold
from citecell.verify import Verifier

N = ValueNormalizerV1()
DOC_ID = "0123456789abcdef"

MONEY = KeySpec(key="合同金额", value_type=ValueType.MONEY)
DATE = KeySpec(key="签订日期", value_type=ValueType.DATE)
MONTHS = KeySpec(key="质保期", value_type=ValueType.NUMBER, unit="月")
DAYS = KeySpec(key="工期要求", value_type=ValueType.NUMBER, unit="天")
PROC_ENUM = KeySpec(
    key="采购方式",
    value_type=ValueType.ENUM,
    enum_options=[
        EnumOption(value="公开招标"),
        EnumOption(value="单一来源"),
        EnumOption(value="竞争性谈判"),
    ],
)


def _doc(text: str) -> ParsedDocument:
    info = DocumentInfo(
        doc_id=DOC_ID,
        sha256=DOC_ID + "0" * 48,
        format=DocFormat.DOCX,
        size_bytes=1,
        parser_name="test",
        parser_version="0",
    )
    b = Block(
        doc_id=DOC_ID,
        block_id="para1",
        kind=BlockKind.PARAGRAPH,
        text=text,
        order=0,
        locator=DocxLocator(body_index=0, paragraph_number=1),
    )
    return ParsedDocument(info=info, blocks=[b])


def _verify(text: str, spec: KeySpec, quote: str, value: str):
    c = Candidate(
        doc_id=DOC_ID,
        key=spec.key,
        value_text=value,
        evidence=[EvidenceClaim(block_id="para1", quote=quote)],
        method=ExtractionMethod.LLM,
        producer_id="llm:test",
    )
    return Verifier().verify(c, _doc(text), spec)


def test_width_and_t2s_fold_preserve_exact_length():
    samples = [
        "2025\uf98e4月17日",
        "人民幣6,993.41萬元",
        "公開招標與單一來源",
        "保產3個月，工期60日曆天",
    ]
    for s in samples:
        assert len(width_fold(s)) == len(s)
        assert len(t2s_fold(s)) == len(s)
    assert width_fold("2025\uf98e4月17日") == "2025年4月17日"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("人民幣6,993.41萬元", Decimal("69934100")),
        ("2.5億元人民幣", Decimal("250000000")),
        ("14.28亿元人民币", Decimal("1428000000")),
        ("91,245.6万元人民币", Decimal("912456000")),
        ("人民币 12.64 亿元", Decimal("1264000000")),
        ("35.23 亿元", Decimal("3523000000")),
        ("2004.4944 万元", Decimal("20044944")),
        ("貳佰萬圓整", Decimal("2000000")),
    ],
)
def test_money_traditional_spacing_and_suffix(text: str, expected: Decimal):
    assert N.parse_value(text, MONEY) == MoneyValue(amount=expected, currency="CNY")
    ms = N.find_mentions(f"金额为{text}。", MONEY)
    assert len(ms) == 1
    assert ms[0].value.amount == expected
    assert f"金额为{text}。"[ms[0].start : ms[0].end] == text


def test_money_unprefixed_space_inside_digits_still_rejected():
    with pytest.raises(ValueParseError):
        N.parse_value("1 234.50元", MONEY)


@pytest.mark.parametrize(
    ("text", "iso"),
    [
        ("2025\uf98e4月17日", "2025-04-17"),
        ("2025 年 8 月 25 日", "2025-08-25"),
        ("2026年6月26 日", "2026-06-26"),
        ("2026年1 1月18日", "2026-11-18"),
        ("2025年4月17號", "2025-04-17"),
    ],
)
def test_date_compat_ideograph_and_pdf_spacing(text: str, iso: str):
    assert N.parse_value(text, DATE) == DateValue(iso=iso, precision="day")
    sentence = f"於{text}簽訂"
    ms = N.find_mentions(sentence, DATE)
    assert len(ms) == 1
    assert ms[0].value.iso == iso
    assert sentence[ms[0].start : ms[0].end] == text


def test_traditional_enum_matching_preserves_offsets():
    sentence = "本次採用公開招標方式採購。"
    assert N.parse_value("公開招標", PROC_ENUM) == EnumValue(value="公开招标")
    ms = N.find_mentions(sentence, PROC_ENUM)
    assert len(ms) == 1
    assert ms[0].value == EnumValue(value="公开招标")
    assert sentence[ms[0].start : ms[0].end] == "公開招標"


@pytest.mark.parametrize("surface,num", [("60日历天", 60), ("30日曆天", 30), ("45自然天", 45)])
def test_calendar_day_synonyms(surface: str, num: int):
    rec = _verify(f"工期要求：{surface}。", DAYS, f"工期要求：{surface}", surface)
    assert rec.status == Status.GROUNDED
    assert rec.value == NumberValue(value=Decimal(num), unit="天")


def test_exact_year_to_month_conversion_in_verifier():
    # Verbatim "2年" -> exact conversion to 24 月
    rec = _verify("质量保证期为2年。", MONTHS, "质量保证期为2年", "2年")
    assert rec.status == Status.GROUNDED
    assert rec.value == NumberValue(value=Decimal(24), unit="月")

    # Converted value "36个月" citing "3年" -> grounded
    rec2 = _verify("提供3年质保服务。", MONTHS, "提供3年质保服务", "36个月")
    assert rec2.status == Status.GROUNDED
    assert rec2.value == NumberValue(value=Decimal(36), unit="月")

    # Traditional "3個月"
    rec3 = _verify("保產3個月。", MONTHS, "保產3個月", "3個月")
    assert rec3.status == Status.GROUNDED
    assert rec3.value == NumberValue(value=Decimal(3), unit="月")


def test_ambiguous_or_bare_unit_mismatch_still_rejected():
    # Bare "12" against "12年" for spec unit="月" MUST stay UNIT_MISMATCH (acc_14 invariant)
    rec = _verify("合同期限为12年。", MONTHS, "合同期限为12年", "12")
    assert rec.status == Status.NEEDS_REVIEW
    assert IssueCode.UNIT_MISMATCH in {i.code for i in rec.issues}

    # Inexact "2年" against spec unit="天" MUST stay UNIT_MISMATCH
    rec2 = _verify("工期为2年。", DAYS, "工期为2年", "2年")
    assert rec2.status == Status.NEEDS_REVIEW
    assert IssueCode.UNIT_MISMATCH in {i.code for i in rec2.issues}

    # Wrong converted number "2个月" against "2年" MUST stay NEEDS_REVIEW
    rec3 = _verify("质量保证期为2年。", MONTHS, "质量保证期为2年", "2个月")
    assert rec3.status == Status.NEEDS_REVIEW


def test_clause_comma_before_date_is_not_numeric_cut():
    rec = _verify("中國北京，2025年4月17日", DATE, "2025年4月17日", "2025年4月17日")
    assert rec.status == Status.GROUNDED
    assert rec.value == DateValue(iso="2025-04-17", precision="day")

    # Numeric comma cut ("11, 200元整" -> "200元整") MUST still be rejected
    rec_cut = _verify("合同金额为11, 200元整。", MONEY, "200元整", "200元整")
    assert rec_cut.status == Status.NEEDS_REVIEW
    assert IssueCode.VALUE_CROSSES_QUOTE_BOUNDARY in {i.code for i in rec_cut.issues}
