"""End-to-end CiteCell Multi-Source Real-World Pointer Benchmark Runner.

Evaluates `oracle`, base models, and CiteCell-LoRA models through the unmodified
`CiteCellPipeline`, `CoreVerifier`, `SimpleMerger`, and `CiteCellEvaluator` on the
37-document multi-source real-world pointer dataset (`multisource_real_v1`, 13 public
domains across 7 institutional source families, covering PDF, DOCX, and XLSX).

Also computes corpus distribution statistics (blocks, block char length, table cell
share, absent ratio, distractors) and renders the side-by-side **Synthetic-vs-Real
Gap Table** required by `docs/ARCHITECTURE.md` §9 & §10, keeping synthetic and real
numbers strictly separated and never merged into a single score.

All `torch` / `transformers` / `peft` imports remain strictly lazy inside runtime
helpers so CPU unit tests and `oracle` / `noisy_oracle` runs require zero ML imports.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from citecell.backends import (  # noqa: E402
    CachedBackend,
    FileResponseCache,
    NoisyOracleBackend,
    OracleBackend,
    get_profile,
)
from citecell.canonical import canonical_json  # noqa: E402
from citecell.eval import (  # noqa: E402
    CiteCellEvaluator,
    dataset_sha256,
    render_json,
    render_markdown,
    wilson_ci,
)
from citecell.export import write_results_json  # noqa: E402
from citecell.extract.pipeline import build_pipeline  # noqa: E402
from citecell.models import (  # noqa: E402
    AttemptOutcome,
    BlockKind,
    Candidate,
    ChatResponse,
    DataSource,
    DocumentResult,
    ExtractionMethod,
    ExtractionRecord,
    GoldDocument,
    InjectedErrorType,
    Issue,
    IssueCode,
    KeySet,
    ParsedDocument,
    RequestContext,
    RunConfig,
    RunResult,
    Severity,
    Status,
)
from citecell.parsing import build_default_registry  # noqa: E402
from citecell.prompting import parse_llm_output  # noqa: E402
from citecell.synth.keysets import load_keyset  # noqa: E402
from citecell.verify import SimpleMerger, Verifier as CoreVerifier  # noqa: E402
from training.run_benchmark import (  # noqa: E402
    ModelBenchmarkSpec,
    RecordingBackendWrapper,
    _SAFE_ID_RE,
    _fmt_f1_ci,
    _fmt_pct,
    _free_cuda,
    _maybe_read_cuda_peak_mb,
    _maybe_reset_cuda_peak,
    _pool_ood_summaries,
    _safe_run_id,
    parse_models_spec,
)

DEFAULT_POINTER_DIR = REPO_ROOT / "data" / "manifest" / "pointer" / "multisource_real_v1"


@dataclass(frozen=True)
class RealSuiteSpec:
    name: str
    keyset_name: str
    gold_filename: str
    paired_synth_suite: str


REAL_BENCHMARK_SUITES: tuple[RealSuiteSpec, ...] = (
    RealSuiteSpec(
        name="real_procurement",
        keyset_name="procurement_v1",
        gold_filename="real_procurement_gold.json",
        paired_synth_suite="synth_id_hard",
    ),
    RealSuiteSpec(
        name="real_bidding",
        keyset_name="bidding_award_v1",
        gold_filename="real_bidding_gold.json",
        paired_synth_suite="synth_ood_bidding",
    ),
)


def load_real_corpora(
    raw_dir: Path,
    *,
    pointer_dir: Path = DEFAULT_POINTER_DIR,
    suites: Sequence[RealSuiteSpec] = REAL_BENCHMARK_SUITES,
    strict_files: bool = True,
) -> dict[str, tuple[KeySet, list[Path], list[GoldDocument], dict[str, ParsedDocument]]]:
    """Load and parse SHA-256-verified real-world pointer documents."""
    raw_dir = Path(raw_dir)
    pointer_dir = Path(pointer_dir)
    registry = build_default_registry()
    corpora: dict[str, tuple[KeySet, list[Path], list[GoldDocument], dict[str, ParsedDocument]]] = {}

    for suite in suites:
        keyset = load_keyset(suite.keyset_name)
        gold_path = pointer_dir / suite.gold_filename
        raw_golds = json.loads(gold_path.read_text(encoding="utf-8"))
        golds = [GoldDocument.model_validate(item) for item in raw_golds]
        for g in golds:
            if g.source != DataSource.POINTER:
                raise ValueError(f"Real benchmark GoldDocument {g.doc_id} must have source='pointer'")

        paths: list[Path] = []
        parsed_by_id: dict[str, ParsedDocument] = {}
        for g in golds:
            p = raw_dir / f"{g.doc_id}.{g.format.value}"
            if not p.is_file():
                if strict_files:
                    raise FileNotFoundError(f"Missing real document file: {p}")
                continue
            doc = registry.for_path(p).parse(p)
            if doc.info.sha256 != g.doc_sha256:
                raise ValueError(
                    f"SHA-256 mismatch for {p.name}: expected {g.doc_sha256}, got {doc.info.sha256}"
                )
            paths.append(p)
            parsed_by_id[doc.info.doc_id] = doc

        corpora[suite.name] = (keyset, paths, golds, parsed_by_id)
    return corpora


def compute_corpus_stats(
    golds: Sequence[GoldDocument],
    parsed_by_id: Mapping[str, ParsedDocument],
) -> dict[str, Any]:
    """Compute document/block/table/value distribution stats for Synthetic-vs-Real comparison."""
    present_golds = [g for g in golds if g.doc_id in parsed_by_id]
    blocks_per_doc: list[int] = []
    chars_per_doc: list[int] = []
    block_lengths: list[int] = []
    table_cells = 0
    total_blocks = 0
    format_counts: dict[str, int] = {}

    for g in present_golds:
        fmt = g.format.value
        format_counts[fmt] = format_counts.get(fmt, 0) + 1
        pdoc = parsed_by_id[g.doc_id]
        n_b = len(pdoc.blocks)
        blocks_per_doc.append(n_b)
        total_blocks += n_b
        doc_chars = 0
        for b in pdoc.blocks:
            blen = len(b.text)
            block_lengths.append(blen)
            doc_chars += blen
            if b.kind == BlockKind.TABLE_CELL:
                table_cells += 1
        chars_per_doc.append(doc_chars)

    n_rec = sum(len(g.records) for g in present_golds)
    n_present = sum(1 for g in present_golds for r in g.records if r.expected == "present")
    n_absent = sum(1 for g in present_golds for r in g.records if r.expected == "absent")
    n_distractors = sum(len(r.distractors) for g in present_golds for r in g.records)

    return {
        "n_documents": len(present_golds),
        "formats": format_counts,
        "n_records": n_rec,
        "n_present": n_present,
        "n_absent": n_absent,
        "absent_rate": round(n_absent / n_rec, 4) if n_rec else 0.0,
        "total_distractor_mentions": n_distractors,
        "median_blocks_per_doc": round(float(statistics.median(blocks_per_doc)), 1) if blocks_per_doc else 0.0,
        "max_blocks_per_doc": max(blocks_per_doc) if blocks_per_doc else 0,
        "median_chars_per_doc": round(float(statistics.median(chars_per_doc)), 1) if chars_per_doc else 0.0,
        "max_chars_per_doc": max(chars_per_doc) if chars_per_doc else 0,
        "median_block_chars": round(float(statistics.median(block_lengths)), 1) if block_lengths else 0.0,
        "table_cell_block_ratio": round(table_cells / total_blocks, 4) if total_blocks else 0.0,
    }


def _compute_pointer_first_pass_metrics(
    *,
    result: RunResult,
    round0_calls: Sequence[tuple[RequestContext, ChatResponse]],
    keyset: KeySet,
    golds: Sequence[GoldDocument],
    parsed_by_id: Mapping[str, ParsedDocument],
    config: RunConfig,
) -> dict[str, Any]:
    """Compute round-0 schema validity, citation validity, and value F1 on `pointer:` corpora."""
    verifier = CoreVerifier(
        review_possible_miss=config.review_possible_miss,
        include_hidden_cells=config.include_hidden_cells,
    )
    merger = SimpleMerger()
    spec_by = {k.key: k for k in keyset.keys}

    round0_attempts = [a for dr in result.documents for a in dr.attempts if a.retry_of is None]
    n_r0_attempts = len(round0_attempts)
    n_r0_schema_ok = sum(1 for a in round0_attempts if a.outcome == AttemptOutcome.OK)

    n_complete_json = 0
    ev_total = 0
    ev_located = 0
    per_doc_key_recs: dict[tuple[str, str], list[ExtractionRecord]] = {}

    for ctx, resp in round0_calls:
        doc = parsed_by_id.get(ctx.doc_id)
        if doc is None:
            continue
        parsed_out, parse_issues = parse_llm_output(resp.content, ctx.keys)
        if parsed_out is not None and not parse_issues:
            n_complete_json += 1
        if parsed_out is None:
            for k in ctx.keys:
                per_doc_key_recs.setdefault((ctx.doc_id, k), []).append(
                    ExtractionRecord(
                        doc_id=ctx.doc_id,
                        key=k,
                        status=Status.FAILED,
                        issues=[
                            Issue(
                                code=IssueCode.OUTPUT_SCHEMA_INVALID,
                                severity=Severity.ERROR,
                                message="首轮输出非法 JSON",
                            )
                        ],
                    )
                )
            continue

        produced: set[str] = set()
        for f in parsed_out.fields:
            if f.key not in spec_by:
                continue
            try:
                cand = Candidate(
                    doc_id=ctx.doc_id,
                    key=f.key,
                    value_text=f.value,
                    evidence=list(f.evidence),
                    method=ExtractionMethod.LLM,
                    producer_id=f"llm:{config.backend.backend_id}",
                    window_id=ctx.window_id,
                )
            except Exception:
                continue
            produced.add(f.key)
            rec = verifier.verify(cand, doc, spec_by[f.key])
            for ev in rec.evidence:
                ev_total += 1
                if ev.is_located:
                    ev_located += 1
            per_doc_key_recs.setdefault((ctx.doc_id, f.key), []).append(rec)

        for k in ctx.keys:
            if k not in produced:
                per_doc_key_recs.setdefault((ctx.doc_id, k), []).append(
                    ExtractionRecord(
                        doc_id=ctx.doc_id,
                        key=k,
                        status=Status.FAILED,
                        issues=[
                            Issue(
                                code=IssueCode.KEY_MISSING_IN_OUTPUT,
                                severity=Severity.ERROR,
                                message="首轮输出缺少该键",
                            )
                        ],
                    )
                )

    r0_docs: list[DocumentResult] = []
    for dr in result.documents:
        did = dr.info.doc_id
        resolved_recs: list[ExtractionRecord] = []
        for spec in keyset.keys:
            recs = per_doc_key_recs.get((did, spec.key))
            if recs:
                resolved_recs.append(merger.resolve(did, spec, recs))
            else:
                resolved_recs.append(
                    ExtractionRecord(
                        doc_id=did,
                        key=spec.key,
                        status=Status.FAILED,
                        issues=[
                            Issue(
                                code=IssueCode.KEY_MISSING_IN_OUTPUT,
                                severity=Severity.ERROR,
                                message="首轮无输出",
                            )
                        ],
                    )
                )
        r0_docs.append(DocumentResult(info=dr.info, records=resolved_recs, windows=dr.windows))

    r0_result = RunResult(manifest=result.manifest, documents=r0_docs)
    r0_eval = CiteCellEvaluator(
        keyset,
        dataset_id=f"pointer:r0-{dataset_sha256(golds)[:12]}",
    ).evaluate(r0_result, golds, parsed=parsed_by_id)
    r0_all = {m.name: m for m in r0_eval.slices[0].metrics}
    r0_f1 = r0_all["value_f1"]

    return {
        "round0_attempts": n_r0_attempts,
        "first_pass_schema_valid": {
            "numerator": n_r0_schema_ok,
            "denominator": n_r0_attempts,
            "value": (n_r0_schema_ok / n_r0_attempts) if n_r0_attempts else None,
        },
        "first_pass_complete_output": {
            "numerator": n_complete_json,
            "denominator": len(round0_calls),
            "value": (n_complete_json / len(round0_calls)) if round0_calls else None,
        },
        "first_pass_citation_validity": {
            "numerator": ev_located,
            "denominator": ev_total,
            "value": (ev_located / ev_total) if ev_total else None,
        },
        "first_pass_value_f1": {
            "numerator": r0_f1.numerator,
            "denominator": r0_f1.denominator,
            "value": r0_f1.value,
        },
    }


def _extract_real_eval_summary(
    eval_payload: dict[str, Any],
    first_pass: dict[str, Any],
    manifest_payload: dict[str, Any],
) -> dict[str, Any]:
    rep = eval_payload["reports"][0]["report"]
    slices_map: dict[str, dict[str, Any]] = {}
    for sl in rep["slices"]:
        slices_map[sl["slice_name"]] = {
            "n_records": sl["n_records"],
            "metrics": {m["name"]: m for m in sl["metrics"]},
            "distributions": {d["name"]: d for d in sl["distributions"]},
        }

    all_s = slices_map["all"]
    metrics = all_s["metrics"]
    f1_final = metrics["value_f1"]["value"]
    f1_first = first_pass["first_pass_value_f1"]["value"]
    retry_gain = (
        round(f1_final - f1_first, 6)
        if (f1_final is not None and f1_first is not None)
        else None
    )
    return {
        "n_documents": rep["n_documents"],
        "n_documents_missing": rep.get("n_documents_missing", 0),
        "n_records": all_s["n_records"],
        "dataset_sha256": rep["dataset_sha256"],
        "metrics": metrics,
        "distributions": all_s["distributions"],
        "slices": slices_map,
        "first_pass": first_pass,
        "retry_f1_gain": retry_gain,
        "usage": manifest_payload.get("usage", {}),
    }


def _pool_slice_maps(
    suite_a: dict[str, Any],
    suite_b: dict[str, Any],
) -> dict[str, Any]:
    """Pool both overall metrics and common format/source/type slices across real suites."""
    base = _pool_ood_summaries(suite_a, suite_b)
    slices_a = suite_a.get("slices", {})
    slices_b = suite_b.get("slices", {})
    all_slice_names = sorted(set(slices_a) | set(slices_b))
    pooled_slices: dict[str, Any] = {}
    for sname in all_slice_names:
        if sname == "all":
            continue
        sa = slices_a.get(sname)
        sb = slices_b.get(sname)
        if sa and sb:
            m_out: dict[str, Any] = {}
            for mname, ma in sa["metrics"].items():
                mb = sb["metrics"].get(mname)
                if mb is None:
                    continue
                num = int(ma["numerator"]) + int(mb["numerator"])
                den = int(ma["denominator"]) + int(mb["denominator"])
                m_out[mname] = {
                    "name": mname,
                    "numerator": num,
                    "denominator": den,
                    "value": (num / den) if den > 0 else None,
                }
            pooled_slices[sname] = {
                "n_records": int(sa["n_records"]) + int(sb["n_records"]),
                "metrics": m_out,
            }
        else:
            chosen = sa or sb
            assert chosen is not None
            pooled_slices[sname] = {
                "n_records": int(chosen["n_records"]),
                "metrics": chosen["metrics"],
            }
    base["slices"] = pooled_slices
    return base


def build_synth_real_gap(
    real_summary: Mapping[str, Any],
    synth_summary: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Compute matched Synthetic-vs-Real metric deltas on identical model configs & keysets."""
    synth_by_label = {m["label"]: m for m in synth_summary.get("models", [])}
    pairs = [
        ("procurement_v1 (ID KeySet)", "synth_id_hard", "real_procurement"),
        ("bidding_award_v1 (Unseen OOD KeySet)", "synth_ood_bidding", "real_bidding"),
    ]
    rows: list[dict[str, Any]] = []
    for m_real in real_summary.get("models", []):
        label = m_real["label"]
        m_synth = synth_by_label.get(label)
        if m_synth is None:
            continue
        for pair_title, skey, rkey in pairs:
            s_suite = m_synth.get("suites", {}).get(skey)
            r_suite = m_real.get("suites", {}).get(rkey)
            if not s_suite or not r_suite:
                continue
            sm = s_suite["metrics"]
            rm = r_suite["metrics"]

            def _v(d: Mapping[str, Any], k: str) -> float | None:
                return d.get(k, {}).get("value")

            def _diff(rv: float | None, sv: float | None) -> float | None:
                return round(rv - sv, 6) if (rv is not None and sv is not None) else None

            rows.append(
                {
                    "comparison": pair_title,
                    "model": label,
                    "synth_suite": skey,
                    "real_suite": rkey,
                    "synth_value_f1": _v(sm, "value_f1"),
                    "real_value_f1": _v(rm, "value_f1"),
                    "delta_value_f1": _diff(_v(rm, "value_f1"), _v(sm, "value_f1")),
                    "synth_loc_acc": _v(sm, "localization_accuracy"),
                    "real_loc_acc": _v(rm, "localization_accuracy"),
                    "delta_loc_acc": _diff(_v(rm, "localization_accuracy"), _v(sm, "localization_accuracy")),
                    "synth_silent_err": _v(sm, "silent_error_rate"),
                    "real_silent_err": _v(rm, "silent_error_rate"),
                    "delta_silent_err": _diff(_v(rm, "silent_error_rate"), _v(sm, "silent_error_rate")),
                    "synth_absent_halluc": _v(sm, "hallucination_rate_absent"),
                    "real_absent_halluc": _v(rm, "hallucination_rate_absent"),
                    "delta_absent_halluc": _diff(
                        _v(rm, "hallucination_rate_absent"), _v(sm, "hallucination_rate_absent")
                    ),
                    "synth_needs_review": _v(sm, "needs_review_ratio"),
                    "real_needs_review": _v(rm, "needs_review_ratio"),
                    "delta_needs_review": _diff(_v(rm, "needs_review_ratio"), _v(sm, "needs_review_ratio")),
                }
            )
    return rows


