"""值类型子包内共享的字符表与正则片段（纯标准库）。"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal

# 全角 → 半角的逐字符映射，以及单码点 CJK 兼容汉字折叠（如 U+F98E 年 → 年）。
# 严格 1 对 1，长度保持不变，保证 find_mentions 的原文坐标不漂移。
# 不做整串 NFKC：NFKC 会改变长度（如 "㎡" 展开），破坏 start/end。
_WIDTH_TABLE: dict[int, int | str] = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_WIDTH_TABLE[0x3000] = 0x20  # 全角空格
_WIDTH_TABLE[0xFFE5] = "¥"  # ￥ → ¥（单字符对单字符）
for _cp in range(0xF900, 0xFB00):
    _ch = chr(_cp)
    _nf = unicodedata.normalize("NFKC", _ch)
    if len(_nf) == 1 and _nf != _ch:
        _WIDTH_TABLE[_cp] = _nf


def width_fold(text: str) -> str:
    """全角 ASCII、全角空格与单码点 CJK 兼容汉字折叠；长度保持不变。"""
    return text.translate(_WIDTH_TABLE)


# 常见合同/财经/招采高频繁简一对一映射（严格单字符对单字符，不改变长度与偏移，
# 供枚举、布尔选项与单位匹配使用）。
_TRAD_CHARS = (
    "萬億幣圓個曆時週公開招標邀請競爭談判單來詢價綜合評估評審協商聯合體獨立"
    "含稅費轉賬銀承兌匯票運輸陸鐵航專車直達現場駐點遠程標準級鍵業務採購簽訂"
    "協議總額款擔保質維修貨發驗收結算報選開關連賣買雙產設機網資訊號碼條約項"
    "確認執無沒非否對異議請續擴充儲備調試裝載組織屬電證基礎託檔郵"
)
_SIMP_CHARS = (
    "万亿币圆个历时周公开招标邀请竞争谈判单来询价综合评估评审协商联合体独立"
    "含税费转账银承兑汇票运输陆铁航专车直达现场驻点远程标准级键业务采购签订"
    "协议总额款担保质维修货发验收结算报选开关连卖买双产设机网资讯号码条约项"
    "确认执无没非否对异议请续扩充储备调试装载组织属电证基础托档邮"
)
_T2S_TABLE: dict[int, int] = {
    ord(t): ord(s) for t, s in zip(_TRAD_CHARS, _SIMP_CHARS) if t != s
}


def t2s_fold(text: str) -> str:
    """严格一对一繁简折叠（长度不变，保持原文坐标不漂移）。"""
    return text.translate(_T2S_TABLE)


# 中文数字字符（含简体与繁体大写/常用字）
CN_DIGITS: dict[str, int] = {
    "〇": 0, "零": 0,
    "一": 1, "壹": 1,
    "二": 2, "贰": 2, "貳": 2, "两": 2, "兩": 2,
    "三": 3, "叁": 3, "參": 3, "叄": 3,
    "四": 4, "肆": 4,
    "五": 5, "伍": 5,
    "六": 6, "陆": 6, "陸": 6,
    "七": 7, "柒": 7,
    "八": 8, "捌": 8,
    "九": 9, "玖": 9,
}
CN_SMALL_UNITS: dict[str, int] = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
CN_BIG_UNITS: dict[str, int] = {"万": 10**4, "萬": 10**4, "亿": 10**8, "億": 10**8}
CN_UNIT_CHARS = "".join(CN_SMALL_UNITS) + "".join(CN_BIG_UNITS)
CN_DIGIT_CHARS = "".join(CN_DIGITS)
CN_NUMERAL_CHARS = CN_DIGIT_CHARS + "".join(CN_SMALL_UNITS) + "".join(CN_BIG_UNITS)

# 阿拉伯数字（只用 [0-9]，不用 \d，避免混入其他 Unicode 数字）。
# 千分位允许逗号或单个空格；小数点只接受 "."。
NUMERIC = r"(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)"
"""严格数字：千分位仅用逗号，第一组 1–3 位、之后每组恰好 3 位；小数点最多一个。空白不分组。"""

# 仅用于「带货币前缀」的金额（¥/￥/RMB/人民币 之后）：允许空格分组或 PDF 换行产生的逗号后空格，如 "￥1 234.50"、"¥1,849, 500.00"。
NUMERIC_LOOSE = r"(?:[0-9]{1,3}(?:(?:,\s?| )[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)"

SCALE: dict[str, Decimal] = {
    "千": Decimal(1000),
    "万": Decimal(10**4),
    "萬": Decimal(10**4),
    "亿": Decimal(10**8),
    "億": Decimal(10**8),
}

_RUN_RE = re.compile(r"[0-9](?:[0-9,.]*[0-9])?")
_STRICT_RE = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")


def is_strict_numeric(s: str) -> bool:
    """s 是否为合法的严格数字（ASCII，逗号千分位，至多一个小数点）。"""
    return _STRICT_RE.fullmatch(s) is not None


def strict_numeric_tokens(text: str) -> list[tuple[int, int, str]]:
    """扫描文本中的严格数字候选。返回 (start, end, ascii)，坐标为原文坐标（长度与折叠文本一致）。

    规则：
    - 候选为以数字开头、结尾的最大串（数字、`,`、`.`）。全角逗号 `，` 仅当「前段 1–3 位、后段恰好
      3 位」时并入千分位，否则在此切开（"5，5" 为两个数字）。
    - 每个候选整体必须合法，否则整串都不是提及（"12.5.3"、"1,2345" 不产生任何提及）。
    - 空白从不分组（"1 200" 为两个数字）。
    """
    folded = width_fold(text)
    out: list[tuple[int, int, str]] = []
    for m in _RUN_RE.finditer(folded):
        s, e = m.span()
        cuts: list[int] = []
        for i in range(s, e):
            if folded[i] != "," or text[i] != "，":
                continue
            j = i - 1
            while j >= s and folded[j].isdigit():
                j -= 1
            left = folded[j + 1 : i]
            k = i + 1
            while k < e and folded[k].isdigit():
                k += 1
            right = folded[i + 1 : k]
            # 左段：自上一个分隔符（或串首）起的数字；右段：到下一个分隔符（或串尾）的数字
            if not (1 <= len(left) <= 3 and len(right) == 3):
                cuts.append(i)
        bounds_start = [s] + [c + 1 for c in cuts]
        bounds_end = cuts + [e]
        for ps, pe in zip(bounds_start, bounds_end):
            piece = folded[ps:pe]
            if is_strict_numeric(piece):
                out.append((ps, pe, piece))
    return out


def to_decimal(numeric: str) -> Decimal:
    """把 NUMERIC 片段（可含千分位逗号/空格）转换为 Decimal。"""
    return Decimal(numeric.replace(",", "").replace(" ", ""))
