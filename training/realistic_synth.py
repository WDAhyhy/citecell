"""Realistic Multi-Archetype Synthetic Document Generator for CiteCell SFT v2.

Pure Python + CiteCell (`torch` / `transformers` / `peft` are NEVER imported here).
Strictly restricted to `TRAIN_KEYSETS` and seeds `< 100_000` (zero OOD keyset or
real-document leakage). All entities, IDs, dates, and numbers are procedurally
synthesized from fictional vocabularies via deterministic `random.Random(seed)`.

Addresses the real-world distribution gaps identified in `docs/REAL_BENCHMARK_RESULTS.md`:
1. Lifecycle-stage negative documents (pre-award RFPs, selection notices, budget sheets)
   containing realistic traps (budget/ceiling amounts, project/RFP IDs, publication/cutoff
   dates, blank counterparty slots) where executed-contract fields must be `null`.
2. Entity abbreviation / self-reference (`本公司` / `公司` / `以下简称“XX”` / `释义` glossary)
   resolved to full legal names with verbatim evidence from the full-name definition block.
3. Seller-perspective disclosures (buyer/seller role disambiguation), rounded overview
   approximations vs exact contract-clause amounts, and board/publication vs signing dates.
4. Rich natural-language prose clauses teaching atomic `value` extraction alongside
   concise, unique, negation-free contextual `quote` selection.
5. Traditional Chinese & HKEX-style disclosures (人民幣/萬元/億元/公開招標/含稅/個/日曆天/釋義)
   and PDF layout whitespace variations (`12.64 亿元`, `2025 年 8 月 25 日`).
6. Realistic multi-section document lengths (30-140 blocks) and high natural field sparsity
   (40%-75% absent rate) matching wild business documents.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

from citecell.models import (
    BooleanValue,
    DateValue,
    DocFormat,
    EnumValue,
    GoldDocument,
    KeySet,
    KeySpec,
    MoneyValue,
    NumberValue,
    PercentValue,
    TextValue,
    ValueType,
)
from citecell.synth.gold import build_gold
from citecell.synth.ir import DocIR, ParaIR, Seg, SheetData, SheetRow, Span, TableIR
from citecell.synth.sampler import ABSENT, sample_value
from citecell.synth.surface import (
    amount_to_uppercase,
    arabic_date,
    cn_date,
    cn_int,
    money_plain,
    money_wan,
    percent_cn,
    percent_sign,
    xlsx_cell_text,
)
from citecell.synth.writers import get_writer

REALISTIC_GENERATOR_VERSION = "synth-v3-realistic-0.2.0"

ARCHETYPES_V2: tuple[str, ...] = (
    "listed_disclosure",
    "hkex_traditional",
    "pre_execution_negative",
    "long_narrative_contract",
    "seller_perspective",
    "realistic_xlsx",
)

ARCHETYPES_V3_EXTRA: tuple[str, ...] = (
    "hkex_glossary_explicit_rhs",
    "issuer_is_seller_buyer_absent",
    "checkbox_and_dense_table",
    "amendment_and_ocr_noise",
)

ARCHETYPES: tuple[str, ...] = ARCHETYPES_V2 + ARCHETYPES_V3_EXTRA

# Fictional entity name pools (Simplified & Traditional) — strictly synthetic
_SIMP_REGIONS = ("云澜", "青禾", "远山", "星海", "宏远", "华辰", "明德", "临川", "素湖", "赤岭", "白沙", "墨岚")
_SIMP_SECTORS = ("示范", "数智", "精密", "新材", "装备", "电子", "能源", "机电", "信息", "工程", "供应", "光学")
_SIMP_CORPS = ("科技有限公司", "股份有限公司", "装备有限公司", "集团有限公司", "工程技术有限公司", "供应链有限公司")
_SIMP_GOVS = ("示范区政务服务中心", "试点市交通建设管理中心", "演练县教育保障中心", "模拟镇村民委员会", "示范大学资产管理处", "演练中心医院采购办")

_TRAD_REGIONS = ("雲瀾", "青禾", "遠山", "星海", "宏遠", "華辰", "明德", "臨川", "素湖", "赤嶺", "白沙", "墨嵐")
_TRAD_SECTORS = ("示範", "數智", "精密", "新材", "裝備", "電子", "能源", "機電", "資訊", "工程", "供應", "光學")
_TRAD_CORPS = ("科技有限公司", "股份有限公司", "裝備有限公司", "集團有限公司", "工程技術有限公司", "供應鏈有限公司")

# Role mapping per allowed training keyset (semantic role -> key name).
# Only TRAIN_KEYSETS are ever present here; OOD keysets are never referenced.
_DOMAIN_ROLES: dict[str, dict[str, str]] = {
    "procurement_v1": {
        "doc_type": "采购合同",
        "doc_type_trad": "採購合同",
        "pre_doc_type": "比选采购文件",
        "id": "合同编号",
        "buyer": "甲方",
        "seller": "乙方",
        "money": "合同金额",
        "date": "签订日期",
        "percent": "付款比例",
        "duration": "质保期",
        "enum": "采购方式",
        "bool": "是否含税",
    },
    "sales_order_v1": {
        "doc_type": "销售供货订单",
        "doc_type_trad": "銷售供貨訂單",
        "pre_doc_type": "采购询单需求书",
        "id": "订单编号",
        "buyer": "买受人",
        "seller": "出卖人",
        "money": "订单总额",
        "date": "交货日期",
        "percent": "预付款比例",
        "duration": "交货期",
        "enum": "结算方式",
        "bool": "运费承担",
    },
    "service_sla_v1": {
        "doc_type": "技术服务协议",
        "doc_type_trad": "技術服務協議",
        "pre_doc_type": "技术服务采购需求书",
        "id": "协议编号",
        "buyer": "委托方",
        "seller": "服务商",
        "money": "服务费总额",
        "date": "生效日期",
        "percent": "尾款比例",
        "duration": "服务周期",
        "enum": "服务等级",
        "bool": "驻场安排",
    },
    "equipment_quote_v1": {
        "doc_type": "设备采购报价单",
        "doc_type_trad": "設備採購報價單",
        "pre_doc_type": "设备采购询价邀请函",
        "id": "报价单号",
        "buyer": "询价单位",
        "seller": "报价单位",
        "money": "报价总额",
        "date": "报价日期",
        "percent": "增值税率",
        "duration": "供货周期",
        "enum": "运输方式",
        "bool": "安装调试",
    },
}

_ENUM_TRAD_MAP: dict[str, str] = {
    "公开招标": "公開招標",
    "邀请招标": "邀請招標",
    "竞争性谈判": "競爭性談判",
    "单一来源": "單一來源",
    "询价": "詢價",
    "电汇": "電匯",
    "银行承兑汇票": "銀行承兌匯票",
    "信用证": "信用證",
    "转账": "轉賬",
    "标准级": "標準級",
    "金牌级": "金牌級",
    "关键业务级": "關鍵業務級",
    "驻场专属级": "駐場專屬級",
    "公路运输": "公路運輸",
    "铁路运输": "鐵路運輸",
    "航空运输": "航空運輸",
    "专车直达": "專車直達",
    "含税": "含稅",
    "不含税": "不含稅",
    "含运费": "含運費",
    "不含运费": "不含運費",
    "提供驻场": "提供駐場",
    "远程支持": "遠程支持",
    "含安装调试": "含安裝調試",
    "不含安装": "不含安裝",
}

_FILLER_CLAUSES_SIMP = (
    "一、履约风险提示：本合同履行过程中如遇宏观政策调整、不可抗力或市场环境重大变化，可能导致合同无法按期全面履行，敬请广大投资者注意投资风险。",
    "二、审议程序说明：本次交易属于公司日常经营业务范畴，未构成《上市公司重大资产重组管理办法》规定的重大资产重组，无需提交股东大会审议。",
    "三、保密与知识产权条款：双方对在合同磋商、签署及履行过程中获知的商业秘密负有严格保密义务，未经对方书面同意不得向第三方披露。",
    "四、违约责任约定：任何一方未按本协议约定履行主要义务的，应向守约方承担相应违约责任；如发生争议，双方应首先通过友好协商方式解决。",
    "五、通知与送达条款：本协议项下所有书面通知均应发送至双方确认的指定联络地址，签收之日即视为有效送达。",
    "六、税务与发票安排：收款方应在收到款项前按国家现行税收法规向付款方开具合法有效的增值税专用发票。",
    "七、合同生效与份数：本协议自双方法定代表人或授权代表签字并加盖公章之日起生效，正本一式肆份，双方各执贰份，具有同等法律效力。",
    "八、附件说明：本文件所附技术规格书、验收标准及进度计划表为协议不可分割的组成部分，与正文具有同等法律约束力。",
)

_FILLER_CLAUSES_TRAD = (
    "上市規則涵義：由於有關交易之最高適用百分比率超過0.1%但低於5%，故根據上市規則第十四A章，該交易須遵守申報及公告規定，惟獲豁免遵守獨立股東批准規定。",
    "董事會確認：董事（包括獨立非執行董事）認為，該合同乃於本集團日常及一般業務過程中按一般商業條款訂立，屬公平合理，並符合本公司及股東之整體利益。",
    "履約風險提示：本合同之實際執行進度受交付條件、現場驗收安排及宏觀環境影響，存在一定不確定性，本公司將依法持續履行信息披露義務。",
    "保密及爭議解決：訂約雙方須對協議條款及商業機密嚴格保密；如因履行本合同產生爭議，雙方應優先友好協商解決。",
)


def _fake_company(rng: random.Random, *, trad: bool = False, allow_gov: bool = False) -> tuple[str, str]:
    """Return `(full_legal_name, short_alias)` using purely fictional components."""
    if allow_gov and not trad and rng.random() < 0.28:
        name = rng.choice(_SIMP_REGIONS) + rng.choice(_SIMP_GOVS)
        return name, name[:4] + "中心"
    if trad:
        r = rng.choice(_TRAD_REGIONS)
        s = rng.choice(_TRAD_SECTORS)
        c = rng.choice(_TRAD_CORPS)
        return f"{r}{s}{c}", f"{r}{s}"
    r = rng.choice(_SIMP_REGIONS)
    s = rng.choice(_SIMP_SECTORS)
    c = rng.choice(_SIMP_CORPS)
    return f"{r}{s}{c}", f"{r}{s}"


def _format_money_realistic(
    rng: random.Random,
    amount: Decimal,
    *,
    trad: bool = False,
    pdf_space: bool = False,
) -> str:
    """Format an exact CNY money amount in diverse wild Chinese announcement styles."""
    sp = " " if pdf_space else ""
    frac = amount != amount.to_integral_value()
    wan_val = amount / Decimal(10000)
    yi_val = amount / Decimal(10**8)
    wan_2dp = wan_val == wan_val.quantize(Decimal("0.01"))
    yi_2dp = amount >= Decimal(10**7) and yi_val == yi_val.quantize(Decimal("0.01"))

    choices: list[str] = []
    if trad:
        if yi_2dp:
            choices.append(f"{yi_val:,.2f}{sp}億元人民幣")
            choices.append(f"人民幣{sp}{yi_val:,.2f}{sp}億元")
        if wan_2dp and amount >= Decimal(10000):
            choices.append(f"人民幣{sp}{wan_val:,.2f}{sp}萬元")
            choices.append(f"{wan_val:,.2f}{sp}萬元人民幣")
        choices.append(f"人民幣{sp}{amount:,.2f}{sp}元")
    else:
        if yi_2dp:
            choices.append(f"{yi_val:,.2f}{sp}亿元人民币")
            choices.append(f"人民币{sp}{yi_val:,.2f}{sp}亿元")
            choices.append(f"{yi_val:,.2f}{sp}亿元")
        if wan_2dp and amount >= Decimal(10000):
            choices.append(f"人民币{sp}{wan_val:,.2f}{sp}万元")
            choices.append(f"{wan_val:,.2f}{sp}万元人民币")
            choices.append(f"{wan_val:,.2f}{sp}万元")
        if not frac and amount >= Decimal(10000) and amount % Decimal(10000) == 0:
            choices.append(money_wan(amount))
            choices.append(amount_to_uppercase(amount, suffix_zheng=True))
        choices.append(f"人民币{sp}{amount:,.2f}元")
        choices.append(f"¥{amount:,.2f}")
        choices.append(money_plain(amount))
    return rng.choice(choices)


def _format_date_realistic(rng: random.Random, d: _dt.date, *, trad: bool = False, pdf_space: bool = False) -> str:
    if pdf_space:
        return rng.choice(
            [
                f"{d.year} 年 {d.month} 月 {d.day} 日",
                f"{d.year}年{d.month}月{d.day} 日",
                f"{d.year}年{d.month}月{d.day}日",
            ]
        )
    if trad:
        return rng.choice([f"{d.year}年{d.month}月{d.day}日", f"{d.year}年{d.month}月{d.day}號", cn_date(d)])
    return rng.choice([arabic_date(d), d.isoformat(), f"{d.year}/{d.month:02d}/{d.day:02d}", cn_date(d)])


def _format_duration_realistic(
    rng: random.Random,
    val: NumberValue,
    *,
    trad: bool = False,
) -> tuple[str, NumberValue]:
    """Return `(surface_text, gold_normalized_value)` including real-world `日历天`, `3年`->`36月`, `3個月`."""
    n = int(val.value)
    unit = val.unit or ""
    if unit == "月":
        # 35% of year-divisible durations appear as `2年` / `3年` / `5年` in real docs (exact ×12)
        if n in (12, 24, 36, 48, 60) and rng.random() < 0.35:
            yrs = n // 12
            surf = f"{yrs}年" if rng.random() < 0.8 else f"{cn_int(yrs)}年"
            return surf, val
        if trad:
            return f"{n}個月", val
        return rng.choice([f"{n}个月", f"{n} 个月", f"{cn_int(n)}个月"]), val
    if unit == "天":
        if trad:
            return rng.choice([f"{n}日曆天", f"{n}天", f"{n}個自然日"]), val
        return rng.choice([f"{n}日历天", f"{n}天", f"{n}自然日", f"{n}日历日"]), val
    return f"{n}{unit}", val


def _format_enum_or_bool(
    rng: random.Random,
    spec: KeySpec,
    val: EnumValue | BooleanValue,
    *,
    trad: bool = False,
) -> str:
    if isinstance(val, BooleanValue):
        target = "true" if val.value else "false"
        forms: list[str] = []
        for opt in spec.enum_options or []:
            if opt.value == target:
                forms.extend(opt.aliases)
        base = rng.choice(forms)
    else:
        forms = []
        for opt in spec.enum_options or []:
            if opt.value == val.value:
                forms = [opt.value, *opt.aliases]
                break
        base = rng.choice(forms)
    if trad and base in _ENUM_TRAD_MAP:
        return _ENUM_TRAD_MAP[base]
    return base


class _RealisticBuilder:
    def __init__(self, rng: random.Random, keyset: KeySet, fmt: str) -> None:
        self.rng = rng
        self.keyset = keyset
        self.specs: dict[str, KeySpec] = {k.key: k for k in keyset.keys}
        self.roles = _DOMAIN_ROLES[keyset.name]
        self.fmt = fmt
        self.spans: list[Span] = []
        self._sid = 0

    def add_span(
        self,
        key: str,
        role: str,
        surface: str,
        *,
        cell_value: Any = None,
        number_format: str | None = None,
        tags: tuple[str, ...] = ("realistic_v2",),
    ) -> Span:
        self._sid += 1
        sp = Span(
            sid=self._sid,
            key=key,
            role=role,
            surface=surface,
            cell_value=cell_value,
            number_format=number_format,
            tags=tags,
        )
        self.spans.append(sp)
        return sp

    def _sample_realistic_facts(
        self,
        *,
        missing_rate: float,
        trad: bool,
        forced_absent: set[str] | None = None,
        forced_present: set[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Sample realistic facts and short aliases for buyer/seller."""
        rng = self.rng
        forced_absent = forced_absent or set()
        forced_present = forced_present or set()
        facts: dict[str, Any] = {}
        aliases: dict[str, str] = {}

        buyer_key = self.roles["buyer"]
        seller_key = self.roles["seller"]
        id_key = self.roles["id"]
        money_key = self.roles["money"]
        dur_key = self.roles["duration"]

        for spec in self.keyset.keys:
            k = spec.key
            if k in forced_absent:
                facts[k] = ABSENT
                continue
            if k not in forced_present and rng.random() < missing_rate:
                facts[k] = ABSENT
                continue

            if k == buyer_key:
                full, short = _fake_company(rng, trad=trad, allow_gov=True)
                facts[k] = TextValue(text=full)
                aliases[k] = short
            elif k == seller_key:
                full, short = _fake_company(rng, trad=trad, allow_gov=False)
                # Ensure buyer and seller are distinct
                while buyer_key in facts and isinstance(facts[buyer_key], TextValue) and full == facts[buyer_key].text:
                    full, short = _fake_company(rng, trad=trad, allow_gov=False)
                facts[k] = TextValue(text=full)
                aliases[k] = short
            elif k == id_key:
                prefix = rng.choice(["HT", "CGHT", "XS", "SLA", "BJ", "XY"])
                facts[k] = TextValue(
                    text=f"{prefix}-{rng.randint(2024, 2026)}-{rng.randint(100, 9999):04d}"
                )
            elif k == money_key:
                # Realistic wider range: 5万 to 18亿
                tier = rng.random()
                if tier < 0.35:
                    # 万元 with 2 decimals, e.g., 6,993.41万元
                    amt = Decimal(rng.randint(15, 9500)) * Decimal(10000) + Decimal(rng.randint(0, 99)) * Decimal(100)
                elif tier < 0.65:
                    # 亿元 range, e.g., 12.64亿元
                    amt = Decimal(rng.randint(100, 2500)) * Decimal(10**6)
                else:
                    amt = Decimal(rng.randrange(50000, 5000000, 500))
                facts[k] = MoneyValue(amount=amt, currency=spec.currency)
            elif k == dur_key and spec.unit == "天":
                facts[k] = NumberValue(
                    value=Decimal(rng.choice([15, 30, 45, 60, 90, 120, 180, 365, 517, 730])),
                    unit="天",
                )
            else:
                facts[k] = sample_value(spec, rng)

        return facts, aliases

    # ------------------------------------------------------------------ Archetype 1 & 5: Listed / Seller Disclosure
    def build_listed_disclosure(self, *, seller_perspective: bool = False) -> tuple[DocIR, dict[str, Any]]:
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        facts, aliases = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.15, 0.30),
            trad=False,
            forced_present={buyer_k, seller_k, money_k},
        )
        buyer_name = facts[buyer_k].text
        seller_name = facts[seller_k].text
        buyer_short = aliases[buyer_k]
        seller_short = aliases[seller_k]

        issuer_is_seller = seller_perspective
        issuer_key = seller_k if issuer_is_seller else buyer_k
        other_key = buyer_k if issuer_is_seller else seller_k
        issuer_name = seller_name if issuer_is_seller else buyer_name
        other_name = buyer_name if issuer_is_seller else seller_name
        other_short = buyer_short if issuer_is_seller else seller_short

        use_glossary = rng.random() < 0.65
        use_approx_summary = rng.random() < 0.40
        pdf_space = (self.fmt == "pdf") and (rng.random() < 0.45)

        blocks: list[ParaIR | TableIR] = []
        blocks.append(
            ParaIR(
                [f"证券代码：68{rng.randint(8000, 8999)} 证券简称：{aliases[issuer_key]} 公告编号：2026-{rng.randint(10, 99)}"],
            )
        )
        blocks.append(
            ParaIR([f"{issuer_name}关于签订日常经营重大{roles['doc_type']}的公告"], heading_level=1)
        )
        blocks.append(
            ParaIR(
                ["本公司董事会及全体董事保证本公告内容不存在任何虚假记载、误导性陈述或者重大遗漏，并对其内容的真实性、准确性和完整性依法承担法律责任。"]
            )
        )

        # Notice / board dates (distractors if signing date is present OR trap if absent!)
        base_d = (
            _dt.date.fromisoformat(facts[date_k].iso)
            if facts[date_k] is not ABSENT
            else _dt.date(2025, 1, 1) + _dt.timedelta(days=rng.randrange(0, 600))
        )
        announce_d = base_d + _dt.timedelta(days=rng.randint(1, 5))
        board_d = base_d - _dt.timedelta(days=rng.randint(2, 10))

        # Section 1: Overview — introduces full legal names + abbreviations ("本公司", "XX简称")
        blocks.append(ParaIR(["一、交易概述"], heading_level=2))
        s1: list[Seg] = []
        s1.append(self.add_span(issuer_key, "value", issuer_name, tags=("alias_resolved",)))
        s1.append("（以下简称“公司”或“本公司”）")
        if facts[date_k] is not ABSENT:
            d_surf = _format_date_realistic(rng, base_d, pdf_space=pdf_space)
            s1.append("于")
            s1.append(self.add_span(date_k, "value", d_surf))
            s1.append("与")
        else:
            s1.append("近日与")
        s1.append(self.add_span(other_key, "value", other_name, tags=("alias_resolved",)))
        s1.append(f"（以下简称“{other_short}”）签订了《{roles['doc_type']}》")
        if facts[id_k] is not ABSENT:
            s1.append("（编号：")
            s1.append(self.add_span(id_k, "value", facts[id_k].text))
            s1.append("）")
        else:
            # Project code distractor when contract ID is absent!
            s1.append(f"（关联项目编号：XM{rng.randint(2025, 2026)}{rng.randint(10000, 99999)}）")

        if issuer_is_seller:
            s1.append(f"，约定{other_short}向本公司采购成套核心设备及配套服务")
        else:
            s1.append(f"，约定本公司向{other_short}采购成套核心设备及配套服务")

        exact_amt: Decimal = facts[money_k].amount
        if use_approx_summary:
            # Approximate rounded overview amount (distractor), ONLY when Section 3 has the exact non-rounded price!
            approx_yi = (exact_amt / Decimal(10**8)).quantize(Decimal("0.1"))
            if approx_yi > 0 and approx_yi * Decimal(10**8) != exact_amt:
                s1.append("，合同总金额约为")
                s1.append(self.add_span(money_k, "distractor", f"人民币{approx_yi}亿元"))
                s1.append("（具体以第三节正式条款约定精确金额为准）。")
            else:
                s1.append("，合同总金额约为")
                s1.append(self.add_span(money_k, "value", _format_money_realistic(rng, exact_amt, pdf_space=pdf_space)))
                s1.append("。")
        else:
            prefix_approx = "约为" if rng.random() < 0.35 else "为"
            s1.append(f"，合同总金额{prefix_approx}")
            s1.append(self.add_span(money_k, "value", _format_money_realistic(rng, exact_amt, pdf_space=pdf_space)))
            s1.append("。")
        blocks.append(ParaIR(s1))

        blocks.append(
            ParaIR(
                [
                    f"公司已于{_format_date_realistic(rng, board_d)}召开董事会审议通过上述事项。本次交易不构成关联交易，亦不构成重大资产重组，无需有关部门另行批准。"
                ]
            )
        )

        # Section 2: Counterparty intro + negation disclaimer (teaches NOT to cite negation clause!)
        blocks.append(ParaIR(["二、交易对方基本情况"], heading_level=2))
        blocks.append(
            ParaIR(
                [
                    f"1、企业名称：{other_name}（简称“{other_short}”）。",
                    f"2、关联关系说明：本公司与{other_name}不存在关联关系，{other_short}亦非失信被执行人。",
                ]
            )
        )

        # Section 3: Main Contract Terms — uses "本公司" / short alias & rich prose clauses!
        blocks.append(ParaIR([f"三、{roles['doc_type']}主要条款"], heading_level=2))
        buyer_ref = other_short if issuer_is_seller else "本公司"
        seller_ref = "本公司" if issuer_is_seller else other_short

        # Mixed table + rich prose clauses
        t_rows: list[list[list[Seg]]] = [
            [["条款项"], ["具体约定内容"]],
            [[roles["buyer"]], [buyer_ref]],
            [[roles["seller"]], [seller_ref]],
        ]
        exact_m_surf = _format_money_realistic(rng, exact_amt, pdf_space=pdf_space)
        money_cell: list[Seg] = [f"总价款为", self.add_span(money_k, "value", exact_m_surf)]
        if facts[bool_k] is not ABSENT:
            b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k])
            money_cell.extend(["（", self.add_span(bool_k, "value", b_surf), "价款）"])
        t_rows.append([[roles["money"]], money_cell])

        if facts[pct_k] is not ABSENT:
            p_surf = percent_sign(facts[pct_k].value) if rng.random() < 0.75 else percent_cn(facts[pct_k].value)
            t_rows.append(
                [
                    [roles["percent"]],
                    ["合同生效后十个工作日内支付总金额的", self.add_span(pct_k, "value", p_surf), "作为约定款项。"],
                ]
            )
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            t_rows.append(
                [
                    [roles["duration"]],
                    ["自设备验收合格之日起不少于", self.add_span(dur_k, "value", dur_surf), "的免费保障与履约周期。"],
                ]
            )
        else:
            # Teach model that contract validity / O&M period is NOT warranty/delivery duration!
            trap_yr = rng.choice([1, 2, 3])
            trap_lbl = rng.choice(["合同有效期", "协议有效期限", "日常运维时间"])
            t_rows.append(
                [
                    [trap_lbl],
                    [f"本协议自双方盖章之日起生效，{trap_lbl}为{trap_yr}年（不含质保/交付周期约定）。"],
                ]
            )
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k])
            t_rows.append(
                [
                    [roles["enum"]],
                    ["本项目采用", self.add_span(enum_k, "value", e_surf), "方式组织实施。"],
                ]
            )
        blocks.append(TableIR(rows=t_rows))

        # Add extra realistic filler clauses & risk factors
        blocks.append(ParaIR(["四、风险提示与其他说明"], heading_level=2))
        n_fill = rng.randint(4, 9)
        for idx in range(n_fill):
            clause = _FILLER_CLAUSES_SIMP[idx % len(_FILLER_CLAUSES_SIMP)]
            if idx == 0:
                clause = f"如{other_short}未能按期履约或发生逾期未交付情形，本公司有权依据约定追究其违约责任。" + clause
            blocks.append(ParaIR([clause]))

        # Optional Section 5: Glossary ("释义") mapping abbreviations to full legal names!
        if use_glossary:
            blocks.append(ParaIR(["五、释义"], heading_level=2))
            g_rows: list[list[list[Seg]]] = [
                [["简称"], ["指代对象（法定全称）"]],
                [["本公司、公司"], [self.add_span(issuer_key, "value", issuer_name, tags=("glossary_def",))]],
                [[other_short], [self.add_span(other_key, "value", other_name, tags=("glossary_def",))]],
                [[f"《{roles['doc_type']}》"], [f"本公司与{other_short}签署的上述正式交易文件"]],
            ]
            blocks.append(TableIR(rows=g_rows))

        blocks.append(ParaIR([f"{issuer_name}董事会"]))
        blocks.append(ParaIR([f"{_format_date_realistic(rng, announce_d)}"]))
        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 2: HKEX Traditional Chinese
    def build_hkex_traditional(self) -> tuple[DocIR, dict[str, Any]]:
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        facts, aliases = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.18, 0.35),
            trad=True,
            forced_present={buyer_k, seller_k, date_k},
        )
        buyer_name = facts[buyer_k].text
        seller_name = facts[seller_k].text
        buyer_short = aliases[buyer_k]
        seller_short = aliases[seller_k]
        issuer_is_seller = rng.random() < 0.35
        issuer_key = seller_k if issuer_is_seller else buyer_k
        other_key = buyer_k if issuer_is_seller else seller_k
        issuer_name = seller_name if issuer_is_seller else buyer_name
        other_name = buyer_name if issuer_is_seller else seller_name
        other_short = buyer_short if issuer_is_seller else seller_short
        pdf_space = (self.fmt == "pdf") and (rng.random() < 0.5)

        sign_d = _dt.date.fromisoformat(facts[date_k].iso)
        announce_d = sign_d + _dt.timedelta(days=rng.randint(1, 3))

        blocks: list[ParaIR | TableIR] = [
            ParaIR(["香港交易及結算所有限公司及香港聯合交易所有限公司對本公告的內容概不負責，對其準確性或完整性亦不發表任何聲明。"]),
            ParaIR([f"{issuer_name} 須予披露交易 — 訂立{roles['doc_type_trad']}"], heading_level=1),
        ]

        # Opening paragraph uses "本公司" and short alias ONLY (full legal names in Glossary!)
        b_ref = other_short if issuer_is_seller else "本公司"
        s_ref = "本公司" if issuer_is_seller else other_short
        intro: list[Seg] = [
            "於",
            self.add_span(date_k, "value", _format_date_realistic(rng, sign_d, trad=True, pdf_space=pdf_space)),
            f"，{b_ref}與{s_ref}訂立{roles['doc_type_trad']}。據此，{s_ref}將向{b_ref}提供約定產品及相關服務。",
        ]
        blocks.append(ParaIR(intro))

        blocks.append(ParaIR([f"{roles['doc_type_trad']}之主要條款"], heading_level=2))
        terms: list[Seg] = [f"1. 訂約方：{roles['buyer']}為{b_ref}；{roles['seller']}為{s_ref}。"]
        blocks.append(ParaIR(terms))

        if facts[money_k] is not ABSENT:
            m_surf = _format_money_realistic(rng, facts[money_k].amount, trad=True, pdf_space=pdf_space)
            m_segs: list[Seg] = ["2. 代價及支付條款：本合同之總代價為", self.add_span(money_k, "value", m_surf)]
            if facts[bool_k] is not ABSENT:
                b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k], trad=True)
                m_segs.extend(["（上述金額為", self.add_span(bool_k, "value", b_surf), "價格）"])
            m_segs.append("。")
            blocks.append(ParaIR(m_segs))
        else:
            # Annual cap trap when actual fixed contract amount is ABSENT!
            cap_yi = Decimal(rng.randint(5, 30)) / Decimal(10)
            cap_segs: list[Seg] = [
                f"2. 預計年度交易金額上限：預計於本年度內，本公司向{other_short}支付之費用上限不超過{cap_yi}億元人民幣（屬框架預估上限，並非固定合同總價"
            ]
            if facts[bool_k] is not ABSENT:
                b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k], trad=True)
                cap_segs.extend(["；所有結算單價均按", self.add_span(bool_k, "value", b_surf), "口徑執行"])
            cap_segs.append("）。")
            blocks.append(ParaIR(cap_segs))

        if facts[id_k] is not ABSENT:
            blocks.append(ParaIR(["3. 單據編號：", self.add_span(id_k, "value", facts[id_k].text), "。"]))
        if facts[pct_k] is not ABSENT:
            p_surf = percent_sign(facts[pct_k].value)
            blocks.append(ParaIR(["4. 支付比例：訂立後支付總代價之", self.add_span(pct_k, "value", p_surf), "。"]))
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k], trad=True)
            facts[dur_k] = dur_gold
            blocks.append(ParaIR(["5. 期限約定：滿", self.add_span(dur_k, "value", dur_surf), "為止。"]))
        else:
            # Realistic HKEX contract validity period (NOT warranty period!)
            trap_yr = rng.choice(["一年", "2年", "8個月"])
            blocks.append(ParaIR([f"5. 合同有效期：本合同有效期{trap_yr}，自{sign_d.year}年{sign_d.month}月{sign_d.day}日起計（未另行約定質保期）。"]))
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k], trad=True)
            blocks.append(ParaIR(["6. 組織方式：經", self.add_span(enum_k, "value", e_surf), "程序確定。"]))

        # Add realistic multi-section body (12-20 blocks) separating terms from distant Glossary ("釋義")
        # so the model practices long-range alias resolution across 3,000-5,000 char HKEX disclosures!
        blocks.append(ParaIR(["訂立本合同之理由及裨益"], heading_level=2))
        for idx in range(rng.randint(8, 14)):
            base_c = _FILLER_CLAUSES_TRAD[idx % len(_FILLER_CLAUSES_TRAD)]
            blocks.append(
                ParaIR([f"({idx + 1}) 本公司與{other_short}長期保持良好業務合作關係。{base_c}"])
            )
        blocks.append(ParaIR(["有關訂約方之資料"], heading_level=2))
        blocks.append(
            ParaIR([f"本公司主要從事核心裝備研發及綜合解決方案服務。{other_short}為依法設立之有限責任公司，主營相關配套產品供應。"])
        )

        # Glossary ("釋義") — THE ONLY place with full legal names for both parties!
        blocks.append(ParaIR(["釋義"], heading_level=2))
        g_rows: list[list[list[Seg]]] = [
            [["詞彙"], ["涵義"]],
            [["「本公司」"], ["指 ", self.add_span(issuer_key, "value", issuer_name, tags=("hkex_glossary",))]],
            [[f"「{other_short}」"], ["指 ", self.add_span(other_key, "value", other_name, tags=("hkex_glossary",))]],
            [["「人民幣」"], ["指 中華人民共和國法定貨幣人民幣"]],
        ]
        blocks.append(TableIR(rows=g_rows))
        blocks.append(ParaIR(["承董事會命", f" {issuer_name}"]))
        blocks.append(ParaIR([f"香港，{_format_date_realistic(rng, announce_d, trad=True)}"]))
        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 3: Pre-Execution Negative Doc
    def build_pre_execution_negative(self) -> tuple[DocIR, dict[str, Any]]:
        """Pre-contract RFP / selection / solicitation document with realistic traps.

        Executed-stage fields (`合同编号`/`订单编号`/`协议编号`, `合同金额`/`订单总额`/`服务费总额`,
        `签订日期`/`生效日期`/`交货日期`, `乙方`/`出卖人`/`服务商`, `付款比例`) are strictly ABSENT
        even though the document contains realistic `项目编号`, `预算金额/最高限价`, and `发布日期/截止日期`!
        """
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        # Pre-execution docs NEVER have executed contract ID, executed amount, signing date, or awarded vendor
        forced_absent = {id_k, seller_k, money_k, date_k, pct_k}
        # Sometimes buyer/duration/enum/bool are specified in the solicitation requirements
        facts, _ = self._sample_realistic_facts(
            missing_rate=0.45,
            trad=False,
            forced_absent=forced_absent,
            forced_present={buyer_k} if rng.random() < 0.8 else set(),
        )

        proj_code = f"{rng.choice(['HFBX', 'ZBCG', 'XJCG', 'BX'])}2026{rng.randint(100, 999)}"
        budget_wan = Decimal(rng.randint(1200, 95000)) / Decimal(100)  # e.g. 20.09万元
        notice_d = _dt.date(2026, rng.randint(1, 12), rng.randint(1, 28))
        cutoff_d = notice_d + _dt.timedelta(days=rng.randint(7, 20))
        buyer_label = facts[buyer_k].text if facts[buyer_k] is not ABSENT else _fake_company(rng, allow_gov=True)[0]

        blocks: list[ParaIR | TableIR] = [
            ParaIR([f"{roles['pre_doc_type']}（采购需求与响应须知）"], heading_level=1),
            ParaIR([f"项目编号：{proj_code}（非正式合同编号，中标签约后另行编号）"]),
            ParaIR([f"文件编制与发布日期：{cn_date(notice_d)}（报价/响应截止日期：{arabic_date(cutoff_d)}）"]),
            ParaIR(["一、项目采购需求概况"], heading_level=2),
        ]

        # Buyer mention (present if not ABSENT)
        if facts[buyer_k] is not ABSENT:
            blocks.append(
                ParaIR(["1、采购需求单位（", roles["buyer"], "）：", self.add_span(buyer_k, "value", facts[buyer_k].text), "。"])
            )
        else:
            blocks.append(ParaIR(["1、项目牵头部门：资产与综合保障科（具体签约主体待审批确定）。"]))

        # Budget / ceiling trap (NOT contract amount!)
        trap_money_label = rng.choice(["项目预算金额", "最高投标限价", "财政控制预算价", "采购估算金额"])
        blocks.append(
            ParaIR(
                [
                    f"2、{trap_money_label}：人民币{budget_wan:.2f}万元（超预算报价作无效响应处理；本文件尚未确定成交供应商及最终签约金额）。"
                ]
            )
        )
        blocks.append(
            ParaIR(
                [
                    f"3、{roles['seller']}：______________（待评审定标后填写）。",
                    f"4、{roles['date']}：____年____月____日（合同文本为拟签草案，尚未正式签署）。",
                ]
            )
        )

        # Requirements that genuinely exist even pre-award (duration, enum, bool)
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            blocks.append(
                ParaIR(["5、期限要求：供应商须提供不少于", self.add_span(dur_k, "value", dur_surf), "的免费履约/质保服务。"])
            )
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k])
            blocks.append(ParaIR(["6、组织形式：本项目拟采用", self.add_span(enum_k, "value", e_surf), "方式进行。"]))
        if facts[bool_k] is not ABSENT:
            b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k])
            blocks.append(ParaIR(["7、报价口径：响应报价须为", self.add_span(bool_k, "value", b_surf), "总包价。"]))

        # Add realistic blank bid/quote table and filler instructions
        blocks.append(ParaIR(["二、响应人须知与空白报价表（附件）"], heading_level=2))
        t_rows: list[list[list[Seg]]] = [
            [["序号"], ["采购品目"], ["预算限价（万元）"], ["响应报价（元）"]],
            [["1"], ["核心设备及集成服务"], [f"{budget_wan:.2f}"], ["（由响应人填报）"]],
            [["合计"], ["项目总预算"], [f"{budget_wan:.2f}"], ["（待开标确定）"]],
        ]
        blocks.append(TableIR(rows=t_rows))
        for i in range(rng.randint(3, 7)):
            blocks.append(ParaIR([_FILLER_CLAUSES_SIMP[i % len(_FILLER_CLAUSES_SIMP)]]))
        blocks.append(ParaIR([f"发布日期：{notice_d.isoformat()}"]))
        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 4: Long Narrative Contract
    def build_long_narrative_contract(self) -> tuple[DocIR, dict[str, Any]]:
        """Long multi-section contract with dense prose clauses, repeated entities, and rich surfaces."""
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        facts, _ = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.15, 0.32),
            trad=False,
            forced_present={buyer_k, seller_k, money_k},
        )
        pdf_space = (self.fmt == "pdf") and (rng.random() < 0.4)
        blocks: list[ParaIR | TableIR] = [ParaIR([f"{roles['doc_type']}（正式签署文本）"], heading_level=1)]

        if facts[id_k] is not ABSENT:
            blocks.append(ParaIR([f"{roles['id']}：", self.add_span(id_k, "value", facts[id_k].text)]))
        else:
            blocks.append(ParaIR([f"归档流水号：GD-{rng.randint(10000, 99999)}（本协议未设独立合同编号）"]))

        blocks.append(ParaIR([f"{roles['buyer']}：", self.add_span(buyer_k, "value", facts[buyer_k].text)]))
        blocks.append(ParaIR([f"{roles['seller']}：", self.add_span(seller_k, "value", facts[seller_k].text)]))

        # Long filler preamble & technical specifications (creates multi-window pressure!)
        blocks.append(ParaIR(["第一条 采购标的与技术规范"], heading_level=2))
        for i in range(rng.randint(8, 18)):
            blocks.append(
                ParaIR(
                    [
                        f"1.{i+1} 供货及实施标准：本批次标的物须符合国家现行质量检测标准与行业安全规范，交付清单及验收细则以附件{i+1}为准。"
                        + _FILLER_CLAUSES_SIMP[i % len(_FILLER_CLAUSES_SIMP)]
                    ]
                )
            )

        blocks.append(ParaIR(["第二条 价款与支付约定"], heading_level=2))
        m_surf = _format_money_realistic(rng, facts[money_k].amount, pdf_space=pdf_space)
        m_upper = amount_to_uppercase(facts[money_k].amount, suffix_zheng=(facts[money_k].amount == facts[money_k].amount.to_integral_value()))
        p_segs: list[Seg] = [
            "2.1 经双方协商一致，本协议总价款为",
            self.add_span(money_k, "value", m_surf),
            f"（大写：{m_upper}）",
        ]
        if facts[bool_k] is not ABSENT:
            b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k])
            p_segs.extend(["，该项目总费用为", self.add_span(bool_k, "value", b_surf), "价"])
        p_segs.append("。")
        blocks.append(ParaIR(p_segs))

        if facts[pct_k] is not ABSENT:
            pct_s = percent_sign(facts[pct_k].value) if rng.random() < 0.7 else percent_cn(facts[pct_k].value)
            blocks.append(
                ParaIR(["2.2 款项支付节点：自协议生效后十个工作日内支付合同总金额的", self.add_span(pct_k, "value", pct_s), "。"])
            )

        blocks.append(ParaIR(["第三条 交付、质保与组织方式"], heading_level=2))
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            blocks.append(
                ParaIR(["3.1 周期与质保：设备交付验收合格之日起执行", self.add_span(dur_k, "value", dur_surf), "的约定保障周期。"])
            )
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k])
            blocks.append(
                ParaIR(["3.2 实施口径：本次合作经双方确认按", self.add_span(enum_k, "value", e_surf), "口径执行。"])
            )

        # More filler sections before signature block
        blocks.append(ParaIR(["第四条 违约责任与争议解决"], heading_level=2))
        for i in range(rng.randint(6, 14)):
            blocks.append(ParaIR([f"4.{i+1} " + _FILLER_CLAUSES_SIMP[i % len(_FILLER_CLAUSES_SIMP)]]))

        if facts[date_k] is not ABSENT:
            d_val = _dt.date.fromisoformat(facts[date_k].iso)
            d_surf = _format_date_realistic(rng, d_val, pdf_space=pdf_space)
            blocks.append(ParaIR([f"{roles['date']}：", self.add_span(date_k, "value", d_surf)]))

        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 6: Realistic XLSX
    def build_realistic_xlsx(self) -> tuple[DocIR, dict[str, Any]]:
        """Realistic Excel workbooks: either fiscal/budget negative sheets or multi-column registers."""
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        is_fiscal_negative = rng.random() < 0.55
        if is_fiscal_negative:
            # Fiscal budget / expenditure detail sheet: almost all contract fields are ABSENT!
            keep_buyer = rng.random() < 0.5
            facts, _ = self._sample_realistic_facts(
                missing_rate=1.0,
                trad=False,
                forced_present={buyer_k} if keep_buyer else set(),
            )
            owner_name = facts[buyer_k].text if keep_buyer else _fake_company(rng, allow_gov=True)[0]
            rows: list[SheetRow] = []
            if keep_buyer:
                rows.append(
                    SheetRow(
                        cells=[
                            "编制单位：",
                            self.add_span(buyer_k, "value", owner_name, cell_value=owner_name),
                            "2026年度财政预算支出明细表",
                        ]
                    )
                )
            else:
                rows.append(SheetRow(cells=[f"{owner_name}2026年度项目绩效预算明细表"]))
            rows.append(SheetRow(cells=["序号", "项目名称", "预算编码", "预算金额（元）", "计划执行周期", "备注"]))
            total = 0
            for idx in range(1, rng.randint(5, 11)):
                b_amt = rng.randrange(50000, 900000, 1000)
                total += b_amt
                rows.append(
                    SheetRow(
                        cells=[
                            idx,
                            f"年度基础设施维护子项{idx}",
                            f"YS2026-{idx:03d}",
                            b_amt,
                            "2026年12月前",
                            "财政预算控制数，未签订合同",
                        ]
                    )
                )
            rows.append(SheetRow(cells=["合计", "", "", total, "", "预算汇总"]))
            return DocIR(fmt="xlsx", layout="perturbed", sheet_name="预算支出明细表", rows=rows), facts

        # Executed contract/order summary sheet with realistic unit headers and sparse absent fields
        facts, _ = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.30, 0.55),
            trad=False,
            forced_present={buyer_k, money_k},
        )
        rows = [
            SheetRow(cells=[f"{roles['doc_type']}台账汇总表"]),
            SheetRow(cells=["字段项目", "正式条款内容", "预算/参考值（非正式）"]),
        ]
        if facts[id_k] is not ABSENT:
            rows.append(SheetRow(cells=[roles["id"], self.add_span(id_k, "value", facts[id_k].text, cell_value=facts[id_k].text), f"XM-{rng.randint(1000,9999)}"]))
        else:
            rows.append(SheetRow(cells=["关联项目编号", f"XM-2026-{rng.randint(1000,9999)}", "非正式合同编号"]))
        rows.append(SheetRow(cells=[roles["buyer"], self.add_span(buyer_k, "value", facts[buyer_k].text, cell_value=facts[buyer_k].text), ""]))
        if facts[seller_k] is not ABSENT:
            rows.append(SheetRow(cells=[roles["seller"], self.add_span(seller_k, "value", facts[seller_k].text, cell_value=facts[seller_k].text), ""]))
        if facts[date_k] is not ABSENT:
            d_dt = _dt.datetime.combine(_dt.date.fromisoformat(facts[date_k].iso), _dt.time())
            rows.append(SheetRow(cells=[roles["date"], self.add_span(date_k, "value", facts[date_k].iso, cell_value=d_dt, number_format="yyyy-mm-dd"), "2026-01-01（计划日）"]))
        if facts[pct_k] is not ABSENT:
            pct_f = float(facts[pct_k].value / 100)
            rows.append(SheetRow(cells=[roles["percent"], self.add_span(pct_k, "value", xlsx_cell_text(pct_f, "0%"), cell_value=pct_f, number_format="0%"), ""]))
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            rows.append(SheetRow(cells=[roles["duration"], self.add_span(dur_k, "value", dur_surf, cell_value=dur_surf), ""]))
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k])
            rows.append(SheetRow(cells=[roles["enum"], self.add_span(enum_k, "value", e_surf, cell_value=e_surf), ""]))
        if facts[bool_k] is not ABSENT:
            b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k])
            rows.append(SheetRow(cells=[roles["bool"], self.add_span(bool_k, "value", b_surf, cell_value=b_surf), ""]))

        # Put money on a separate header-unit sheet or text_yuan cell
        extra_sheets: list[SheetData] = []
        amt = facts[money_k].amount
        if rng.random() < 0.5:
            m_surf = _format_money_realistic(rng, amt)
            rows.append(SheetRow(cells=[roles["money"], self.add_span(money_k, "value", m_surf, cell_value=m_surf), "人民币500万元（预算）"]))
        else:
            wan = amt / Decimal(10000)
            if wan == wan.quantize(Decimal("0.01")):
                cell_v: Any = int(wan) if wan == wan.to_integral_value() else float(wan)
                extra_sheets.append(
                    SheetData(
                        name=f"{roles['money']}明细",
                        rows=[
                            SheetRow(cells=["项目", f"{roles['money']}（万元）", "预算上限（万元）"]),
                            SheetRow(
                                cells=[
                                    roles["doc_type"],
                                    self.add_span(money_k, "value", xlsx_cell_text(cell_v, None), cell_value=cell_v),
                                    float(wan) + 50.0,
                                ]
                            ),
                        ],
                    )
                )
            else:
                cell_v = int(amt) if amt == amt.to_integral_value() else float(amt)
                extra_sheets.append(
                    SheetData(
                        name=f"{roles['money']}明细",
                        rows=[
                            SheetRow(cells=["项目", f"{roles['money']}（元）", "预算上限（元）"]),
                            SheetRow(
                                cells=[
                                    roles["doc_type"],
                                    self.add_span(money_k, "value", xlsx_cell_text(cell_v, None), cell_value=cell_v),
                                    float(amt) + 50000.0,
                                ]
                            ),
                        ],
                    )
                )

        return DocIR(fmt="xlsx", layout="perturbed", sheet_name="要素汇总", rows=rows, extra_sheets=extra_sheets), facts

    # ------------------------------------------------------------------ Archetype 7 (v3): HKEX/CNINFO Explicit RHS Glossary
    def build_hkex_glossary_explicit_rhs(self) -> tuple[DocIR, dict[str, Any]]:
        """Long-range glossary resolution where body uses ONLY short aliases/本公司/買方/賣方
        and full legal names appear ONLY on the RHS of a distant `釋義`/`释义` section.
        Directly targets the 7/24 HKEX/CNINFO short-alias echo failure mode.
        """
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        trad = rng.random() < 0.70
        facts, aliases = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.18, 0.34),
            trad=trad,
            forced_present={buyer_k, seller_k, date_k},
        )
        buyer_name = facts[buyer_k].text
        seller_name = facts[seller_k].text
        buyer_short = aliases[buyer_k]
        seller_short = aliases[seller_k]

        # 40% subsidiary acts as party (so issuer != buyer/seller, matching real HKEX announcements!)
        use_subsidiary = rng.random() < 0.40
        issuer_is_seller = rng.random() < 0.40
        issuer_key = seller_k if issuer_is_seller else buyer_k
        other_key = buyer_k if issuer_is_seller else seller_k
        issuer_name = seller_name if issuer_is_seller else buyer_name
        other_name = buyer_name if issuer_is_seller else seller_name
        other_short = buyer_short if issuer_is_seller else seller_short

        if use_subsidiary:
            parent_full, _ = _fake_company(rng, trad=trad, allow_gov=False)
            while parent_full in (buyer_name, seller_name):
                parent_full, _ = _fake_company(rng, trad=trad, allow_gov=False)
            sub_alias = ("買方" if not issuer_is_seller else "賣方") if trad else ("买方" if not issuer_is_seller else "卖方")
            other_alias = ("賣方" if not issuer_is_seller else "買方") if trad else ("卖方" if not issuer_is_seller else "买方")
            if rng.random() < 0.5:
                sub_alias = aliases[issuer_key]
                other_alias = other_short
        else:
            parent_full = issuer_name
            sub_alias = "本公司"
            other_alias = other_short

        b_ref = other_alias if issuer_is_seller else sub_alias
        s_ref = sub_alias if issuer_is_seller else other_alias
        pdf_space = (self.fmt == "pdf") and (rng.random() < 0.45)

        sign_d = _dt.date.fromisoformat(facts[date_k].iso)
        hist_d = sign_d - _dt.timedelta(days=rng.randint(365, 1100))
        announce_d = sign_d + _dt.timedelta(days=rng.randint(1, 3))
        doc_title = roles["doc_type_trad"] if trad else roles["doc_type"]
        gloss_title = "釋義" if trad else "释义"
        clauses = _FILLER_CLAUSES_TRAD if trad else _FILLER_CLAUSES_SIMP

        blocks: list[ParaIR | TableIR] = []
        if trad:
            blocks.append(ParaIR(["香港交易及結算所有限公司及香港聯合交易所有限公司對本公告的內容概不負責，對其準確性或完整性亦不發表任何聲明。"]))
            blocks.append(ParaIR([f"須予披露交易 — 訂立新{doc_title}（股份代號：{rng.randint(1000, 9999)}）"], heading_level=1))
            blocks.append(ParaIR([f"茲提述本公司日期為{_format_date_realistic(rng, hist_d, trad=True)}之公告，內容有關原協議。"]))
            blocks.append(
                ParaIR([
                    "董事會欣然宣佈，於",
                    self.add_span(date_k, "value", _format_date_realistic(rng, sign_d, trad=True, pdf_space=pdf_space)),
                    f"，{b_ref}與{s_ref}訂立新{doc_title}，據此，{b_ref}同意採購及{s_ref}同意供應約定標的。",
                ])
            )
            blocks.append(ParaIR([f"{doc_title}主要條款"], heading_level=2))
            blocks.append(ParaIR([f"訂約方：(a) {b_ref}（作為{roles['buyer']}）；及 (b) {s_ref}（作為{roles['seller']}）。"]))
        else:
            blocks.append(ParaIR([f"证券代码：60{rng.randint(1000, 9999)} 公告编号：临2026-{rng.randint(10, 99)}"]))
            blocks.append(ParaIR([f"关于签署日常经营{doc_title}的公告"], heading_level=1))
            blocks.append(ParaIR([f"前期背景：公司曾于{_format_date_realistic(rng, hist_d)}就历史合作签署过原框架文件。"]))
            blocks.append(
                ParaIR([
                    "现经协商一致，于",
                    self.add_span(date_k, "value", _format_date_realistic(rng, sign_d, pdf_space=pdf_space)),
                    f"，{b_ref}与{s_ref}正式签署《{doc_title}》，约定由{s_ref}向{b_ref}提供核心设备与服务。",
                ])
            )
            blocks.append(ParaIR(["一、协议核心条款"], heading_level=2))
            blocks.append(ParaIR([f"签约主体：{roles['buyer']}为{b_ref}；{roles['seller']}为{s_ref}。"]))

        if facts[money_k] is not ABSENT:
            m_surf = _format_money_realistic(rng, facts[money_k].amount, trad=trad, pdf_space=pdf_space)
            m_segs: list[Seg] = [
                "代價及價款：本協議固定總價款為" if trad else "合同总价：本协议固定总金额为",
                self.add_span(money_k, "value", m_surf),
            ]
            if facts[bool_k] is not ABSENT:
                b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k], trad=trad)
                m_segs.extend(["（" if trad else "（", self.add_span(bool_k, "value", b_surf), "口徑）" if trad else "口径）"])
            m_segs.append("。")
            blocks.append(ParaIR(m_segs))
        else:
            cap_wan = rng.randint(5000, 30000)
            cap_txt = (
                f"年度上限：截至本年度末，{b_ref}向{s_ref}採購之預計最高年度上限為人民幣{cap_wan:,}萬元（僅作上限控制，並非固定合同總價"
                if trad
                else f"年度上限：本协议项下预计年度交易金额上限为人民币{cap_wan:,}万元（属意向性上限，具体以另行订单为准"
            )
            cap_segs: list[Seg] = [cap_txt]
            if facts[bool_k] is not ABSENT:
                b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k], trad=trad)
                cap_segs.extend(["；结算均按", self.add_span(bool_k, "value", b_surf), "价执行"])
            cap_segs.append("）。")
            blocks.append(ParaIR(cap_segs))

        if facts[id_k] is not ABSENT:
            blocks.append(ParaIR([f"{roles['id']}：", self.add_span(id_k, "value", facts[id_k].text)]))
        if facts[pct_k] is not ABSENT:
            p_surf = percent_sign(facts[pct_k].value)
            blocks.append(ParaIR([f"{roles['percent']}：總價款之" if trad else f"{roles['percent']}：总金额的", self.add_span(pct_k, "value", p_surf), "。"]))
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k], trad=trad)
            facts[dur_k] = dur_gold
            blocks.append(ParaIR([f"{roles['duration']}：自驗收合格起" if trad else f"{roles['duration']}：自验收合格起", self.add_span(dur_k, "value", dur_surf), "。"]))
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k], trad=trad)
            blocks.append(ParaIR([f"{roles['enum']}：採用" if trad else f"{roles['enum']}：采用", self.add_span(enum_k, "value", e_surf), "方式確定。" if trad else "方式确定。"]))

        # Long body separation (10-16 blocks) so model must resolve aliases across long distance
        blocks.append(ParaIR(["交易理由及內部監控措施" if trad else "二、交易背景及对公司的影响"], heading_level=2))
        for idx in range(rng.randint(9, 15)):
            blocks.append(ParaIR([f"({idx + 1}) {b_ref}與{s_ref}按一般商業條款履約。" if trad else f"（{idx + 1}）{b_ref}与{s_ref}遵循公允定价原则。", clauses[idx % len(clauses)]]))

        # Distant Glossary — paragraph lines (60%) OR table (40%), ALWAYS matching real HKEX/CNINFO RHS style!
        blocks.append(ParaIR([gloss_title], heading_level=2))
        blocks.append(ParaIR(["於本公告內，除文義另有所指外，下列詞彙具有以下涵義：" if trad else "本公告中，除非文义另有所指，下列简称具有如下含义："]))
        if rng.random() < 0.60:
            if use_subsidiary:
                blocks.append(ParaIR([f"「本公司」 指 {parent_full}，一家於聯交所上市之公司" if trad else f"“本公司” 指 {parent_full}"]))
            l_q, r_q = ("「", "」") if trad else ("“", "”")
            sub_desc = "，一家依法註冊成立之有限責任公司" if trad else "，依法存续的有限责任公司"
            other_desc = "，一家依法成立之獨立第三方企業" if trad else "，独立第三方交易对手"
            blocks.append(ParaIR([f"{l_q}{sub_alias}{r_q} 指 ", self.add_span(issuer_key, "value", issuer_name, tags=("glossary_rhs",)), sub_desc]))
            blocks.append(ParaIR([f"{l_q}{other_alias}{r_q} 指 ", self.add_span(other_key, "value", other_name, tags=("glossary_rhs",)), other_desc]))
            blocks.append(ParaIR([f"{l_q}人民幣{r_q} 指 中華人民共和國法定貨幣人民幣" if trad else "“元、万元” 指 人民币元、人民币万元"]))
        else:
            g_rows: list[list[list[Seg]]] = [["詞彙" if trad else "简称", "涵義" if trad else "指代全称"]]
            g_rows = [
                [["詞彙" if trad else "简称"], ["涵義" if trad else "指代全称"]],
                [[f"「{sub_alias}」" if trad else sub_alias], ["指 ", self.add_span(issuer_key, "value", issuer_name, tags=("glossary_rhs",))]],
                [[f"「{other_alias}」" if trad else other_alias], ["指 ", self.add_span(other_key, "value", other_name, tags=("glossary_rhs",))]],
            ]
            if use_subsidiary:
                g_rows.append([["「本公司」" if trad else "本公司"], [f"指 {parent_full}"]])
            blocks.append(TableIR(rows=g_rows))

        blocks.append(ParaIR([f"承董事會命 {parent_full}" if trad else f"{parent_full}董事会"]))
        blocks.append(ParaIR([f"{_format_date_realistic(rng, announce_d, trad=trad)}"]))
        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 8 (v3): Seller-Issuer / Buyer-Absent
    def build_issuer_is_seller_buyer_absent(self) -> tuple[DocIR, dict[str, Any]]:
        """Listed seller/contractor announces winning a bid or signing a major sales contract,
        where the issuer is strictly the SELLER (`乙方`/`出卖人`/`服务商`/`报价单位`) and the
        BUYER is either exempt/omitted (`某客户`/ABSENT, 65%) or named only in a single inner clause (35%).
        Directly targets the 5/24 seller-as-buyer role confusion cluster.
        """
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        buyer_is_absent = rng.random() < 0.65
        forced_absent = {buyer_k} if buyer_is_absent else set()
        forced_present = {seller_k, money_k} if buyer_is_absent else {buyer_k, seller_k, money_k}
        if rng.random() < 0.55:
            forced_absent.add(id_k)

        facts, aliases = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.22, 0.38),
            trad=False,
            forced_absent=forced_absent,
            forced_present=forced_present,
        )
        seller_name = facts[seller_k].text
        seller_short = aliases[seller_k]
        buyer_name = facts[buyer_k].text if facts[buyer_k] is not ABSENT else None
        pdf_space = (self.fmt == "pdf") and (rng.random() < 0.45)

        base_d = (
            _dt.date.fromisoformat(facts[date_k].iso)
            if facts[date_k] is not ABSENT
            else _dt.date(2025, 6, 1) + _dt.timedelta(days=rng.randrange(0, 450))
        )
        announce_d = base_d + _dt.timedelta(days=rng.randint(1, 4))

        blocks: list[ParaIR | TableIR] = [
            ParaIR([f"证券代码：00{rng.randint(2000, 2999)} 证券简称：{seller_short} 公告编号：2026-{rng.randint(10, 180)}"]),
            ParaIR([f"{seller_name}关于签订重大销售供货合同的公告"], heading_level=1),
            ParaIR(["本公司及董事会全体成员保证信息披露内容的真实、准确、完整，没有虚假记载、误导性陈述或重大遗漏。"]),
            ParaIR(["一、合同签署基本情况"], heading_level=2),
        ]

        exempt_label = rng.choice(["某重要客户", "客户A", "境内某国有企业客户", "特定行业客户"])
        s1: list[Seg] = [
            "近日，",
            self.add_span(seller_k, "value", seller_name, tags=("seller_issuer",)),
            f"（以下简称“公司”或“{seller_short}”，合同{roles['seller']}）",
        ]
        if facts[date_k] is not ABSENT:
            s1.extend(["于", self.add_span(date_k, "value", _format_date_realistic(rng, base_d, pdf_space=pdf_space))])
        if buyer_is_absent:
            s1.append(f"与{exempt_label}正式签署了《{roles['doc_type']}》，由公司向该客户交付成套智能设备及配套技术服务。")
        else:
            s1.append(f"与客户签署了《{roles['doc_type']}》，由公司作为供货与实施主体向客户交付产品。")
        blocks.append(ParaIR(s1))

        blocks.append(ParaIR(["二、交易对手方说明"], heading_level=2))
        if buyer_is_absent:
            blocks.append(
                ParaIR([
                    f"因本次交易涉及商业秘密及客户保密要求，公司已按交易所规定履行信息豁免披露程序，豁免披露{exempt_label}的具体名称及基本情况。该客户资信良好，与公司不存在关联关系。"
                ])
            )
        else:
            blocks.append(
                ParaIR([
                    f"1、交易对手方（{roles['buyer']}）：",
                    self.add_span(buyer_k, "value", buyer_name, tags=("distant_buyer",)),
                    "。",
                ])
            )
            blocks.append(ParaIR(["2、关联关系：公司与该交易对手方不存在关联关系，亦不构成重大资产重组。"]))

        blocks.append(ParaIR(["三、合同主要条款"], heading_level=2))
        if facts[id_k] is not ABSENT:
            blocks.append(ParaIR([f"1、{roles['id']}：", self.add_span(id_k, "value", facts[id_k].text)]))
        else:
            blocks.append(ParaIR([f"1、项目备案号：JXBJ2026{rng.randint(10000, 99999)}（双方未编列独立正式合同号）"]))

        m_surf = _format_money_realistic(rng, facts[money_k].amount, pdf_space=pdf_space)
        m_segs: list[Seg] = [f"2、{roles['money']}：", self.add_span(money_k, "value", m_surf)]
        if facts[bool_k] is not ABSENT:
            b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k])
            m_segs.extend(["（", self.add_span(bool_k, "value", b_surf), "）"])
        m_segs.append("。")
        blocks.append(ParaIR(m_segs))

        if facts[pct_k] is not ABSENT:
            blocks.append(ParaIR([f"3、{roles['percent']}：合同生效后支付总价款的", self.add_span(pct_k, "value", percent_sign(facts[pct_k].value)), "。"]))
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            blocks.append(ParaIR([f"4、{roles['duration']}：验收合格后", self.add_span(dur_k, "value", dur_surf), "。"]))
        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k])
            blocks.append(ParaIR([f"5、{roles['enum']}：", self.add_span(enum_k, "value", e_surf), "。"]))

        blocks.append(ParaIR(["四、合同履行对上市公司的影响及风险提示"], heading_level=2))
        for i in range(rng.randint(4, 7)):
            blocks.append(ParaIR([_FILLER_CLAUSES_SIMP[i % len(_FILLER_CLAUSES_SIMP)]]))
        blocks.append(ParaIR([f"{seller_name}董事会"]))
        blocks.append(ParaIR([f"{_format_date_realistic(rng, announce_d)}"]))
        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 9 (v3): Checkbox & Dense Table
    def build_checkbox_and_dense_table(self) -> tuple[DocIR, dict[str, Any]]:
        """Enterprise procurement/order/SLA/quote approval form featuring checkbox selections
        (`☑`/`□` and `（√）`/`（ ）`), dense summary tables, and announcement/project ID traps.
        """
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        facts, _ = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.15, 0.28),
            trad=False,
            forced_present={buyer_k, seller_k, money_k, enum_k, bool_k},
        )
        pdf_space = (self.fmt == "pdf") and (rng.random() < 0.35)

        blocks: list[ParaIR | TableIR] = [
            ParaIR([f"{roles['doc_type']}审批与要素确认表"], heading_level=1),
            ParaIR([f"内部立项编号：HFBX2026{rng.randint(100, 999)} | 公告流水号：临2026-{rng.randint(10, 99)}"]),
        ]

        # Build checkbox string for enum (choosing options, marking ONLY the true value!)
        # Note: `☑` is outside GBK/STSong-Light, so PDF uses `（√）` / `[√]` while DOCX uses `☑` / `（√）`.
        enum_spec = self.specs[enum_k]
        chosen_enum = facts[enum_k].value
        all_opts = [o.value for o in (enum_spec.enum_options or [])]
        use_paren_tick = (self.fmt == "pdf") or (rng.random() < 0.50)
        enum_segs: list[Seg] = [f"{roles['enum']}："]
        for idx, opt_val in enumerate(all_opts):
            if idx > 0:
                enum_segs.append("  /  " if use_paren_tick else "  ")
            if opt_val == chosen_enum:
                if use_paren_tick:
                    enum_segs.extend([self.add_span(enum_k, "value", opt_val, tags=("checkbox_checked",)), "（√）"])
                else:
                    enum_segs.extend(["☑", self.add_span(enum_k, "value", opt_val, tags=("checkbox_checked",))])
            else:
                enum_segs.append(f"{opt_val}（ ）" if use_paren_tick else f"□{opt_val}")

        # Build checkbox string for boolean — separate options with `；` to prevent cross-option negation bleed!
        bool_spec = self.specs[bool_k]
        t_lbl = [o.aliases[0] for o in (bool_spec.enum_options or []) if o.value == "true"][0]
        f_lbl = [o.aliases[0] for o in (bool_spec.enum_options or []) if o.value == "false"][0]
        bool_segs: list[Seg]
        if facts[bool_k].value:
            if use_paren_tick:
                bool_segs = [f"{roles['bool']}：", self.add_span(bool_k, "value", t_lbl, tags=("checkbox_checked",)), "（√）；", f"{f_lbl}（ ）"]
            else:
                bool_segs = [f"{roles['bool']}：☑", self.add_span(bool_k, "value", t_lbl, tags=("checkbox_checked",)), f"；□{f_lbl}"]
        else:
            if use_paren_tick:
                bool_segs = [f"{roles['bool']}：{t_lbl}（ ）；", self.add_span(bool_k, "value", f_lbl, tags=("checkbox_checked",)), "（√）"]
            else:
                bool_segs = [f"{roles['bool']}：□{t_lbl}；☑", self.add_span(bool_k, "value", f_lbl, tags=("checkbox_checked",))]

        t_rows: list[list[list[Seg]]] = [
            [["核心字段"], ["正式签约确认内容"]],
            [[roles["buyer"]], [self.add_span(buyer_k, "value", facts[buyer_k].text)]],
            [[roles["seller"]], [self.add_span(seller_k, "value", facts[seller_k].text)]],
        ]
        if facts[id_k] is not ABSENT:
            t_rows.append([[roles["id"]], [self.add_span(id_k, "value", facts[id_k].text)]])
        else:
            t_rows.append([["项目招标编号"], [f"ZBCG-2026-{rng.randint(1000, 9999)}（非正式合同编号）"]])

        m_surf = _format_money_realistic(rng, facts[money_k].amount, pdf_space=pdf_space)
        budget_trap = _format_money_realistic(rng, facts[money_k].amount + Decimal(rng.randrange(50000, 300000, 10000)))
        t_rows.append([[roles["money"]], [self.add_span(money_k, "value", m_surf)]])
        t_rows.append([["前期预算控制价（参考）"], [budget_trap]])

        if facts[date_k] is not ABSENT:
            d_val = _dt.date.fromisoformat(facts[date_k].iso)
            t_rows.append([[roles["date"]], [self.add_span(date_k, "value", _format_date_realistic(rng, d_val, pdf_space=pdf_space))]])
        if facts[pct_k] is not ABSENT:
            t_rows.append([[roles["percent"]], [self.add_span(pct_k, "value", percent_sign(facts[pct_k].value))]])
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            t_rows.append([[roles["duration"]], [self.add_span(dur_k, "value", dur_surf)]])
        blocks.append(TableIR(rows=t_rows))
        blocks.append(ParaIR(["勾选确认项（以打勾项为准）："], heading_level=2))
        blocks.append(ParaIR(enum_segs))
        blocks.append(ParaIR(bool_segs))

        for i in range(rng.randint(3, 6)):
            blocks.append(ParaIR([_FILLER_CLAUSES_SIMP[i % len(_FILLER_CLAUSES_SIMP)]]))
        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts

    # ------------------------------------------------------------------ Archetype 10 (v3): Amendment & OCR/PDF Noise
    def build_amendment_and_ocr_noise(self) -> tuple[DocIR, dict[str, Any]]:
        """Supplemental / renewal agreement contrasting a historical original-contract date
        against the current signing date (or absent current signing date!), validity period vs
        warranty period, and realistic PDF layout whitespace noise.
        """
        rng = self.rng
        roles = self.roles
        buyer_k, seller_k = roles["buyer"], roles["seller"]
        money_k, date_k, id_k = roles["money"], roles["date"], roles["id"]
        pct_k, dur_k, enum_k, bool_k = roles["percent"], roles["duration"], roles["enum"], roles["bool"]

        # 35% of amendments omit the current signing date so model must return null rather than pick historical date!
        omit_current_date = rng.random() < 0.35
        facts, _ = self._sample_realistic_facts(
            missing_rate=rng.uniform(0.20, 0.32),
            trad=False,
            forced_absent={date_k} if omit_current_date else set(),
            forced_present={buyer_k, seller_k, money_k},
        )
        cur_d = (
            _dt.date.fromisoformat(facts[date_k].iso)
            if facts[date_k] is not ABSENT
            else _dt.date(2025, 8, 1) + _dt.timedelta(days=rng.randrange(0, 300))
        )
        orig_d = cur_d - _dt.timedelta(days=rng.randint(380, 1200))
        pub_d = cur_d + _dt.timedelta(days=rng.randint(1, 5))

        blocks: list[ParaIR | TableIR] = [
            ParaIR([f"{roles['doc_type']}之补充与续签协议"], heading_level=1),
            ParaIR([
                f"{roles['buyer']}：", self.add_span(buyer_k, "value", facts[buyer_k].text),
            ]),
            ParaIR([
                f"{roles['seller']}：", self.add_span(seller_k, "value", facts[seller_k].text),
            ]),
        ]
        if facts[id_k] is not ABSENT:
            blocks.append(ParaIR([f"本协议{roles['id']}：", self.add_span(id_k, "value", facts[id_k].text), f"（原历史合同号：OLD-{orig_d.year}-{rng.randint(100,999)}）"]))
        else:
            blocks.append(ParaIR([f"关联历史归档号：OLD-{orig_d.year}-{rng.randint(100, 999)}（本补充协议未另设正式编号）"]))

        # Historical contract date distractor in recital!
        blocks.append(
            ParaIR([
                f"鉴于：双方曾于{_format_date_realistic(rng, orig_d, pdf_space=True)}签署原合作协议，现因原协议履约届满且业务规模扩展，经双方友好协商，就新一期合作条款达成如下正式约定："
            ])
        )

        # Money with deliberate PDF whitespace noise + historical amount distractor
        old_amt = facts[money_k].amount + Decimal(rng.randrange(100000, 500000, 10000))
        m_surf = _format_money_realistic(rng, facts[money_k].amount, pdf_space=True)
        m_segs: list[Seg] = [
            f"一、价款变更：原合同历史结算金额为{_format_money_realistic(rng, old_amt)}；经本次调整，本协议最终{roles['money']}确定为",
            self.add_span(money_k, "value", m_surf),
        ]
        if facts[bool_k] is not ABSENT:
            b_surf = _format_enum_or_bool(rng, self.specs[bool_k], facts[bool_k])
            m_segs.extend(["（上述价款为", self.add_span(bool_k, "value", b_surf), "价）"])
        m_segs.append("。")
        blocks.append(ParaIR(m_segs))

        if facts[pct_k] is not ABSENT:
            blocks.append(ParaIR([f"二、结算节点：协议生效后支付新合同总额的", self.add_span(pct_k, "value", percent_sign(facts[pct_k].value)), "。"]))

        # Validity period vs Warranty/Duration contrast!
        valid_yr = rng.choice([2, 3, 5])
        if facts[dur_k] is not ABSENT:
            dur_surf, dur_gold = _format_duration_realistic(rng, facts[dur_k])
            facts[dur_k] = dur_gold
            blocks.append(
                ParaIR([
                    f"三、期限区分：本协议整体有效期限为{valid_yr}年；其中明确约定的{roles['duration']}为",
                    self.add_span(dur_k, "value", dur_surf),
                    "。",
                ])
            )
        else:
            blocks.append(
                ParaIR([
                    f"三、协议有效期：本补充协议有效期为{valid_yr}年，到期后双方另行协商续期事宜（未另行设定{roles['duration']}）。"
                ])
            )

        if facts[enum_k] is not ABSENT:
            e_surf = _format_enum_or_bool(rng, self.specs[enum_k], facts[enum_k])
            blocks.append(ParaIR([f"四、{roles['enum']}：按", self.add_span(enum_k, "value", e_surf), "执行。"]))

        for i in range(rng.randint(4, 7)):
            blocks.append(ParaIR([_FILLER_CLAUSES_SIMP[i % len(_FILLER_CLAUSES_SIMP)]]))

        if facts[date_k] is not ABSENT:
            blocks.append(
                ParaIR([
                    f"本补充协议{roles['date']}：",
                    self.add_span(date_k, "value", _format_date_realistic(rng, cur_d, pdf_space=True)),
                    f"（公告披露日期：{_format_date_realistic(rng, pub_d)}）",
                ])
            )
        else:
            blocks.append(ParaIR([f"（本协议正文未载明具体签署日期；公告发布日期：{_format_date_realistic(rng, pub_d)}）"]))

        return DocIR(fmt=self.fmt, layout="free", blocks=blocks), facts