def render_real_benchmark_markdown(summary: Mapping[str, Any]) -> str:
    """Render consolidated Markdown tables for the Multi-Source Real Benchmark + Synth-Real Gap."""
    lines = [
        "# CiteCell Multi-Source Real-World Pointer Benchmark Summary",
        "",
        "> **Corpus Scope (`docs/ARCHITECTURE.md` §9 & §10):**",
        "> Evaluated on **real public documents** (`source=pointer`, 37 files / 333 records across 13 domains,",
        "> covering PDF, DOCX, and XLSX). Real-world and synthetic numbers are reported **strictly separately**.",
        "",
    ]

    # 1. Corpus stats table
    cstats = summary.get("corpus_stats", {})
    if cstats:
        lines.extend(
            [
                "## 1. Corpus Distribution Statistics",
                "",
                "| Suite | Docs | Formats | Records (Present / Absent) | Absent Rate | Median Blocks/Doc | Max Blocks | Median Block Chars | Table Cell Share | Distractor Mentions |",
                "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for sname, st in cstats.items():
            fmts = ", ".join(f"{k}:{v}" for k, v in sorted(st.get("formats", {}).items()))
            lines.append(
                f"| `{sname}` | {st['n_documents']} | {fmts} | "
                f"{st['n_records']} ({st['n_present']} / {st['n_absent']}) | "
                f"{st['absent_rate']*100:.1f}% | {st['median_blocks_per_doc']} | "
                f"{st['max_blocks_per_doc']} | {st['median_block_chars']} | "
                f"{st['table_cell_block_ratio']*100:.1f}% | {st['total_distractor_mentions']} |"
            )
        lines.append("")

    # 2. Main suite tables
    display_suites = [
        ("real_all_pooled", "Pooled Multi-Source Real Benchmark (`real_procurement` + `real_bidding`, 37 Docs / 333 Records)"),
        ("real_procurement", "Real Suite A: Multi-Source Procurement Contracts (`procurement_v1`, 18 Docs / 162 Records)"),
        ("real_bidding", "Real Suite B: Multi-Source Bidding & Award Notices (`bidding_award_v1` Unseen OOD, 19 Docs / 171 Records)"),
    ]
    models: Sequence[Mapping[str, Any]] = summary.get("models", [])

    for idx, (suite_key, title) in enumerate(display_suites, 2):
        rows_present = [m for m in models if suite_key in m.get("suites", {})]
        if not rows_present:
            continue
        lines.append(f"## {idx}. {title}")
        lines.append("")
        lines.append(
            "| Model | 1st-Pass Schema | 1st-Pass F1 | Final Value F1 [95% CI] | "
            "Retry Gain | Loc Acc | Support | Distractor Hit | **Silent Err** | Absent Halluc | Needs Review | Peak VRAM MB |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for m in rows_present:
            s = m["suites"][suite_key]
            met = s["metrics"]
            fp = s["first_pass"]
            usage = s.get("usage", {})
            gain = s.get("retry_f1_gain")
            gain_str = "N/A" if gain is None else f"{gain * 100:+.1f}pp"
            vram = usage.get("peak_vram_mb") or m.get("peak_vram_mb")
            lines.append(
                f"| `{m['label']}` | "
                f"{_fmt_pct(fp['first_pass_schema_valid']['value'])} | "
                f"{_fmt_pct(fp['first_pass_value_f1']['value'])} | "
                f"{_fmt_f1_ci(met['value_f1'])} | "
                f"{gain_str} | "
                f"{_fmt_pct(met['localization_accuracy']['value'])} | "
                f"{_fmt_pct(met['evidence_support_rate']['value'])} | "
                f"{_fmt_pct(met['distractor_hit_rate']['value'])} | "
                f"{_fmt_pct(met['silent_error_rate']['value'])} | "
                f"{_fmt_pct(met['hallucination_rate_absent']['value'])} | "
                f"{_fmt_pct(met['needs_review_ratio']['value'])} | "
                f"{'N/A' if vram is None else f'{vram:.0f}'} |"
            )
        lines.append("")

    # 3. Per-format & Per-source breakdown on pooled real dataset
    pooled_models = [m for m in models if "real_all_pooled" in m.get("suites", {})]
    if pooled_models:
        lines.append("## 5. Breakdown by Format & Institutional Source Family (Pooled Real)")
        lines.append("")
        lines.append("| Slice | Records | Model | Final Value F1 | Loc Acc | Silent Err | Absent Halluc | Needs Review |")
        lines.append("|---|---:|---|---:|---:|---:|---:|---:|")
        target_slices = [
            "format=pdf",
            "format=docx",
            "format=xlsx",
            "tag=source=cninfo",
            "tag=source=hkex",
            "tag=source=soe",
            "tag=source=gov",
            "tag=source=edu_hosp",
        ]
        for sl_name in target_slices:
            for m in pooled_models:
                sl = m["suites"]["real_all_pooled"].get("slices", {}).get(sl_name)
                if not sl:
                    continue
                sm = sl["metrics"]
                lines.append(
                    f"| `{sl_name}` | {sl['n_records']} | `{m['label']}` | "
                    f"{_fmt_pct(sm['value_f1']['value'])} | "
                    f"{_fmt_pct(sm['localization_accuracy']['value'])} | "
                    f"{_fmt_pct(sm['silent_error_rate']['value'])} | "
                    f"{_fmt_pct(sm['hallucination_rate_absent']['value'])} | "
                    f"{_fmt_pct(sm['needs_review_ratio']['value'])} |"
                )
        lines.append("")

    # 4. Synthetic-vs-Real Gap Table
    gap_rows = summary.get("synth_real_gap", [])
    if gap_rows:
        lines.append("## 6. Synthetic-vs-Real Gap Table (Matched KeySet & RunConfig)")
        lines.append("")
        lines.append(
            "| KeySet Domain | Model | Synth F1 | Real F1 | Δ F1 | Synth Loc | Real Loc | "
            "Synth Silent Err | Real Silent Err | Synth Halluc | Real Halluc | Synth Review | Real Review |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in gap_rows:
            df1 = "N/A" if r["delta_value_f1"] is None else f"{r['delta_value_f1']*100:+.1f}pp"
            lines.append(
                f"| {r['comparison']} | `{r['model']}` | "
                f"{_fmt_pct(r['synth_value_f1'])} | {_fmt_pct(r['real_value_f1'])} | {df1} | "
                f"{_fmt_pct(r['synth_loc_acc'])} | {_fmt_pct(r['real_loc_acc'])} | "
                f"{_fmt_pct(r['synth_silent_err'])} | {_fmt_pct(r['real_silent_err'])} | "
                f"{_fmt_pct(r['synth_absent_halluc'])} | {_fmt_pct(r['real_absent_halluc'])} | "
                f"{_fmt_pct(r['synth_needs_review'])} | {_fmt_pct(r['real_needs_review'])} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_real_benchmark(
    *,
    model_specs: Sequence[ModelBenchmarkSpec],
    raw_dir: Path,
    out_dir: Path,
    pointer_dir: Path = DEFAULT_POINTER_DIR,
    synth_summary_path: Path | None = None,
    use_cache: bool = True,
    resume: bool = True,
    suites: Sequence[RealSuiteSpec] = REAL_BENCHMARK_SUITES,
) -> dict[str, Any]:
    """Run all models sequentially across multi-source real-world pointer suites."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    corpora = load_real_corpora(raw_dir, pointer_dir=pointer_dir, suites=suites, strict_files=True)

    corpus_stats: dict[str, Any] = {}
    all_golds: list[GoldDocument] = []
    all_parsed: dict[str, ParsedDocument] = {}
    for suite in suites:
        _, _, golds, parsed_by_id = corpora[suite.name]
        corpus_stats[suite.name] = compute_corpus_stats(golds, parsed_by_id)
        all_golds.extend(golds)
        all_parsed.update(parsed_by_id)
    corpus_stats["real_all_pooled"] = compute_corpus_stats(all_golds, all_parsed)

    model_summaries: list[dict[str, Any]] = []

    for mspec in model_specs:
        suite_dirs = {suite.name: out_dir / "runs" / mspec.label / suite.name for suite in suites}
        all_cached_on_disk = resume and all(
            (sdir / "eval.json").is_file()
            and (sdir / "first_pass_metrics.json").is_file()
            and (sdir / "manifest.json").is_file()
            for sdir in suite_dirs.values()
        )

        hf_backend = None
        if not all_cached_on_disk and mspec.base_model not in ("oracle", "noisy_oracle"):
            from training.eval_hf_backend import TransformersExtractionBackend

            _maybe_reset_cuda_peak()
            hf_backend = TransformersExtractionBackend(
                base_model=mspec.base_model,
                adapter_path=mspec.adapter_path,
                backend_id=f"hf-{_SAFE_ID_RE.sub('-', mspec.label).strip('-')[:80]}",
                load_in_4bit=mspec.load_in_4bit,
                max_tokens=mspec.max_tokens,
            )

        per_suite_summary: dict[str, Any] = {}
        peak_vram_mb: float | None = None

        try:
            for idx, suite in enumerate(suites):
                run_dir = suite_dirs[suite.name]
                if (
                    resume
                    and (run_dir / "eval.json").is_file()
                    and (run_dir / "first_pass_metrics.json").is_file()
                    and (run_dir / "manifest.json").is_file()
                ):
                    eval_payload = json.loads((run_dir / "eval.json").read_text(encoding="utf-8"))
                    fp_payload = json.loads(
                        (run_dir / "first_pass_metrics.json").read_text(encoding="utf-8")
                    )
                    manifest_payload = json.loads(
                        (run_dir / "manifest.json").read_text(encoding="utf-8")
                    )
                    per_suite_summary[suite.name] = _extract_real_eval_summary(
                        eval_payload, fp_payload, manifest_payload
                    )
                    continue

                keyset, paths, golds, parsed_by_id = corpora[suite.name]
                parsed_list = [parsed_by_id[g.doc_id] for g in golds if g.doc_id in parsed_by_id]

                if mspec.base_model == "oracle":
                    inner_backend: Any = OracleBackend(
                        golds, parsed_list, backend_id=f"oracle-{mspec.label}"[:100]
                    )
                elif mspec.base_model == "noisy_oracle":
                    inner_backend = NoisyOracleBackend(
                        golds,
                        parsed_list,
                        ratios={
                            InjectedErrorType.WRONG_BLOCK_ID: 0.2,
                            InjectedErrorType.PARAPHRASED_QUOTE: 0.2,
                            InjectedErrorType.VALUE_NOT_IN_QUOTE: 0.2,
                            InjectedErrorType.MISSING_KEY: 0.15,
                            InjectedErrorType.MALFORMED_JSON: 0.05,
                        },
                        seed=300_000 + idx,
                        backend_id=f"noisy-{mspec.label}"[:100],
                    )
                else:
                    assert hf_backend is not None
                    if use_cache:
                        cache = FileResponseCache(out_dir / "cache" / mspec.label)
                        inner_backend = CachedBackend(hf_backend, cache)
                    else:
                        inner_backend = hf_backend

                recorder = RecordingBackendWrapper(inner_backend)
                base_cfg = get_profile(mspec.profile, recorder.info())
                run_cfg = base_cfg.model_copy(
                    update={"max_semantic_retries": mspec.max_semantic_retries}
                )

                run_id = _safe_run_id(mspec.label, suite.name)
                pipeline = build_pipeline(recorder, run_cfg)
                result = asyncio.run(pipeline.run(paths, keyset, run_cfg, run_id=run_id))

                cur_vram = _maybe_read_cuda_peak_mb()
                if cur_vram is not None:
                    peak_vram_mb = max(peak_vram_mb or 0.0, cur_vram)
                    usage = result.manifest.usage.model_copy(update={"peak_vram_mb": cur_vram})
                    manifest_updated = result.manifest.model_copy(update={"usage": usage})
                    result = result.model_copy(update={"manifest": manifest_updated})

                run_dir.mkdir(parents=True, exist_ok=True)
                manifest_json_str = canonical_json(result.manifest)
                (run_dir / "manifest.json").write_text(manifest_json_str, encoding="utf-8")
                write_results_json(result, run_dir / "results.json")

                evaluator = CiteCellEvaluator(
                    keyset,
                    dataset_id=f"pointer:{suite.name}-{dataset_sha256(golds)[:12]}",
                )
                report = evaluator.evaluate(result, golds, parsed=parsed_by_id)
                eval_json_str = render_json([report])
                (run_dir / "eval.json").write_text(eval_json_str, encoding="utf-8")
                (run_dir / "eval.md").write_text(render_markdown([report]), encoding="utf-8")

                fp_metrics = _compute_pointer_first_pass_metrics(
                    result=result,
                    round0_calls=recorder.round0_calls,
                    keyset=keyset,
                    golds=golds,
                    parsed_by_id=parsed_by_id,
                    config=run_cfg,
                )
                (run_dir / "first_pass_metrics.json").write_text(
                    json.dumps(fp_metrics, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )

                per_suite_summary[suite.name] = _extract_real_eval_summary(
                    json.loads(eval_json_str),
                    fp_metrics,
                    json.loads(manifest_json_str),
                )
                print(
                    f"[{mspec.label}] {suite.name}: "
                    f"1st_F1={_fmt_pct(fp_metrics['first_pass_value_f1']['value'])} "
                    f"final_F1={_fmt_pct(per_suite_summary[suite.name]['metrics']['value_f1']['value'])} "
                    f"silent_err={_fmt_pct(per_suite_summary[suite.name]['metrics']['silent_error_rate']['value'])}"
                )
        finally:
            if hf_backend is not None:
                hf_backend.close()
                del hf_backend
            _free_cuda()

        if "real_procurement" in per_suite_summary and "real_bidding" in per_suite_summary:
            per_suite_summary["real_all_pooled"] = _pool_slice_maps(
                per_suite_summary["real_procurement"],
                per_suite_summary["real_bidding"],
            )

        model_summaries.append(
            {
                "label": mspec.label,
                "base_model": mspec.base_model,
                "adapter_path": mspec.adapter_path,
                "profile": mspec.profile,
                "load_in_4bit": mspec.load_in_4bit,
                "peak_vram_mb": peak_vram_mb,
                "suites": per_suite_summary,
            }
        )

    summary_payload: dict[str, Any] = {
        "benchmark_version": "citecell-real-multisource-v1",
        "data_source": "pointer",
        "pointer_dir": str(pointer_dir.relative_to(REPO_ROOT)) if pointer_dir.is_relative_to(REPO_ROOT) else str(pointer_dir),
        "corpus_stats": corpus_stats,
        "suites": [
            {
                "name": s.name,
                "keyset": s.keyset_name,
                "gold_filename": s.gold_filename,
                "paired_synth_suite": s.paired_synth_suite,
            }
            for s in suites
        ],
        "models": model_summaries,
    }

    if synth_summary_path is not None and Path(synth_summary_path).is_file():
        synth_data = json.loads(Path(synth_summary_path).read_text(encoding="utf-8"))
        summary_payload["synth_real_gap"] = build_synth_real_gap(summary_payload, synth_data)

    (out_dir / "real_benchmark_summary.json").write_text(
        json.dumps(summary_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "real_benchmark_summary.md").write_text(
        render_real_benchmark_markdown(summary_payload),
        encoding="utf-8",
    )
    return summary_payload


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run CiteCell real-world multi-source pointer evaluation and Synthetic-vs-Real gap analysis."
    )
    parser.add_argument(
        "--models-spec",
        required=True,
        help="Path to JSON file or inline JSON list of {label, base_model, adapter_path, profile}",
    )
    parser.add_argument(
        "--raw-dir",
        required=True,
        help="Directory containing SHA-256-verified raw pointer documents (outside git repo)",
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        help="Output directory for runs & consolidated summary",
    )
    parser.add_argument(
        "--pointer-dir",
        default=str(DEFAULT_POINTER_DIR),
        help="Directory containing pointer_manifest.jsonl and *_gold.json",
    )
    parser.add_argument(
        "--synth-summary",
        default=None,
        help="Optional path to synthetic benchmark_summary.json to build the Synth-vs-Real Gap Table",
    )
    parser.add_argument("--no-cache", action="store_true", help="Disable per-model request hash caching")
    parser.add_argument("--no-resume", action="store_true", help="Re-run suites even if eval.json exists")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    specs = parse_models_spec(args.models_spec)
    synth_p = Path(args.synth_summary) if args.synth_summary else None
    summary = run_real_benchmark(
        model_specs=specs,
        raw_dir=Path(args.raw_dir),
        out_dir=Path(args.out_dir),
        pointer_dir=Path(args.pointer_dir),
        synth_summary_path=synth_p,
        use_cache=not args.no_cache,
        resume=not args.no_resume,
    )
    print(f"Real benchmark finished for {len(summary['models'])} model(s) -> {args.out_dir}")
    return 0


__all__ = [
    "REAL_BENCHMARK_SUITES",
    "RealSuiteSpec",
    "build_arg_parser",
    "build_synth_real_gap",
    "compute_corpus_stats",
    "load_real_corpora",
    "main",
    "render_real_benchmark_markdown",
    "run_real_benchmark",
]


if __name__ == "__main__":
    raise SystemExit(main())
