"""End-to-end CiteCell Multi-Suite Real-Model Benchmark Runner.

Evaluates base and LoRA-tuned models through the unmodified `CiteCellPipeline`,
`CoreVerifier`, `SimpleMerger`, and `CiteCellEvaluator` across 4 strictly held-out
synthetic suites (all seeds >= 200,000, zero overlap with training):

1. `synth_id_hard`: `procurement_v1`, `hard.json`, `seed=200_001` (`docx`, `xlsx`, `pdf`)
2. `synth_ood_bidding`: `bidding_award_v1`, `hard.json`, `seed=200_002` (`docx`, `xlsx`, `pdf`)
3. `synth_ood_acceptance`: `acceptance_settlement_v1`, `hard.json`, `seed=200_003` (`docx`, `xlsx`, `pdf`)
4. `synth_long_cpu_lite`: `procurement_v1`, `long_hard.json`, `seed=200_004` (`docx`, `pdf`, `budget=3000`)

Also pools `synth_ood_bidding` + `synth_ood_acceptance` into `synth_ood_hard` by exact
numerator/denominator summation, and measures both **first-pass** (round-0 pre-retry)
and **final** (post-semantic-retry) schema validity, citation validity, and value F1
without running duplicate GPU inference.

All `torch` / `transformers` / `peft` imports remain strictly lazy so CPU unit tests
can exercise the full benchmark runner using `oracle` / `noisy_oracle` specs.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import re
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
    Candidate,
    ChatRequest,
    ChatResponse,
    DocFormat,
    DocumentResult,
    ExtractionMethod,
    ExtractionRecord,
    GenerationConfig,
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
from citecell.synth import generate  # noqa: E402
from citecell.synth.keysets import load_keyset, load_preset  # noqa: E402
from citecell.verify import SimpleMerger, Verifier as CoreVerifier  # noqa: E402
from training.build_sft_data import RESERVED_EVAL_SEED_MIN  # noqa: E402

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class SuiteSpec:
    name: str
    keyset_name: str
    difficulty_name: str
    seed: int
    formats: tuple[DocFormat, ...]
    force_budget_tokens: int | None = None
    is_ood_split: bool = False


BENCHMARK_SUITES: tuple[SuiteSpec, ...] = (
    SuiteSpec(
        name="synth_id_hard",
        keyset_name="procurement_v1",
        difficulty_name="hard",
        seed=200_001,
        formats=(DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF),
    ),
    SuiteSpec(
        name="synth_ood_bidding",
        keyset_name="bidding_award_v1",
        difficulty_name="hard",
        seed=200_002,
        formats=(DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF),
        is_ood_split=True,
    ),
    SuiteSpec(
        name="synth_ood_acceptance",
        keyset_name="acceptance_settlement_v1",
        difficulty_name="hard",
        seed=200_003,
        formats=(DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF),
        is_ood_split=True,
    ),
    SuiteSpec(
        name="synth_long_cpu_lite",
        keyset_name="procurement_v1",
        difficulty_name="long_hard",
        seed=200_004,
        formats=(DocFormat.DOCX, DocFormat.PDF),
        force_budget_tokens=3000,
    ),
)


@dataclass(frozen=True)
class ModelBenchmarkSpec:
    label: str
    base_model: str
    adapter_path: str | None = None
    profile: str = "gpu-std"
    load_in_4bit: bool = False
    max_semantic_retries: int = 2
    max_tokens: int = 2048


class RecordingBackendWrapper:
    """Transparent `ExtractionBackend` wrapper capturing round-0 responses for first-pass analysis."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.backend_id: str = inner.backend_id
        self.round0_calls: list[tuple[RequestContext, ChatResponse]] = []

    def info(self):  # noqa: ANN201
        return self._inner.info()

    def key_for(self, request: ChatRequest) -> str:
        key_fn = getattr(self._inner, "key_for", None)
        if callable(key_fn):
            return key_fn(request)
        from citecell.backends.cache import request_sha256

        return request_sha256(request, self._inner.info())

    async def chat(self, request: ChatRequest) -> ChatResponse:
        resp = await self._inner.chat(request)
        if request.context is not None and request.context.attempt_index == 0:
            self.round0_calls.append((request.context, resp))
        return resp