def generate_realistic_doc(
    *,
    archetype: str,
    keyset: KeySet,
    fmt: DocFormat,
    seed: int,
    sample_index: int,
    out_dir: Path,
) -> tuple[Path, GoldDocument]:
    """Generate one deterministic realistic synthetic document & GoldDocument."""
    if keyset.name not in _DOMAIN_ROLES:
        raise ValueError(f"Unsupported keyset for realistic_synth: {keyset.name!r}")
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(
        f"citecell-realistic-v2|{seed}|{sample_index}|{archetype}|{keyset.name}|{fmt.value}".encode("utf-8")
    ).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))

    effective_fmt = "xlsx" if archetype == "realistic_xlsx" else fmt.value
    if effective_fmt == "xlsx" and archetype != "realistic_xlsx":
        archetype = "realistic_xlsx"

    builder = _RealisticBuilder(rng, keyset, effective_fmt)
    if archetype == "listed_disclosure":
        ir, facts = builder.build_listed_disclosure(seller_perspective=False)
    elif archetype == "seller_perspective":
        ir, facts = builder.build_listed_disclosure(seller_perspective=True)
    elif archetype == "hkex_traditional":
        ir, facts = builder.build_hkex_traditional()
    elif archetype == "pre_execution_negative":
        ir, facts = builder.build_pre_execution_negative()
    elif archetype == "long_narrative_contract":
        ir, facts = builder.build_long_narrative_contract()
    elif archetype == "realistic_xlsx":
        ir, facts = builder.build_realistic_xlsx()
    elif archetype == "hkex_glossary_explicit_rhs":
        ir, facts = builder.build_hkex_glossary_explicit_rhs()
    elif archetype == "issuer_is_seller_buyer_absent":
        ir, facts = builder.build_issuer_is_seller_buyer_absent()
    elif archetype == "checkbox_and_dense_table":
        ir, facts = builder.build_checkbox_and_dense_table()
    elif archetype == "amendment_and_ocr_noise":
        ir, facts = builder.build_amendment_and_ocr_noise()
    else:
        raise ValueError(f"Unknown realistic archetype: {archetype!r}")

    ir.spans = builder.spans
    data, placements = get_writer(effective_fmt)(ir)
    doc_sha = hashlib.sha256(data).hexdigest()
    rel = f"realv2_{sample_index:04d}_{archetype}.{effective_fmt}"
    path = out_dir / rel
    path.write_bytes(data)

    cfg_sha = hashlib.sha256(f"{REALISTIC_GENERATOR_VERSION}|{archetype}|{keyset.name}".encode("utf-8")).hexdigest()
    gold = build_gold(
        ir=ir,
        placements=placements,
        facts=facts,
        keyset=keyset,
        doc_sha256=doc_sha,
        fmt=effective_fmt,
        generator_version=REALISTIC_GENERATOR_VERSION,
        config_sha256=cfg_sha,
        seed=seed,
        sample_index=sample_index,
    )
    return path, gold
