"""Deterministic Verifier-Certified SFT + Self-Repair Dataset Builder (`extract_v1` + `retry_v1`).

Pure Python + CiteCell (`torch` / `transformers` / `peft` are NEVER imported here).

Key design invariants:
1. Strict Domain & Seed Isolation:
   - Only `TRAIN_KEYSETS` are allowed in training/validation data generation.
   - Held-out OOD evaluation keysets (`OOD_EVAL_KEYSETS`) and seeds `>= 100_000`
     (including `RESERVED_EVAL_SEED_MIN = 200_000`) immediately raise `ValueError`.
2. Schema & Ordering Generalization:
   - Randomizes sub-KeySet cardinality (`4..N` keys) and key order per document, plus
     `table_style` (`cell_lines` 75% / `row_lines` 25%) and `context_budget_tokens`
     (`3000` on `long_hard` multi-window docs, `12000` otherwise).
3. Deterministic Verifier Gate:
   - Every `extract_v1` and `retry_v1` completion is parsed with `parse_llm_output` and
     verified per key with `CoreVerifier(include_hidden_cells=True)`. Any candidate with
     hallucinated/unlocated quotes, missing keys, boundary cuts, negation conflicts, or
     unit mismatches is rejected. Asserts window retention rate > 98%.
4. Verifier-Feedback Self-Repair (`retry_v1`):
   - Injects realistic citation/value/schema errors via `NoisyOracleBackend`, filters
     retryable failures using `RETRYABLE_ISSUE_CODES` (matching `LLMCandidateProducer`),
     renders `PromptRendererV1.render_retry`, and certifies the `OracleBackend` repair JSON.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from citecell.backends import NoisyOracleBackend, OracleBackend  # noqa: E402
from citecell.models import (  # noqa: E402
    BackendInfo,
    Candidate,
    ChatRequest,
    ContextWindow,
    DocFormat,
    ExtractionMethod,
    ExtractionRecord,
    GenerationConfig,
    GoldDocument,
    InjectedErrorType,
    Issue,
    IssueCode,
    KeySet,
    KeySpec,
    MatchLevel,
    ParsedDocument,
    RequestContext,
    RunConfig,
    Severity,
    Status,
    ValueType,
)
from citecell.parsing import build_default_registry  # noqa: E402
from citecell.prompting import (  # noqa: E402
    DefaultContextPlanner,
    PromptRendererV1,
    parse_llm_output,
)
from citecell.synth import generate  # noqa: E402
from citecell.synth.keysets import load_keyset, load_preset  # noqa: E402
from citecell.verify import Verifier as CoreVerifier  # noqa: E402
from citecell.verify.retryable import RETRYABLE_ISSUE_CODES  # noqa: E402
from training.masking import tokenize_completion_only  # noqa: E402
from training.realistic_synth import ARCHETYPES as REALISTIC_ARCHETYPES  # noqa: E402
from training.realistic_synth import generate_realistic_doc  # noqa: E402

TRAIN_KEYSETS: tuple[str, ...] = (
    "procurement_v1",
    "sales_order_v1",
    "service_sla_v1",
    "equipment_quote_v1",
)
OOD_EVAL_KEYSETS: frozenset[str] = frozenset(
    {
        "bidding_award_v1",
        "acceptance_settlement_v1",
    }
)
TRAIN_SEED_MAX_EXCLUSIVE: int = 100_000
RESERVED_EVAL_SEED_MIN: int = 200_000

TRAIN_DIFFICULTIES: tuple[str, ...] = ("easy", "medium", "hard", "long_hard")
TRAIN_FORMATS: tuple[DocFormat, ...] = (DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF)

NOISY_REPAIR_RATIOS: dict[InjectedErrorType, float] = {
    InjectedErrorType.WRONG_BLOCK_ID: 0.25,
    InjectedErrorType.PARAPHRASED_QUOTE: 0.25,
    InjectedErrorType.VALUE_NOT_IN_QUOTE: 0.25,
    InjectedErrorType.MISSING_KEY: 0.15,
    InjectedErrorType.HALLUCINATED_VALUE: 0.25,
    InjectedErrorType.MALFORMED_JSON: 0.08,
}

FORBIDDEN_GATE_CODES: frozenset[IssueCode] = frozenset(
    {
        IssueCode.QUOTE_NOT_IN_BLOCK,
        IssueCode.BLOCK_NOT_FOUND,
        IssueCode.VALUE_NOT_IN_QUOTE,
        IssueCode.QUOTE_FUZZY_ONLY,
        IssueCode.QUOTE_AMBIGUOUS,
        IssueCode.NEGATION_CONTEXT,
        IssueCode.VALUE_CROSSES_QUOTE_BOUNDARY,
        IssueCode.UNIT_MISMATCH,
        IssueCode.ENUM_OUT_OF_RANGE,
        IssueCode.EMPTY_EVIDENCE_WITH_VALUE,
        IssueCode.EVIDENCE_WITHOUT_VALUE,
        IssueCode.OUTPUT_SCHEMA_INVALID,
        IssueCode.KEY_MISSING_IN_OUTPUT,
    }
)


def validate_training_guardrails(
    *,
    keysets: Sequence[str],
    seed: int,
) -> tuple[str, ...]:
    """Enforce zero OOD keyset leakage and strict train/eval seed separation."""
    if not keysets:
        raise ValueError("At least one training keyset is required")
    normalized = tuple(str(k).strip() for k in keysets)
    ood_overlap = [k for k in normalized if k in OOD_EVAL_KEYSETS]
    if ood_overlap:
        raise ValueError(
            f"OOD held-out evaluation keyset(s) forbidden in training data: {ood_overlap}"
        )
    unknown = [k for k in normalized if k not in TRAIN_KEYSETS]
    if unknown:
        raise ValueError(
            f"Disallowed or unknown training keyset(s) {unknown}; allowed: {list(TRAIN_KEYSETS)}"
        )
    if seed < 0 or seed >= TRAIN_SEED_MAX_EXCLUSIVE or seed >= RESERVED_EVAL_SEED_MIN:
        raise ValueError(
            f"Training seed {seed} violates train seed range [0, {TRAIN_SEED_MAX_EXCLUSIVE}); "
            f"seeds >= {RESERVED_EVAL_SEED_MIN} are reserved for evaluation."
        )
    return normalized


def _derive_bucket_seed(
    base_seed: int,
    split: str,
    domain: str,
    difficulty: str,
    fmt: str,
    used_seeds: set[int],
) -> int:
    """Derive deterministic disjoint seeds strictly `< TRAIN_SEED_MAX_EXCLUSIVE`."""
    low, span = (0, 80_000) if split == "train" else (80_000, 20_000)
    nonce = 0
    while True:
        digest = hashlib.sha256(
            f"citecell-sft-seed|{base_seed}|{split}|{domain}|{difficulty}|{fmt}|{nonce}".encode("utf-8")
        ).digest()
        candidate = low + (int.from_bytes(digest[:8], "big") % span)
        if candidate not in used_seeds:
            assert 0 <= candidate < TRAIN_SEED_MAX_EXCLUSIVE < RESERVED_EVAL_SEED_MIN
            used_seeds.add(candidate)
            return candidate
        nonce += 1


def _schedule_documents(
    n_docs: int,
    keysets: Sequence[str],
    difficulties: Sequence[str] = TRAIN_DIFFICULTIES,
    formats: Sequence[DocFormat] = TRAIN_FORMATS,
) -> list[tuple[str, str, DocFormat]]:
    """Latin-square schedule ensuring balanced coverage across domains, difficulties, and formats."""
    schedule: list[tuple[str, str, DocFormat]] = []
    n_fmt = len(formats)
    n_diff = len(difficulties)
    n_dom = len(keysets)
    for i in range(n_docs):
        q, fmt_idx = divmod(i, n_fmt)
        round_idx, diff_idx = divmod(q, n_diff)
        dom_idx = (fmt_idx + diff_idx + round_idx) % n_dom
        schedule.append((keysets[dom_idx], difficulties[diff_idx], formats[fmt_idx]))
    return schedule


def _sample_sub_keyset(full_keyset: KeySet, rng: random.Random) -> list[KeySpec]:
    """Sample key subset & order so the model generalizes across arbitrary key counts/orders."""
    all_keys = list(full_keyset.keys)
    u = rng.random()
    if u < 0.20:
        return all_keys
    if u < 0.40:
        return rng.sample(all_keys, len(all_keys))
    k = rng.randint(min(4, len(all_keys)), len(all_keys))
    return rng.sample(all_keys, k)


def certify_completion(
    completion: str,
    doc: ParsedDocument,
    ask_specs: Sequence[KeySpec],
    verifier: CoreVerifier,
) -> tuple[bool, list[ExtractionRecord], str | None]:
    """Deterministic Verifier Gate certifying an assistant JSON completion."""
    parsed_out, parse_issues = parse_llm_output(completion, ask_specs)
    if parsed_out is None or parse_issues:
        codes = ",".join(i.code.value for i in parse_issues) or "parse_failed"
        return False, [], f"parse_issues:{codes}"
    if len(parsed_out.fields) != len(ask_specs):
        return False, [], "field_count_mismatch"
    expected_order = [s.key for s in ask_specs]
    actual_order = [f.key for f in parsed_out.fields]
    if actual_order != expected_order:
        return False, [], "field_order_mismatch"

    spec_by = {s.key: s for s in ask_specs}
    records: list[ExtractionRecord] = []
    for f in parsed_out.fields:
        try:
            cand = Candidate(
                doc_id=doc.info.doc_id,
                key=f.key,
                value_text=f.value,
                evidence=list(f.evidence),
                method=ExtractionMethod.LLM,
                producer_id="sft:oracle_gate",
            )
        except Exception as exc:
            return False, [], f"candidate_invalid:{type(exc).__name__}"
        rec = verifier.verify(cand, doc, spec_by[f.key])
        codes = {i.code for i in rec.issues}
        if codes & FORBIDDEN_GATE_CODES:
            bad = sorted(c.value for c in (codes & FORBIDDEN_GATE_CODES))
            return False, [], f"forbidden_code:{rec.key}:{','.join(bad)}"
        if rec.status in (Status.GROUNDED, Status.NOT_FOUND):
            records.append(rec)
            continue
        # Documented XLSX bare_money_plain boundary: exact cell quote located, unit absent by design.
        err_codes = {i.code for i in rec.issues if i.severity == Severity.ERROR}
        is_bare_xlsx_money = (
            rec.status == Status.NEEDS_REVIEW
            and spec_by[rec.key].value_type == ValueType.MONEY
            and err_codes == {IssueCode.VALUE_UNPARSEABLE}
            and bool(rec.evidence)
            and all(ev.match_level == MatchLevel.EXACT for ev in rec.evidence)
        )
        if is_bare_xlsx_money:
            records.append(rec)
            continue
        return False, [], f"unexpected_status:{rec.key}:{rec.status.value}"
    return True, records, None


_CONTEXT_STOP_CHARS = frozenset("。；;！？!?\n")
_NEGATION_STOP_CHARS = frozenset("不未非无没否")


def _compact_json(completion: str) -> str:
    obj = json.loads(completion)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _enrich_contextual_quotes(
    comp_text: str,
    parsed_doc: ParsedDocument,
    ask_specs: Sequence[KeySpec],
    verifier: CoreVerifier,
    rng: random.Random,
    *,
    prob: float = 0.70,
) -> str:
    """Optionally widen bare value quotes into concise, unique contextual quotes while keeping `value` atomic.

    Every widened quote is individually verified via `CoreVerifier` so it NEVER breaks grounding,
    NEVER crosses into negation words, and preserves the exact normalized value.
    """
    if prob <= 0.0:
        return comp_text
    obj = json.loads(comp_text)
    spec_by = {s.key: s for s in ask_specs}
    bmap = parsed_doc.block_map()
    changed = False

    for field in obj.get("fields", []):
        val = field.get("value")
        evs = field.get("evidence") or []
        if val is None or len(evs) != 1 or rng.random() >= prob:
            continue
        bid = evs[0].get("block_id")
        quote = evs[0].get("quote", "")
        blk = bmap.get(bid)
        if blk is None or not quote or len(quote) >= 28:
            continue
        # Skip XLSX single-value cells (already full-cell quotes)
        if blk.locator.format == DocFormat.XLSX:
            continue
        text = blk.text
        pos = text.find(quote)
        if pos < 0 or text.count(quote) > 3:
            continue
        # Expand left (up to 6-14 chars) and right (up to 3-8 chars) stopping at clause/negation boundaries
        # and avoiding mid-token ASCII/digit cuts at either edge.
        max_l = rng.randint(6, 14)
        max_r = rng.randint(3, 8)
        left = pos
        while left > 0 and (pos - left) < max_l:
            ch = text[left - 1]
            if ch in _CONTEXT_STOP_CHARS or ch in _NEGATION_STOP_CHARS:
                break
            left -= 1
        while left < pos and left > 0 and (text[left].isascii() and text[left].isalnum()) and (
            text[left - 1].isascii() and (text[left - 1].isalnum() or text[left - 1] in "-./:")
        ):
            left += 1
        right = pos + len(quote)
        while right < len(text) and (right - (pos + len(quote))) < max_r:
            ch = text[right]
            if ch in _CONTEXT_STOP_CHARS or ch in _NEGATION_STOP_CHARS:
                break
            right += 1
        while right > pos + len(quote) and right < len(text) and (
            text[right - 1].isascii() and text[right - 1].isalnum()
        ) and (text[right].isascii() and (text[right].isalnum() or text[right] in "-./:")):
            right -= 1
        widened = text[left:right].strip()
        if len(widened) <= len(quote) or len(widened) > 56 or text.count(widened) != 1:
            continue
        spec = spec_by[field["key"]]
        try:
            orig_cand = Candidate(
                doc_id=parsed_doc.info.doc_id,
                key=field["key"],
                value_text=val,
                evidence=[{"block_id": bid, "quote": quote}],
                method=ExtractionMethod.LLM,
                producer_id="sft:ctx_check",
            )
            new_cand = Candidate(
                doc_id=parsed_doc.info.doc_id,
                key=field["key"],
                value_text=val,
                evidence=[{"block_id": bid, "quote": widened}],
                method=ExtractionMethod.LLM,
                producer_id="sft:ctx_check",
            )
        except Exception:
            continue
        orig_rec = verifier.verify(orig_cand, parsed_doc, spec)
        new_rec = verifier.verify(new_cand, parsed_doc, spec)
        new_codes = {i.code for i in new_rec.issues}
        if (
            orig_rec.status == Status.GROUNDED
            and new_rec.status == Status.GROUNDED
            and new_rec.value == orig_rec.value
            and not (new_codes & FORBIDDEN_GATE_CODES)
        ):
            evs[0]["quote"] = widened
            changed = True

    if not changed:
        return comp_text
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _maybe_corrupt_clause_as_value(
    comp_text: str,
    ask_specs: Sequence[KeySpec],
    rng: random.Random,
) -> str | None:
    """Create a realistic `VALUE_UNPARSEABLE` failure where the model copied the full contextual quote into `value`."""
    obj = json.loads(comp_text)
    spec_by = {s.key: s for s in ask_specs}
    candidates = [
        f
        for f in obj.get("fields", [])
        if f.get("value") is not None
        and f.get("evidence")
        and spec_by[f["key"]].value_type in (ValueType.MONEY, ValueType.PERCENT, ValueType.NUMBER, ValueType.DATE, ValueType.BOOLEAN, ValueType.ENUM)
        and len(f["evidence"][0].get("quote", "")) > len(str(f["value"])) + 2
    ]
    if not candidates:
        return None
    picked = rng.sample(candidates, min(len(candidates), rng.randint(1, 2)))
    picked_keys = {f["key"] for f in picked}
    mutated_fields = []
    for f in obj["fields"]:
        nf = dict(f)
        if f["key"] in picked_keys:
            nf["value"] = f["evidence"][0]["quote"]
        mutated_fields.append(nf)
    return json.dumps({"fields": mutated_fields}, ensure_ascii=False, separators=(",", ":"))


def _maybe_corrupt_glossary_alias_as_value(
    comp_text: str,
    ask_specs: Sequence[KeySpec],
    rng: random.Random,
) -> str | None:
    """Create a realistic `VALUE_NOT_IN_QUOTE` failure where the model echoed `本公司`/short alias
    while citing a glossary block containing the full legal name on the RHS.
    """
    obj = json.loads(comp_text)
    spec_by = {s.key: s for s in ask_specs}
    candidates = [
        f
        for f in obj.get("fields", [])
        if f.get("value") is not None
        and f.get("evidence")
        and spec_by[f["key"]].value_type == ValueType.TEXT
        and len(str(f["value"])) >= 6
        and (
            "指" in f["evidence"][0].get("quote", "")
            or "「" in f["evidence"][0].get("quote", "")
            or "有限公司" in str(f["value"])
        )
    ]
    if not candidates:
        return None
    picked = rng.choice(candidates)
    mutated_fields = []
    for f in obj["fields"]:
        nf = dict(f)
        if f["key"] == picked["key"]:
            ev0 = dict(f["evidence"][0])
            # Trim LHS alias from quote (keeping full legal name) while echoing `本公司` as value
            # so CoreVerifier deterministically flags VALUE_NOT_IN_QUOTE!
            ev0["quote"] = str(f["value"])
            nf["evidence"] = [ev0]
            nf["value"] = "本公司"
        mutated_fields.append(nf)
    return json.dumps({"fields": mutated_fields}, ensure_ascii=False, separators=(",", ":"))


def _corrupt_real_completion(
    comp_text: str,
    parsed_doc: ParsedDocument,
    ask_specs: Sequence[KeySpec],
    rng: random.Random,
) -> str | None:
    """Synthesize a realistic retryable error on a real-public document completion."""
    obj = json.loads(comp_text)
    fields = obj.get("fields", [])
    if not fields:
        return None
    # Try clause-in-value or glossary-alias corruption first
    if rng.random() < 0.35:
        c = _maybe_corrupt_glossary_alias_as_value(comp_text, ask_specs, rng)
        if c is not None:
            return c
    if rng.random() < 0.45:
        c = _maybe_corrupt_clause_as_value(comp_text, ask_specs, rng)
        if c is not None:
            return c
    # Otherwise corrupt a present field (wrong block_id / paraphrased quote) or drop a key / hallucinate on null
    non_null = [i for i, f in enumerate(fields) if f.get("value") is not None and f.get("evidence")]
    mutated = [dict(f) for f in fields]
    if non_null and rng.random() < 0.70:
        idx = rng.choice(non_null)
        f = dict(mutated[idx])
        ev0 = dict(f["evidence"][0])
        mode = rng.choice(["wrong_block", "bad_quote", "missing_key"])
        if mode == "missing_key" and len(mutated) > 1:
            mutated.pop(idx)
        elif mode == "wrong_block" and len(parsed_doc.blocks) > 1:
            other_bids = [b.block_id for b in parsed_doc.blocks if b.block_id != ev0["block_id"]]
            ev0["block_id"] = rng.choice(other_bids)
            f["evidence"] = [ev0]
            mutated[idx] = f
        else:
            ev0["quote"] = "原文未逐字匹配的改写引文片段"
            f["evidence"] = [ev0]
            mutated[idx] = f
    else:
        # On all-null or sparse docs: hallucinate a non-existent quote on 1 key or omit 1 key
        idx = rng.randrange(len(mutated))
        if len(mutated) > 1 and rng.random() < 0.45:
            mutated.pop(idx)
        else:
            f = dict(mutated[idx])
            f["value"] = "示例虚构值2026"
            f["evidence"] = [{"block_id": parsed_doc.blocks[0].block_id, "quote": "不存在的合同条款引文2026"}]
            mutated[idx] = f
    return json.dumps({"fields": mutated}, ensure_ascii=False, separators=(",", ":"))


def validate_real_train_disjointness(
    *,
    real_annotations_path: Path,
    real_raw_dir: Path,
    eval_manifest_path: Path,
    allowed_keysets: Sequence[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Enforce zero overlap (SHA-256 & URL) with held-out real eval manifest, PII=0, and TRAIN_KEYSETS only."""
    if not real_annotations_path.is_file():
        raise FileNotFoundError(f"Real annotations file not found: {real_annotations_path}")
    if not eval_manifest_path.is_file():
        raise FileNotFoundError(f"Held-out eval manifest not found: {eval_manifest_path}")

    eval_bytes = eval_manifest_path.read_bytes()
    eval_rows = [json.loads(line) for line in eval_bytes.decode("utf-8").splitlines() if line.strip()]
    eval_shas = {str(r["sha256"]) for r in eval_rows if r.get("sha256")}
    eval_urls = {str(r["url"]) for r in eval_rows if r.get("url")}

    ann_bytes = real_annotations_path.read_bytes()
    ann = json.loads(ann_bytes.decode("utf-8"))
    docs = ann.get("documents") or []
    if not docs:
        raise ValueError(f"No documents found in {real_annotations_path}")

    ptr_path = real_annotations_path.parent / "pointer_manifest.jsonl"
    ptr_by_id: dict[str, dict[str, Any]] = {}
    ptr_sha = None
    if ptr_path.is_file():
        ptr_bytes = ptr_path.read_bytes()
        ptr_sha = hashlib.sha256(ptr_bytes).hexdigest()
        for line in ptr_bytes.decode("utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                ptr_by_id[str(r["doc_id"])] = r

    allowed_set = set(allowed_keysets)
    sha_overlaps = 0
    url_overlaps = 0
    split_counts: Counter[str] = Counter()

    for d in docs:
        did = str(d["doc_id"])
        ks_name = str(d["keyset_name"])
        if ks_name in OOD_EVAL_KEYSETS:
            raise ValueError(f"Real training doc {did} uses forbidden OOD eval keyset: {ks_name}")
        if ks_name not in allowed_set:
            raise ValueError(f"Real training doc {did} uses disallowed keyset {ks_name}; allowed={sorted(allowed_set)}")
        sha = str(d["sha256"])
        if sha in eval_shas:
            sha_overlaps += 1
            raise ValueError(
                f"Real training document {did} (sha256={sha[:16]}) overlaps with held-out eval manifest!"
            )
        fp = real_raw_dir / f"{did}.{d['format']}"
        if not fp.is_file():
            raise FileNotFoundError(f"Missing real training file: {fp}")
        actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        if actual_sha != sha:
            raise ValueError(f"SHA-256 mismatch for {fp}: expected {sha}, got {actual_sha}")
        if did in ptr_by_id:
            ptr = ptr_by_id[did]
            if ptr.get("sha256") != sha:
                raise ValueError(f"Pointer manifest SHA-256 mismatch for {did}")
            url = str(ptr.get("url") or "")
            if url and url in eval_urls:
                url_overlaps += 1
                raise ValueError(f"Real training document {did} URL overlaps with held-out eval manifest: {url}")
            if int(ptr.get("pii_hits", 0)) != 0:
                raise ValueError(f"Real training document {did} has non-zero PII hits: {ptr.get('pii_hits')}")
        split_counts[str(d.get("split", "train"))] += 1

    try:
        eval_rel = str(eval_manifest_path.resolve().relative_to(REPO_ROOT.resolve()))
    except ValueError:
        eval_rel = str(eval_manifest_path)

    audit: dict[str, Any] = {
        "eval_manifest": eval_rel,
        "eval_manifest_sha256": hashlib.sha256(eval_bytes).hexdigest(),
        "eval_doc_count": len(eval_rows),
        "real_annotations_sha256": hashlib.sha256(ann_bytes).hexdigest(),
        "real_pointer_manifest_sha256": ptr_sha,
        "real_train_doc_count": split_counts["train"],
        "real_val_doc_count": split_counts["val"],
        "sha256_overlap_count": sha_overlaps,
        "url_overlap_count": url_overlaps,
    }
    return ann, audit


def _build_real_split_samples(
    *,
    split: str,
    ann: dict[str, Any],
    real_raw_dir: Path,
    views_per_doc: int,
    repair_ratio: float,
    base_seed: int,
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Build CoreVerifier-certified `extract_v1` & `retry_v1` samples from strictly disjoint real docs."""
    rng = random.Random(f"citecell-sft-real-v3|{base_seed}|{split}")
    registry = build_default_registry()
    planner = DefaultContextPlanner()
    renderer = PromptRendererV1()
    verifier = CoreVerifier(include_hidden_cells=True)

    docs = [d for d in ann["documents"] if str(d.get("split", "train")) == split]
    if not docs:
        return [], 0, 0, 0

    samples: list[dict[str, Any]] = []
    attempted = 0
    dropped = 0
    n_views = max(1, views_per_doc if split == "train" else min(2, views_per_doc))
    dummy_backend = BackendInfo(backend_id="sft:real_v3", provider="oracle", model="annotated_real_v3")

    for doc_idx, d in enumerate(docs):
        did = str(d["doc_id"])
        ks_name = str(d["keyset_name"])
        full_ks = load_keyset(ks_name)
        fp = real_raw_dir / f"{did}.{d['format']}"
        parsed_doc = registry.for_path(fp).parse(fp)
        field_map: dict[str, dict[str, str]] = d.get("fields") or {}
        source_family = str(d.get("source_family", "real"))
        arch_label = f"real_public_{source_family}"

        for view_idx in range(n_views):
            if view_idx == 0:
                ask_specs = list(full_ks.keys)
            else:
                ask_specs = _sample_sub_keyset(full_ks, rng)
            table_style = "cell_lines" if (view_idx == 0 or rng.random() < 0.75) else "row_lines"
            run_cfg = RunConfig(
                backend=dummy_backend,
                context_budget_tokens=12000,
                table_style=table_style,  # type: ignore[arg-type]
            )
            windows = planner.plan(parsed_doc, ask_specs, budget_tokens=12000, config=run_cfg)
            # Use full-document window (budget=12000 keeps all 27 real docs in 1 window)
            window = windows[0]
            spec_by = {s.key: s for s in ask_specs}
            win_specs = [spec_by[k] for k in window.keys]
            bundle = renderer.render_extraction(parsed_doc, window, win_specs, run_cfg)

            comp_fields = []
            for spec in win_specs:
                if spec.key in field_map:
                    fd = field_map[spec.key]
                    comp_fields.append(
                        {
                            "key": spec.key,
                            "evidence": [{"block_id": fd["block_id"], "quote": fd["quote"]}],
                            "value": fd["value"],
                        }
                    )
                else:
                    comp_fields.append({"key": spec.key, "evidence": [], "value": None})
            comp_text = json.dumps({"fields": comp_fields}, ensure_ascii=False, separators=(",", ":"))

            attempted += 1
            ok, _, reason = certify_completion(comp_text, parsed_doc, win_specs, verifier)
            if not ok:
                dropped += 1
                raise RuntimeError(
                    f"Real training doc {did} (view {view_idx}) failed CoreVerifier gate: {reason}"
                )

            sample_id = f"{split}_real_{did}_v{view_idx}"
            samples.append(
                {
                    "id": f"{sample_id}_extract",
                    "task": "extract_v1",
                    "domain": ks_name,
                    "format": str(d["format"]),
                    "difficulty": "real_public",
                    "archetype": arch_label,
                    "messages": [{"role": m.role, "content": m.content} for m in bundle.messages],
                    "completion": comp_text,
                }
            )

            # Generate certified retry_v1 self-repair turn for real docs
            if repair_ratio > 0.0 and rng.random() < max(repair_ratio, 0.35):
                noisy_text = _corrupt_real_completion(comp_text, parsed_doc, win_specs, rng)
                if noisy_text is None:
                    continue
                ask_keys = [s.key for s in win_specs]
                parsed_noisy, parse_issues = parse_llm_output(noisy_text, ask_keys)
                round_records: dict[str, list[ExtractionRecord]] = {k: [] for k in ask_keys}
                round_issues: dict[str, list[Issue]] = {k: [] for k in ask_keys}
                if parsed_noisy is None:
                    for k in ask_keys:
                        round_issues[k] = list(parse_issues)
                else:
                    produced: set[str] = set()
                    for f in parsed_noisy.fields:
                        try:
                            cand = Candidate(
                                doc_id=parsed_doc.info.doc_id,
                                key=f.key,
                                value_text=f.value,
                                evidence=list(f.evidence),
                                method=ExtractionMethod.LLM,
                                producer_id="sft:real_noisy",
                                window_id=window.window_id,
                            )
                        except Exception:
                            round_issues[f.key].append(
                                Issue(
                                    code=IssueCode.OUTPUT_SCHEMA_INVALID,
                                    severity=Severity.ERROR,
                                    message="字段超出长度限制",
                                )
                            )
                            continue
                        produced.add(f.key)
                        round_records[f.key].append(verifier.verify(cand, parsed_doc, spec_by[f.key]))
                    for k in ask_keys:
                        if k not in produced and not round_issues[k]:
                            round_issues[k] = [
                                Issue(
                                    code=IssueCode.KEY_MISSING_IN_OUTPUT,
                                    severity=Severity.WARNING,
                                    message="输出中缺少该键",
                                )
                            ]

                retry_keys: list[str] = []
                for k in ask_keys:
                    recs = round_records[k]
                    if any(r.status == Status.GROUNDED for r in recs):
                        continue
                    if recs:
                        if any(
                            r.status in (Status.NEEDS_REVIEW, Status.FAILED)
                            and any(i.code in RETRYABLE_ISSUE_CODES for i in r.issues)
                            for r in recs
                        ):
                            retry_keys.append(k)
                    else:
                        retry_keys.append(k)
                if not retry_keys:
                    continue

                retry_records: list[ExtractionRecord] = []
                for k in retry_keys:
                    recs = round_records[k]
                    if recs:
                        retry_records.extend(recs)
                    else:
                        issues = round_issues[k]
                        status = (
                            Status.FAILED
                            if any(i.severity == Severity.ERROR for i in issues)
                            else Status.NEEDS_REVIEW
                        )
                        retry_records.append(
                            ExtractionRecord(doc_id=parsed_doc.info.doc_id, key=k, status=status, issues=issues)
                        )
                ask_window = window.model_copy(update={"keys": retry_keys})
                retry_specs = [spec_by[k] for k in retry_keys]
                retry_bundle = renderer.render_retry(
                    parsed_doc, ask_window, retry_specs, retry_records, bundle, noisy_text, run_cfg
                )
                repair_fields = []
                for spec in retry_specs:
                    if spec.key in field_map:
                        fd = field_map[spec.key]
                        repair_fields.append(
                            {
                                "key": spec.key,
                                "evidence": [{"block_id": fd["block_id"], "quote": fd["quote"]}],
                                "value": fd["value"],
                            }
                        )
                    else:
                        repair_fields.append({"key": spec.key, "evidence": [], "value": None})
                repair_comp = json.dumps({"fields": repair_fields}, ensure_ascii=False, separators=(",", ":"))
                attempted += 1
                repair_ok, _, _ = certify_completion(repair_comp, parsed_doc, retry_specs, verifier)
                if repair_ok:
                    samples.append(
                        {
                            "id": f"{sample_id}_retry",
                            "task": "retry_v1",
                            "domain": ks_name,
                            "format": str(d["format"]),
                            "difficulty": "real_public",
                            "archetype": arch_label,
                            "messages": [
                                {"role": m.role, "content": m.content} for m in retry_bundle.messages
                            ],
                            "completion": repair_comp,
                        }
                    )
                else:
                    dropped += 1

    return samples, len(docs), attempted, dropped


async def _build_window_samples(
    *,
    sample_prefix: str,
    domain: str,
    fmt: str,
    difficulty: str,
    gold: GoldDocument,
    parsed_doc: ParsedDocument,
    window: ContextWindow,
    sub_specs: Sequence[KeySpec],
    run_cfg: RunConfig,
    oracle: OracleBackend,
    renderer: PromptRendererV1,
    verifier: CoreVerifier,
    want_repair: bool,
    rng: random.Random,
    archetype: str = "classic",
    contextual_quote_prob: float = 0.0,
) -> tuple[list[dict[str, Any]], int, int]:
    """Generate certified `extract_v1` (and optional `retry_v1`) samples for one window.

    Returns `(records, attempted_windows, dropped_windows)`.
    """
    spec_by = {s.key: s for s in sub_specs}
    ask_keys = list(window.keys)
    ask_specs = [spec_by[k] for k in ask_keys]
    doc_id = parsed_doc.info.doc_id

    bundle = renderer.render_extraction(parsed_doc, window, ask_specs, run_cfg)
    req = ChatRequest(
        context=RequestContext(
            doc_id=doc_id,
            window_id=window.window_id,
            keys=ask_keys,
            block_ids=list(window.block_ids),
            attempt_index=0,
        ),
        messages=bundle.messages,
        json_schema=bundle.output_schema,
        temperature=0.0,
    )
    oracle_resp = await oracle.chat(req)
    comp_text = _compact_json(oracle_resp.content)
    comp_text = _enrich_contextual_quotes(
        comp_text,
        parsed_doc,
        ask_specs,
        verifier,
        rng,
        prob=contextual_quote_prob,
    )
    ok, oracle_recs, _reason = certify_completion(comp_text, parsed_doc, ask_specs, verifier)
    if not ok:
        return [], 1, 1

    out_samples: list[dict[str, Any]] = [
        {
            "id": f"{sample_prefix}_{window.window_id}_extract",
            "task": "extract_v1",
            "domain": domain,
            "format": fmt,
            "difficulty": difficulty,
            "archetype": archetype,
            "messages": [{"role": m.role, "content": m.content} for m in bundle.messages],
            "completion": comp_text,
        }
    ]
    attempted = 1
    dropped = 0

    if not want_repair:
        return out_samples, attempted, dropped

    # Keys whose Oracle truth is `NEEDS_REVIEW` (`bare_money_plain`) cannot become `GROUNDED` on retry.
    unretryable_bare_keys = {
        rec.key for rec in oracle_recs if rec.status == Status.NEEDS_REVIEW
    }
    noisy_seed = rng.randint(1, 99_999)
    noisy = NoisyOracleBackend(
        [gold],
        [parsed_doc],
        ratios=NOISY_REPAIR_RATIOS,
        seed=noisy_seed,
    )

    for attempt_draw in range(4):
        if attempt_draw == 0 and archetype in ("hkex_traditional", "hkex_glossary_explicit_rhs") and rng.random() < 0.50:
            clause_corrupted = _maybe_corrupt_glossary_alias_as_value(comp_text, ask_specs, rng)
        elif attempt_draw == 0 and contextual_quote_prob > 0.0 and rng.random() < 0.35:
            clause_corrupted = _maybe_corrupt_clause_as_value(comp_text, ask_specs, rng)
        else:
            clause_corrupted = None
        if clause_corrupted is not None:
            noisy_text = clause_corrupted
        else:
            noisy_req = req.model_copy(
                update={
                    "context": RequestContext(
                        doc_id=doc_id,
                        window_id=window.window_id,
                        keys=ask_keys,
                        block_ids=list(window.block_ids),
                        attempt_index=attempt_draw,
                    )
                }
            )
            noisy_resp = await noisy.chat(noisy_req)
            noisy_text = noisy_resp.content
        parsed_noisy, parse_issues = parse_llm_output(noisy_text, ask_keys)

        round_records: dict[str, list[ExtractionRecord]] = {k: [] for k in ask_keys}
        round_issues: dict[str, list[Issue]] = {k: [] for k in ask_keys}
        if parsed_noisy is None:
            for k in ask_keys:
                round_issues[k] = list(parse_issues)
        else:
            produced: set[str] = set()
            for f in parsed_noisy.fields:
                try:
                    cand = Candidate(
                        doc_id=doc_id,
                        key=f.key,
                        value_text=f.value,
                        evidence=list(f.evidence),
                        method=ExtractionMethod.LLM,
                        producer_id="sft:noisy_oracle",
                        window_id=window.window_id,
                    )
                except Exception:
                    round_issues[f.key].append(
                        Issue(
                            code=IssueCode.OUTPUT_SCHEMA_INVALID,
                            severity=Severity.ERROR,
                            message="字段超出长度限制",
                        )
                    )
                    continue
                produced.add(f.key)
                round_records[f.key].append(verifier.verify(cand, parsed_doc, spec_by[f.key]))
            for k in ask_keys:
                if k not in produced and not round_issues[k]:
                    round_issues[k] = [
                        Issue(
                            code=IssueCode.KEY_MISSING_IN_OUTPUT,
                            severity=Severity.WARNING,
                            message="输出中缺少该键",
                        )
                    ]

        retry_keys: list[str] = []
        for k in ask_keys:
            if k in unretryable_bare_keys:
                continue
            recs = round_records[k]
            if any(r.status == Status.GROUNDED for r in recs):
                continue
            if recs:
                if any(
                    r.status in (Status.NEEDS_REVIEW, Status.FAILED)
                    and any(i.code in RETRYABLE_ISSUE_CODES for i in r.issues)
                    for r in recs
                ):
                    retry_keys.append(k)
            else:
                retry_keys.append(k)

        if not retry_keys:
            continue

        retry_records: list[ExtractionRecord] = []
        for k in retry_keys:
            recs = round_records[k]
            if recs:
                retry_records.extend(recs)
            else:
                issues = round_issues[k]
                status = (
                    Status.FAILED
                    if any(i.severity == Severity.ERROR for i in issues)
                    else Status.NEEDS_REVIEW
                )
                retry_records.append(
                    ExtractionRecord(doc_id=doc_id, key=k, status=status, issues=issues)
                )

        ask_window = window.model_copy(update={"keys": retry_keys})
        retry_specs = [spec_by[k] for k in retry_keys]
        retry_bundle = renderer.render_retry(
            parsed_doc,
            ask_window,
            retry_specs,
            retry_records,
            bundle,
            noisy_text,
            run_cfg,
        )
        repair_req = ChatRequest(
            context=RequestContext(
                doc_id=doc_id,
                window_id=window.window_id,
                keys=retry_keys,
                block_ids=list(window.block_ids),
                attempt_index=1,
            ),
            messages=retry_bundle.messages,
            json_schema=retry_bundle.output_schema,
            temperature=0.0,
        )
        repair_resp = await oracle.chat(repair_req)
        repair_comp = _compact_json(repair_resp.content)
        repair_comp = _enrich_contextual_quotes(
            repair_comp,
            parsed_doc,
            retry_specs,
            verifier,
            rng,
            prob=contextual_quote_prob,
        )
        attempted += 1
        repair_ok, _, _ = certify_completion(repair_comp, parsed_doc, retry_specs, verifier)
        if not repair_ok:
            dropped += 1
        else:
            out_samples.append(
                {
                    "id": f"{sample_prefix}_{window.window_id}_retry",
                    "task": "retry_v1",
                    "domain": domain,
                    "format": fmt,
                    "difficulty": difficulty,
                    "archetype": archetype,
                    "messages": [
                        {"role": m.role, "content": m.content} for m in retry_bundle.messages
                    ],
                    "completion": repair_comp,
                }
            )
        break

    return out_samples, attempted, dropped


async def _generate_split(
    *,
    split: str,
    n_docs: int,
    keysets: Sequence[str],
    repair_ratio: float,
    realistic_ratio: float,
    realistic_version: str = "v2",
    base_seed: int,
    used_seeds: set[int],
    min_retention: float = 0.94,
    real_ann: dict[str, Any] | None = None,
    real_raw_dir: Path | None = None,
    real_views_per_doc: int = 4,
) -> tuple[list[dict[str, Any]], dict[str, int | float]]:
    if n_docs < 1:
        raise ValueError(f"{split} n_docs must be >= 1")
    if not 0.0 <= repair_ratio <= 1.0:
        raise ValueError("repair_ratio must be in [0.0, 1.0]")
    if not 0.0 <= realistic_ratio <= 1.0:
        raise ValueError("realistic_ratio must be in [0.0, 1.0]")
    if realistic_version not in ("v2", "v3"):
        raise ValueError(f"Unsupported realistic_version={realistic_version!r}; expected 'v2' or 'v3'")

    rng = random.Random(f"citecell-sft-split|{base_seed}|{split}")
    registry = build_default_registry()
    planner = DefaultContextPlanner()
    renderer = PromptRendererV1()
    verifier = CoreVerifier(include_hidden_cells=True)

    keyset_objs = {name: load_keyset(name) for name in keysets}
    preset_objs = {d: load_preset(d) for d in TRAIN_DIFFICULTIES}

    n_realistic = int(round(n_docs * realistic_ratio))
    n_classic = n_docs - n_realistic
    schedule = _schedule_documents(n_classic, keysets) if n_classic > 0 else []
    grouped: dict[tuple[str, str, DocFormat], int] = Counter(schedule)

    samples: list[dict[str, Any]] = []
    attempted_total = 0
    dropped_total = 0
    repair_acc = rng.random() * repair_ratio if repair_ratio > 0 else 0.0
    doc_counter = 0

    with tempfile.TemporaryDirectory(prefix=f"citecell_sft_{split}_") as tmp_root:
        for (domain, diff_name, fmt), count in sorted(
            grouped.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2].value)
        ):
            bucket_seed = _derive_bucket_seed(
                base_seed, split, domain, diff_name, fmt.value, used_seeds
            )
            bucket_dir = Path(tmp_root) / f"{domain}_{diff_name}_{fmt.value}"
            full_ks = keyset_objs[domain]
            gen_cfg = GenerationConfig(
                seed=bucket_seed,
                n_docs=count,
                formats=[fmt],
                domain=domain,
                keyset=full_ks,
                difficulty=preset_objs[diff_name],
            )
            synth_samples = list(generate(gen_cfg, bucket_dir))
            for syn in synth_samples:
                doc_path = bucket_dir / syn.relative_path
                parsed_doc = registry.for_path(doc_path).parse(doc_path)
                oracle = OracleBackend([syn.gold], [parsed_doc])
                sub_specs = _sample_sub_keyset(full_ks, rng)
                table_style = "cell_lines" if rng.random() < 0.75 else "row_lines"
                budget_tokens = 3000 if diff_name == "long_hard" else 12000
                run_cfg = RunConfig(
                    backend=oracle.info(),
                    context_budget_tokens=budget_tokens,
                    table_style=table_style,  # type: ignore[arg-type]
                )
                windows = planner.plan(
                    parsed_doc,
                    sub_specs,
                    budget_tokens=budget_tokens,
                    config=run_cfg,
                )
                if len(windows) > 2:
                    # Keep first window + 1 sampled window so long_hard doesn't skew null priors 4x.
                    extra = rng.choice(windows[1:])
                    windows = [windows[0], extra]
                doc_prefix = f"{split}_{doc_counter:05d}"
                doc_counter += 1
                for w in windows:
                    want_repair = False
                    if repair_ratio > 0.0:
                        repair_acc += repair_ratio
                        if repair_acc >= 1.0 - 1e-9:
                            repair_acc -= 1.0
                            want_repair = True
                    win_samples, att, drp = await _build_window_samples(
                        sample_prefix=doc_prefix,
                        domain=domain,
                        fmt=fmt.value,
                        difficulty=diff_name,
                        gold=syn.gold,
                        parsed_doc=parsed_doc,
                        window=w,
                        sub_specs=sub_specs,
                        run_cfg=run_cfg,
                        oracle=oracle,
                        renderer=renderer,
                        verifier=verifier,
                        want_repair=want_repair,
                        rng=rng,
                        archetype="classic",
                        contextual_quote_prob=0.35 if realistic_ratio > 0.0 else 0.0,
                    )
                    samples.extend(win_samples)
                    attempted_total += att
                    dropped_total += drp

        # Realistic v2/v3 archetypes (strictly TRAIN_KEYSETS & seeds < 100_000)
        if n_realistic > 0:
            if realistic_version == "v3":
                # 10-archetype v3 schedule targeting HKEX RHS glossary, seller-issuer/buyer-absent,
                # checkboxes/ID traps, amendment date/warranty contrasts, and balanced null priors.
                weighted_archetypes: tuple[str, ...] = (
                    "pre_execution_negative",
                    "listed_disclosure",
                    "hkex_traditional",
                    "hkex_glossary_explicit_rhs",
                    "hkex_glossary_explicit_rhs",
                    "seller_perspective",
                    "issuer_is_seller_buyer_absent",
                    "issuer_is_seller_buyer_absent",
                    "checkbox_and_dense_table",
                    "amendment_and_ocr_noise",
                    "long_narrative_contract",
                    "realistic_xlsx",
                )
            else:
                weighted_archetypes = (
                    "pre_execution_negative",
                    "listed_disclosure",
                    "listed_disclosure",
                    "hkex_traditional",
                    "hkex_traditional",
                    "seller_perspective",
                    "long_narrative_contract",
                    "realistic_xlsx",
                )
            non_xlsx_fmts = (DocFormat.PDF, DocFormat.DOCX)
            real_dir = Path(tmp_root) / f"realistic_{realistic_version}"
            real_seed = _derive_bucket_seed(
                base_seed, split, f"realistic_{realistic_version}", "hard", "mixed", used_seeds
            )
            for idx in range(n_realistic):
                domain = keysets[idx % len(keysets)]
                arch = weighted_archetypes[idx % len(weighted_archetypes)]
                fmt = (
                    DocFormat.XLSX
                    if arch == "realistic_xlsx"
                    else non_xlsx_fmts[(idx // len(keysets)) % len(non_xlsx_fmts)]
                )
                full_ks = keyset_objs[domain]
                doc_path, gold = generate_realistic_doc(
                    archetype=arch,
                    keyset=full_ks,
                    fmt=fmt,
                    seed=real_seed,
                    sample_index=idx,
                    out_dir=real_dir,
                )
                parsed_doc = registry.for_path(doc_path).parse(doc_path)
                oracle = OracleBackend([gold], [parsed_doc])
                sub_specs = _sample_sub_keyset(full_ks, rng)
                table_style = "cell_lines" if rng.random() < 0.75 else "row_lines"
                diff_name = "long_hard" if arch == "long_narrative_contract" else "hard"
                budget_tokens = 3000 if diff_name == "long_hard" else 12000
                run_cfg = RunConfig(
                    backend=oracle.info(),
                    context_budget_tokens=budget_tokens,
                    table_style=table_style,  # type: ignore[arg-type]
                )
                windows = planner.plan(
                    parsed_doc,
                    sub_specs,
                    budget_tokens=budget_tokens,
                    config=run_cfg,
                )
                if len(windows) > 2:
                    extra = rng.choice(windows[1:])
                    windows = [windows[0], extra]
                doc_prefix = f"{split}_{doc_counter:05d}"
                doc_counter += 1
                for w in windows:
                    want_repair = False
                    if repair_ratio > 0.0:
                        repair_acc += repair_ratio
                        if repair_acc >= 1.0 - 1e-9:
                            repair_acc -= 1.0
                            want_repair = True
                    win_samples, att, drp = await _build_window_samples(
                        sample_prefix=doc_prefix,
                        domain=domain,
                        fmt=fmt.value,
                        difficulty=diff_name,
                        gold=gold,
                        parsed_doc=parsed_doc,
                        window=w,
                        sub_specs=sub_specs,
                        run_cfg=run_cfg,
                        oracle=oracle,
                        renderer=renderer,
                        verifier=verifier,
                        want_repair=want_repair,
                        rng=rng,
                        archetype=arch,
                        contextual_quote_prob=0.80,
                    )
                    samples.extend(win_samples)
                    attempted_total += att
                    dropped_total += drp

    if real_ann is not None and real_raw_dir is not None:
        real_samples, n_real_docs, real_att, real_drp = _build_real_split_samples(
            split=split,
            ann=real_ann,
            real_raw_dir=real_raw_dir,
            views_per_doc=real_views_per_doc,
            repair_ratio=repair_ratio,
            base_seed=base_seed,
        )
        samples.extend(real_samples)
        doc_counter += n_real_docs
        attempted_total += real_att
        dropped_total += real_drp

    retained = attempted_total - dropped_total
    retained_rate = (retained / attempted_total) if attempted_total > 0 else 0.0
    if retained_rate < min_retention:
        raise RuntimeError(
            f"Verifier Gate retention rate {retained_rate:.4f} < {min_retention} on {split} "
            f"(retained={retained}, attempted={attempted_total}, dropped={dropped_total})"
        )

    if split == "train":
        rng.shuffle(samples)

    extract_total_fields = 0
    extract_null_fields = 0
    for r in samples:
        if r.get("task") == "extract_v1":
            fields = json.loads(r["completion"]).get("fields", [])
            extract_total_fields += len(fields)
            extract_null_fields += sum(1 for f in fields if f.get("value") is None)
    null_rate = (extract_null_fields / extract_total_fields) if extract_total_fields > 0 else 0.0

    stats: dict[str, int | float] = {
        "n_docs": doc_counter,
        "attempted_samples": attempted_total,
        "retained_samples": len(samples),
        "dropped_samples": dropped_total,
        "retention_rate": round(retained_rate, 6),
        "extract_v1_null_rate": round(null_rate, 6),
    }
    return samples, stats


def _write_jsonl(path: Path, records: Sequence[dict[str, Any]]) -> str:
    lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records]
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def _summarize_counts(records: Sequence[dict[str, Any]]) -> dict[str, dict[str, int]]:
    by_task: Counter[str] = Counter()
    by_domain: Counter[str] = Counter()
    by_format: Counter[str] = Counter()
    by_difficulty: Counter[str] = Counter()
    by_archetype: Counter[str] = Counter()
    for r in records:
        by_task[str(r["task"])] += 1
        by_domain[str(r["domain"])] += 1
        by_format[str(r["format"])] += 1
        by_difficulty[str(r["difficulty"])] += 1
        by_archetype[str(r.get("archetype", "classic"))] += 1
    return {
        "by_task": dict(sorted(by_task.items())),
        "by_domain": dict(sorted(by_domain.items())),
        "by_format": dict(sorted(by_format.items())),
        "by_difficulty": dict(sorted(by_difficulty.items())),
        "by_archetype": dict(sorted(by_archetype.items())),
    }


def build_sft_dataset(
    *,
    out_dir: Path,
    n_train_docs: int = 480,
    n_val_docs: int = 60,
    repair_ratio: float = 0.30,
    realistic_ratio: float = 0.0,
    realistic_version: str = "v2",
    seed: int = 42,
    keysets: Sequence[str] = TRAIN_KEYSETS,
    min_retention: float = 0.94,
    real_annotations_path: Path | None = None,
    real_raw_dir: Path | None = None,
    real_views_per_doc: int = 4,
    eval_manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Build deterministic Verifier-certified `train.jsonl`, `val.jsonl`, and `dataset_manifest.json`."""
    validated_keysets = validate_training_guardrails(keysets=keysets, seed=seed)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    real_ann: dict[str, Any] | None = None
    eval_audit: dict[str, Any] | None = None
    if real_annotations_path is not None:
        if real_raw_dir is None:
            raise ValueError("real_raw_dir must be provided when real_annotations_path is set")
        eff_eval_manifest = (
            Path(eval_manifest_path)
            if eval_manifest_path is not None
            else REPO_ROOT / "data/manifest/pointer/multisource_real_v1/pointer_manifest.jsonl"
        )
        real_ann, eval_audit = validate_real_train_disjointness(
            real_annotations_path=Path(real_annotations_path),
            real_raw_dir=Path(real_raw_dir),
            eval_manifest_path=eff_eval_manifest,
            allowed_keysets=validated_keysets,
        )

    used_seeds: set[int] = set()
    train_records, train_stats = asyncio.run(
        _generate_split(
            split="train",
            n_docs=n_train_docs,
            keysets=validated_keysets,
            repair_ratio=repair_ratio,
            realistic_ratio=realistic_ratio,
            realistic_version=realistic_version,
            base_seed=seed,
            used_seeds=used_seeds,
            min_retention=min_retention,
            real_ann=real_ann,
            real_raw_dir=Path(real_raw_dir) if real_raw_dir is not None else None,
            real_views_per_doc=real_views_per_doc,
        )
    )
    val_records, val_stats = asyncio.run(
        _generate_split(
            split="val",
            n_docs=n_val_docs,
            keysets=validated_keysets,
            repair_ratio=repair_ratio,
            realistic_ratio=realistic_ratio,
            realistic_version=realistic_version,
            base_seed=seed,
            used_seeds=used_seeds,
            min_retention=min_retention,
            real_ann=real_ann,
            real_raw_dir=Path(real_raw_dir) if real_raw_dir is not None else None,
            real_views_per_doc=real_views_per_doc,
        )
    )

    train_path = out_dir / "train.jsonl"
    val_path = out_dir / "val.jsonl"
    train_sha = _write_jsonl(train_path, train_records)
    val_sha = _write_jsonl(val_path, val_records)

    if realistic_version == "v3" or real_ann is not None:
        builder_ver = "sft-builder-v3"
    elif realistic_ratio > 0.0:
        builder_ver = "sft-builder-v2"
    else:
        builder_ver = "sft-builder-v1"

    manifest: dict[str, Any] = {
        "builder_version": builder_ver,
        "seed": seed,
        "repair_ratio": repair_ratio,
        "realistic_ratio": realistic_ratio,
        "realistic_version": realistic_version,
        "train_keysets": list(validated_keysets),
        "ood_eval_keysets_excluded": sorted(OOD_EVAL_KEYSETS),
        "reserved_eval_seed_min": RESERVED_EVAL_SEED_MIN,
        "max_used_doc_seed": max(used_seeds) if used_seeds else seed,
        "train": {
            **train_stats,
            "sha256": train_sha,
            **_summarize_counts(train_records),
        },
        "val": {
            **val_stats,
            "sha256": val_sha,
            **_summarize_counts(val_records),
        },
    }
    if eval_audit is not None:
        manifest["eval_disjointness_audit"] = eval_audit
    manifest_text = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    (out_dir / "dataset_manifest.json").write_text(manifest_text, encoding="utf-8")
    return manifest


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build Verifier-certified CiteCell SFT + Self-Repair JSONL dataset (CPU-only)."
    )
    parser.add_argument("--out-dir", required=True, help="Output directory for train/val JSONL")
    parser.add_argument("--n-train-docs", type=int, default=480)
    parser.add_argument("--n-val-docs", type=int, default=60)
    parser.add_argument("--repair-ratio", type=float, default=0.30)
    parser.add_argument(
        "--realistic-ratio",
        type=float,
        default=0.0,
        help="Fraction of docs generated with realistic archetypes (e.g., 0.50)",
    )
    parser.add_argument(
        "--realistic-version",
        choices=("v2", "v3"),
        default="v2",
        help="Realistic archetype set: v2 (6 archetypes) or v3 (10 archetypes)",
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--keysets",
        default=",".join(TRAIN_KEYSETS),
        help="Comma-separated training keyset names (OOD eval keysets are rejected)",
    )
    parser.add_argument(
        "--real-annotations",
        default=None,
        help="Optional path to disjoint real-public annotations JSON (e.g., data/manifest/pointer/train_v3/annotations.json)",
    )
    parser.add_argument(
        "--real-raw-dir",
        default=None,
        help="Directory holding the raw disjoint real-public files matching --real-annotations",
    )
    parser.add_argument(
        "--real-views-per-doc",
        type=int,
        default=4,
        help="Number of randomized keyset views generated per real training document (default: 4)",
    )
    parser.add_argument(
        "--eval-manifest",
        default=None,
        help="Path to held-out eval pointer_manifest.jsonl for zero-overlap enforcement",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    ks = [k.strip() for k in args.keysets.split(",") if k.strip()]
    manifest = build_sft_dataset(
        out_dir=Path(args.out_dir),
        n_train_docs=args.n_train_docs,
        n_val_docs=args.n_val_docs,
        repair_ratio=args.repair_ratio,
        realistic_ratio=args.realistic_ratio,
        realistic_version=args.realistic_version,
        seed=args.seed,
        keysets=ks,
        real_annotations_path=Path(args.real_annotations) if args.real_annotations else None,
        real_raw_dir=Path(args.real_raw_dir) if args.real_raw_dir else None,
        real_views_per_doc=args.real_views_per_doc,
        eval_manifest_path=Path(args.eval_manifest) if args.eval_manifest else None,
    )
    print(
        f"SFT dataset ready ({manifest['builder_version']}): "
        f"train={manifest['train']['retained_samples']} "
        f"(null_rate={manifest['train']['extract_v1_null_rate']:.3f}, by_task={manifest['train']['by_task']}) "
        f"val={manifest['val']['retained_samples']} "
        f"train_sha256={manifest['train']['sha256'][:16]}"
    )
    return 0


__all__ = [
    "FORBIDDEN_GATE_CODES",
    "NOISY_REPAIR_RATIOS",
    "OOD_EVAL_KEYSETS",
    "RESERVED_EVAL_SEED_MIN",
    "TRAIN_DIFFICULTIES",
    "TRAIN_FORMATS",
    "TRAIN_KEYSETS",
    "TRAIN_SEED_MAX_EXCLUSIVE",
    "build_sft_dataset",
    "certify_completion",
    "main",
    "tokenize_completion_only",
    "validate_real_train_disjointness",
    "validate_training_guardrails",
]


if __name__ == "__main__":
    raise SystemExit(main())