def _safe_run_id(label: str, suite_name: str) -> str:
    raw = f"{label}-{suite_name}"
    cleaned = _SAFE_ID_RE.sub("-", raw).strip("-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"r-{cleaned}"
    return cleaned[:64]


def parse_models_spec(raw_spec: str) -> list[ModelBenchmarkSpec]:
    """Load `ModelBenchmarkSpec` list from a JSON file path or inline JSON string."""
    candidate_path = Path(raw_spec)
    if candidate_path.is_file():
        payload = json.loads(candidate_path.read_text(encoding="utf-8"))
    else:
        payload = json.loads(raw_spec)
    if not isinstance(payload, list) or not payload:
        raise ValueError("models-spec must be a non-empty JSON list of model entries")
    specs: list[ModelBenchmarkSpec] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Each model entry in models-spec must be a JSON object")
        label = str(item["label"]).strip()
        if not label or label in seen:
            raise ValueError(f"Duplicate or empty model label: {label!r}")
        seen.add(label)
        specs.append(
            ModelBenchmarkSpec(
                label=label,
                base_model=str(item["base_model"]).strip(),
                adapter_path=str(item["adapter_path"]).strip() if item.get("adapter_path") else None,
                profile=str(item.get("profile") or "gpu-std"),
                load_in_4bit=bool(item.get("load_in_4bit", False)),
                max_semantic_retries=int(item.get("max_semantic_retries", 2)),
                max_tokens=int(item.get("max_tokens", 2048)),
            )
        )
    return specs


def _suite_n_docs(suite: SuiteSpec, docs_per_format: int) -> int:
    if docs_per_format < 1:
        raise ValueError("docs_per_format must be >= 1")
    if suite.is_ood_split:
        per_fmt = max(1, docs_per_format // 2) if docs_per_format >= 2 else 1
        return len(suite.formats) * per_fmt
    return len(suite.formats) * docs_per_format


def prepare_benchmark_corpora(
    out_dir: Path,
    *,
    docs_per_format: int = 6,
    suites: Sequence[SuiteSpec] = BENCHMARK_SUITES,
) -> dict[str, tuple[KeySet, list[Path], list[GoldDocument], dict[str, ParsedDocument]]]:
    """Generate and parse deterministic held-out evaluation corpora."""
    registry = build_default_registry()
    corpora: dict[str, tuple[KeySet, list[Path], list[GoldDocument], dict[str, ParsedDocument]]] = {}

    for suite in suites:
        if suite.seed < RESERVED_EVAL_SEED_MIN:
            raise ValueError(
                f"Suite {suite.name} seed {suite.seed} < RESERVED_EVAL_SEED_MIN ({RESERVED_EVAL_SEED_MIN})"
            )
        keyset = load_keyset(suite.keyset_name)
        difficulty = load_preset(suite.difficulty_name)
        n_docs = _suite_n_docs(suite, docs_per_format)
        synth_dir = out_dir / "synthetic" / f"{suite.name}_n{n_docs}_s{suite.seed}"
        gen_cfg = GenerationConfig(
            seed=suite.seed,
            n_docs=n_docs,
            formats=list(suite.formats),
            domain=suite.keyset_name,
            keyset=keyset,
            difficulty=difficulty,
        )
        golds = [s.gold for s in generate(gen_cfg, synth_dir)]
        paths = sorted(synth_dir.glob("doc_*"))
        parsed_by_id: dict[str, ParsedDocument] = {}
        for p in paths:
            doc = registry.for_path(p).parse(p)
            parsed_by_id[doc.info.doc_id] = doc
        corpora[suite.name] = (keyset, paths, golds, parsed_by_id)
    return corpora


def _compute_first_pass_metrics(
    *,
    result: RunResult,
    round0_calls: Sequence[tuple[RequestContext, ChatResponse]],
    keyset: KeySet,
    golds: Sequence[GoldDocument],
    parsed_by_id: Mapping[str, ParsedDocument],
    config: RunConfig,
) -> dict[str, Any]:
    """Compute exact round-0 schema validity, citation validity, and value F1 without extra GPU runs."""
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
        dataset_id=f"synthetic:r0-{dataset_sha256(golds)[:12]}",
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


def _extract_eval_summary(
    eval_payload: dict[str, Any],
    first_pass: dict[str, Any],
    manifest_payload: dict[str, Any],
) -> dict[str, Any]:
    rep = eval_payload["reports"][0]["report"]
    all_slice = next(s for s in rep["slices"] if s["slice_name"] == "all")
    metrics = {m["name"]: m for m in all_slice["metrics"]}
    dists = {d["name"]: d for d in all_slice["distributions"]}

    f1_final = metrics["value_f1"]["value"]
    f1_first = first_pass["first_pass_value_f1"]["value"]
    retry_gain = (
        round(f1_final - f1_first, 6)
        if (f1_final is not None and f1_first is not None)
        else None
    )
    return {
        "n_documents": rep["n_documents"],
        "n_records": all_slice["n_records"],
        "dataset_sha256": rep["dataset_sha256"],
        "metrics": metrics,
        "distributions": dists,
        "first_pass": first_pass,
        "retry_f1_gain": retry_gain,
        "usage": manifest_payload.get("usage", {}),
    }


def _pool_ood_summaries(
    bidding: dict[str, Any],
    acceptance: dict[str, Any],
) -> dict[str, Any]:
    """Exact numerator/denominator micro-pooling across both held-out OOD suites."""
    pooled_metrics: dict[str, Any] = {}
    for name, m_a in bidding["metrics"].items():
        m_b = acceptance["metrics"].get(name)
        if m_b is None:
            continue
        num = int(m_a["numerator"]) + int(m_b["numerator"])
        den = int(m_a["denominator"]) + int(m_b["denominator"])
        val = (num / den) if den > 0 else None
        ci = wilson_ci(num, den) if den > 0 else None
        pooled_metrics[name] = {
            "name": name,
            "numerator": num,
            "denominator": den,
            "value": val,
            "ci95": [ci[0], ci[1]] if ci is not None else None,
        }

    pooled_fp: dict[str, Any] = {}
    for k in ("first_pass_schema_valid", "first_pass_complete_output", "first_pass_citation_validity", "first_pass_value_f1"):
        a = bidding["first_pass"][k]
        b = acceptance["first_pass"][k]
        num = int(a["numerator"]) + int(b["numerator"])
        den = int(a["denominator"]) + int(b["denominator"])
        pooled_fp[k] = {
            "numerator": num,
            "denominator": den,
            "value": (num / den) if den > 0 else None,
        }

    f1_final = pooled_metrics["value_f1"]["value"]
    f1_first = pooled_fp["first_pass_value_f1"]["value"]
    return {
        "n_documents": bidding["n_documents"] + acceptance["n_documents"],
        "n_records": bidding["n_records"] + acceptance["n_records"],
        "metrics": pooled_metrics,
        "first_pass": pooled_fp,
        "retry_f1_gain": (
            round(f1_final - f1_first, 6)
            if (f1_final is not None and f1_first is not None)
            else None
        ),
    }


def _fmt_pct(val: float | None) -> str:
    return "N/A" if val is None else f"{val * 100:.1f}%"


def _fmt_f1_ci(m: Mapping[str, Any]) -> str:
    val = m.get("value")
    if val is None:
        return "N/A"
    ci = wilson_ci(int(m["numerator"]), int(m["denominator"]))
    if ci is None:
        return f"{val * 100:.1f}%"
    return f"{val * 100:.1f}% [{ci[0] * 100:.1f}, {ci[1] * 100:.1f}]"


def render_benchmark_markdown(summary: Mapping[str, Any]) -> str:
    """Render consolidated Markdown comparison tables across all models and suites."""
    lines = [
        "# CiteCell LoRA vs Base Model Benchmark Summary",
        "",
        "All numbers come from unmodified `CiteCellPipeline` + `CoreVerifier` + `SimpleMerger` + `CiteCellEvaluator`.",
        "Held-out evaluation seeds are strictly `>= 200,000` (`training` seeds `< 100,000`).",
        "",
    ]
    display_suites = [
        ("synth_id_hard", "In-Domain Hard (`procurement_v1`, DOCX/XLSX/PDF)"),
        ("synth_ood_hard", "Held-Out OOD Hard Pooled (`bidding_award_v1` + `acceptance_settlement_v1`)"),
        ("synth_long_cpu_lite", "Long-Document Multi-Window (`long_hard`, budget=3,000 tokens)"),
        ("synth_ood_bidding", "OOD Split A (`bidding_award_v1`)"),
        ("synth_ood_acceptance", "OOD Split B (`acceptance_settlement_v1`)"),
    ]
    models: Sequence[Mapping[str, Any]] = summary.get("models", [])

    for suite_key, title in display_suites:
        rows_present = [m for m in models if suite_key in m.get("suites", {})]
        if not rows_present:
            continue
        lines.append(f"## {title}")
        lines.append("")
        lines.append(
            "| Model | 1st-Pass Schema | 1st-Pass Cite | 1st-Pass F1 | Final Value F1 [95% CI] | "
            "Retry Gain | Loc Acc | Silent Err | Absent Halluc | Attempts/Key | P50 ms | Peak VRAM MB |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for m in rows_present:
            s = m["suites"][suite_key]
            met = s["metrics"]
            fp = s["first_pass"]
            dists = s.get("distributions", {})
            usage = s.get("usage", {})
            gain = s.get("retry_f1_gain")
            gain_str = "N/A" if gain is None else f"{gain * 100:+.1f}pp"
            att_mean = dists.get("attempts_per_key", {}).get("mean")
            lat_p50 = dists.get("attempt_latency_ms", {}).get("p50")
            vram = usage.get("peak_vram_mb") or m.get("peak_vram_mb")
            lines.append(
                f"| `{m['label']}` | "
                f"{_fmt_pct(fp['first_pass_schema_valid']['value'])} | "
                f"{_fmt_pct(fp['first_pass_citation_validity']['value'])} | "
                f"{_fmt_pct(fp['first_pass_value_f1']['value'])} | "
                f"{_fmt_f1_ci(met['value_f1'])} | "
                f"{gain_str} | "
                f"{_fmt_pct(met['localization_accuracy']['value'])} | "
                f"{_fmt_pct(met['silent_error_rate']['value'])} | "
                f"{_fmt_pct(met['hallucination_rate_absent']['value'])} | "
                f"{'N/A' if att_mean is None else f'{att_mean:.2f}'} | "
                f"{'N/A' if lat_p50 is None else f'{lat_p50:.0f}'} | "
                f"{'N/A' if vram is None else f'{vram:.0f}'} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _maybe_reset_cuda_peak() -> None:
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.reset_peak_memory_stats()
    except ImportError:
        pass


def _maybe_read_cuda_peak_mb() -> float | None:
    try:
        import torch

        if torch.cuda.is_available():
            return round(torch.cuda.max_memory_allocated(0) / (1024**2), 2)
    except ImportError:
        pass
    return None


def _free_cuda() -> None:
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except ImportError:
        pass


def run_benchmark(
    *,
    model_specs: Sequence[ModelBenchmarkSpec],
    out_dir: Path,
    docs_per_format: int = 6,
    use_cache: bool = True,
    resume: bool = True,
    suites: Sequence[SuiteSpec] = BENCHMARK_SUITES,
) -> dict[str, Any]:
    """Run all models sequentially across all held-out benchmark suites."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    corpora = prepare_benchmark_corpora(out_dir, docs_per_format=docs_per_format, suites=suites)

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
            for suite in suites:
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
                    per_suite_summary[suite.name] = _extract_eval_summary(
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
                        seed=suite.seed,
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
                cfg_updates: dict[str, Any] = {
                    "max_semantic_retries": mspec.max_semantic_retries,
                }
                if suite.force_budget_tokens is not None:
                    cfg_updates["context_budget_tokens"] = suite.force_budget_tokens
                    cfg_updates["profile"] = "cpu-lite"
                run_cfg = base_cfg.model_copy(update=cfg_updates)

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
                    dataset_id=f"synthetic:{suite.name}-{dataset_sha256(golds)[:12]}",
                )
                report = evaluator.evaluate(result, golds, parsed=parsed_by_id)
                eval_json_str = render_json([report])
                (run_dir / "eval.json").write_text(eval_json_str, encoding="utf-8")
                (run_dir / "eval.md").write_text(render_markdown([report]), encoding="utf-8")

                fp_metrics = _compute_first_pass_metrics(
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

                per_suite_summary[suite.name] = _extract_eval_summary(
                    json.loads(eval_json_str),
                    fp_metrics,
                    json.loads(manifest_json_str),
                )
                print(
                    f"[{mspec.label}] {suite.name}: "
                    f"1st_F1={_fmt_pct(fp_metrics['first_pass_value_f1']['value'])} "
                    f"final_F1={_fmt_pct(per_suite_summary[suite.name]['metrics']['value_f1']['value'])}"
                )
        finally:
            if hf_backend is not None:
                hf_backend.close()
                del hf_backend
            _free_cuda()

        if "synth_ood_bidding" in per_suite_summary and "synth_ood_acceptance" in per_suite_summary:
            per_suite_summary["synth_ood_hard"] = _pool_ood_summaries(
                per_suite_summary["synth_ood_bidding"],
                per_suite_summary["synth_ood_acceptance"],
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
        "benchmark_version": "citecell-lora-bench-v1",
        "docs_per_format": docs_per_format,
        "reserved_eval_seed_min": RESERVED_EVAL_SEED_MIN,
        "suites": [
            {
                "name": s.name,
                "keyset": s.keyset_name,
                "difficulty": s.difficulty_name,
                "seed": s.seed,
                "formats": [f.value for f in s.formats],
                "force_budget_tokens": s.force_budget_tokens,
            }
            for s in suites
        ],
        "models": model_summaries,
    }
    (out_dir / "benchmark_summary.json").write_text(
        json.dumps(summary_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "benchmark_summary.md").write_text(
        render_benchmark_markdown(summary_payload),
        encoding="utf-8",
    )
    return summary_payload


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run CiteCell real-model held-out evaluation across ID, OOD, and Long-Doc suites."
    )
    parser.add_argument(
        "--models-spec",
        required=True,
        help="Path to JSON file or inline JSON list of {label, base_model, adapter_path, profile}",
    )
    parser.add_argument("--out-dir", required=True, help="Output directory for runs & summary")
    parser.add_argument(
        "--docs-per-format",
        type=int,
        default=6,
        help="Documents per format per full suite (default: 6 => 18 ID, 18 OOD, 12 Long)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable per-model request hash caching",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Re-run suites even if eval.json already exists in out-dir",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    specs = parse_models_spec(args.models_spec)
    summary = run_benchmark(
        model_specs=specs,
        out_dir=Path(args.out_dir),
        docs_per_format=args.docs_per_format,
        use_cache=not args.no_cache,
        resume=not args.no_resume,
    )
    print(f"Benchmark finished for {len(summary['models'])} model(s) -> {args.out_dir}")
    return 0


__all__ = [
    "BENCHMARK_SUITES",
    "ModelBenchmarkSpec",
    "RecordingBackendWrapper",
    "SuiteSpec",
    "build_arg_parser",
    "main",
    "parse_models_spec",
    "prepare_benchmark_corpora",
    "render_benchmark_markdown",
    "run_benchmark",
]


if __name__ == "__main__":
    raise SystemExit(main())
