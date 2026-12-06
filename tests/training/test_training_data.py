"""Fast CPU-only unit tests for CiteCell multi-domain KeySets, SFT builder, masking, and benchmark."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from citecell.backends import OracleBackend  # noqa: E402
from citecell.eval import CiteCellEvaluator, dataset_sha256  # noqa: E402
from citecell.extract.pipeline import build_pipeline  # noqa: E402
from citecell.interfaces import ExtractionBackend  # noqa: E402
from citecell.models import (  # noqa: E402
    DocFormat,
    GenerationConfig,
    IssueCode,
    KeySpec,
    RunConfig,
    Status,
    ValueType,
)
from citecell.parsing import build_default_registry  # noqa: E402
from citecell.prompting import DefaultContextPlanner, render_document_lines  # noqa: E402
from citecell.prompting.tokens import HeuristicTokenCounter  # noqa: E402
from citecell.synth import generate  # noqa: E402
from citecell.synth.keysets import load_keyset, load_preset  # noqa: E402
from citecell.verify import Verifier as CoreVerifier  # noqa: E402
from training.build_sft_data import (  # noqa: E402
    OOD_EVAL_KEYSETS,
    RESERVED_EVAL_SEED_MIN,
    TRAIN_KEYSETS,
    build_sft_dataset,
    certify_completion,
    validate_real_train_disjointness,
)
from training.masking import (  # noqa: E402
    IGNORE_INDEX,
    IM_END_TOKEN,
    encode_sft_example,
    resolve_stop_token_ids,
    tokenize_completion_only,
)
from training.run_benchmark import (  # noqa: E402
    BENCHMARK_SUITES,
    ModelBenchmarkSpec,
    parse_models_spec,
    run_benchmark,
)
from training.train_lora import (  # noqa: E402
    collate_sft_batch_lists,
    find_latest_valid_checkpoint,
)

ALL_SIX_KEYSETS = (
    "procurement_v1",
    "sales_order_v1",
    "service_sla_v1",
    "equipment_quote_v1",
    "bidding_award_v1",
    "acceptance_settlement_v1",
)

BANNED_TOPLEVEL_ML_MODULES = frozenset(
    {"torch", "transformers", "peft", "bitsandbytes", "accelerate", "fitz", "pymupdf"}
)


def _toplevel_imports(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return found


def test_training_modules_have_zero_eager_ml_imports() -> None:
    """Ensure `training/*.py` never import torch/transformers/peft at module top level."""
    import training.eval_hf_backend  # noqa: F401

    training_dir = REPO_ROOT / "training"
    py_files = sorted(training_dir.glob("*.py"))
    assert len(py_files) >= 5
    for py_file in py_files:
        top = _toplevel_imports(py_file)
        bad = top & BANNED_TOPLEVEL_ML_MODULES
        assert not bad, f"{py_file.name} has forbidden top-level ML import(s): {sorted(bad)}"

    loaded_banned = {m.split(".")[0] for m in sys.modules} & BANNED_TOPLEVEL_ML_MODULES
    assert not loaded_banned, f"ML modules were eagerly imported: {sorted(loaded_banned)}"


def test_m1_synth_medium_backward_determinism(tmp_path: Path) -> None:
    """Verify `sampler.py` entity suffix rule preserves exact `m1_synth_medium` SHA-256."""
    cfg = GenerationConfig(
        seed=1,
        n_docs=15,
        formats=[DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF],
        keyset=load_keyset("procurement_v1"),
        difficulty=load_preset("medium"),
    )
    golds = [s.gold for s in generate(cfg, tmp_path / "m1_medium")]
    assert (
        dataset_sha256(golds)
        == "050c3b18440c9701c25e60a27de8d1e88ec9c746d6f0cd0410d7c4ae61a1dbc4"
    )


@pytest.mark.parametrize("keyset_name", ALL_SIX_KEYSETS)
def test_all_six_keysets_schema_and_end_to_end_oracle(
    keyset_name: str, tmp_path: Path
) -> None:
    """Verify each of the 6 KeySets covers all value types, obeys boolean rules, and passes Oracle E2E."""
    import asyncio

    ks = load_keyset(keyset_name)
    assert len(ks.keys) == 9

    by_type: dict[ValueType, list[KeySpec]] = {}
    for spec in ks.keys:
        by_type.setdefault(spec.value_type, []).append(spec)

    assert len(by_type[ValueType.TEXT]) == 3
    entity_keys = [
        k for k in by_type[ValueType.TEXT] if k.key.endswith(("方", "人", "单位", "商"))
    ]
    id_keys = [
        k for k in by_type[ValueType.TEXT] if not k.key.endswith(("方", "人", "单位", "商"))
    ]
    assert len(entity_keys) == 2, f"{keyset_name} expected 2 entity keys, got {entity_keys}"
    assert len(id_keys) == 1, f"{keyset_name} expected 1 ID key, got {id_keys}"
    assert len(by_type[ValueType.MONEY]) == 1
    assert len(by_type[ValueType.DATE]) == 1
    assert len(by_type[ValueType.PERCENT]) == 1
    assert len(by_type[ValueType.NUMBER]) == 1
    assert by_type[ValueType.NUMBER][0].unit in ("月", "天")
    assert len(by_type[ValueType.ENUM]) == 1
    assert len(by_type[ValueType.ENUM][0].enum_options or []) >= 4
    assert len(by_type[ValueType.BOOLEAN]) == 1

    bool_spec = by_type[ValueType.BOOLEAN][0]
    opts = {o.value: o.aliases for o in (bool_spec.enum_options or [])}
    assert set(opts.keys()) == {"true", "false"}
    assert opts["true"] and opts["false"]
    true_set, false_set = set(opts["true"]), set(opts["false"])
    assert not (true_set & false_set)
    all_bool_aliases = true_set | false_set
    assert bool_spec.key not in all_bool_aliases
    for key_alias in bool_spec.aliases:
        assert key_alias not in all_bool_aliases

    # Generate DOCX, XLSX, and PDF documents and verify Oracle E2E grounding + localization
    out = tmp_path / keyset_name
    cfg = GenerationConfig(
        seed=301,
        n_docs=3,
        formats=[DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF],
        domain=keyset_name,
        keyset=ks,
        difficulty=load_preset("hard"),
    )
    golds = [s.gold for s in generate(cfg, out)]
    paths = sorted(out.glob("doc_*"))
    assert [p.suffix for p in paths] == [".docx", ".xlsx", ".pdf"]

    reg = build_default_registry()
    parsed = [reg.for_path(p).parse(p) for p in paths]
    oracle = OracleBackend(golds, parsed)
    rcfg = RunConfig(backend=oracle.info())
    result = asyncio.run(build_pipeline(oracle, rcfg).run(paths, ks, rcfg, run_id=f"t-{keyset_name[:12]}"))

    gold_by_sha = {g.doc_sha256: g for g in golds}
    for dr in result.documents:
        g = gold_by_sha[dr.info.sha256]
        gmap = {r.key: r for r in g.records}
        for rec in dr.records:
            gr = gmap[rec.key]
            if gr.expected == "absent":
                assert rec.status == Status.NOT_FOUND
            elif "surface=bare_money_plain" in gr.tags:
                assert rec.status == Status.NEEDS_REVIEW
                assert any(i.code == IssueCode.VALUE_UNPARSEABLE for i in rec.issues)
            else:
                assert rec.status == Status.GROUNDED, (
                    f"{keyset_name} {g.format.value} {rec.key}: {rec.status} "
                    f"{[i.code.value for i in rec.issues]}"
                )

    rep = CiteCellEvaluator(ks, dataset_id=f"synthetic:{keyset_name}").evaluate(
        result, golds, parsed={p.info.doc_id: p for p in parsed}
    )
    metrics = {m.name: m for m in rep.slices[0].metrics}
    assert metrics["localization_accuracy"].numerator == metrics["localization_accuracy"].denominator
    assert metrics["silent_error_rate"].numerator == 0


def test_long_hard_preset_exceeds_cpu_lite_budget_and_triggers_multi_window(
    tmp_path: Path,
) -> None:
    """Verify `long_hard.json` produces > 2,500 tokens and >= 2 windows at budget=3,000 on DOCX/PDF."""
    ks = load_keyset("procurement_v1")
    long_diff = load_preset("long_hard")
    cfg = GenerationConfig(
        seed=200_004,
        n_docs=4,
        formats=[DocFormat.DOCX, DocFormat.PDF, DocFormat.XLSX],
        keyset=ks,
        difficulty=long_diff,
    )
    list(generate(cfg, tmp_path / "long_hard"))
    reg = build_default_registry()
    planner = DefaultContextPlanner()
    counter = HeuristicTokenCounter()

    checked_docx_pdf = 0
    for p in sorted((tmp_path / "long_hard").glob("doc_*")):
        doc = reg.for_path(p).parse(p)
        assert len(doc.blocks) > 0
        if p.suffix in (".docx", ".pdf"):
            checked_docx_pdf += 1
            est_tokens = counter.count(
                "\n".join(render_document_lines(doc, doc.blocks, "cell_lines"))
            )
            assert est_tokens > 2500, f"{p.name} estimated tokens {est_tokens} <= 2500"
            assert est_tokens > 3000, f"{p.name} estimated tokens {est_tokens} <= 3000"
            windows = planner.plan(doc, ks.keys, budget_tokens=3000)
            assert len(windows) >= 2, f"{p.name} expected >= 2 windows at budget 3000, got {len(windows)}"
    assert checked_docx_pdf >= 3


def test_sft_builder_rejects_ood_keysets_and_reserved_eval_seeds(tmp_path: Path) -> None:
    """Verify OOD keysets and seeds >= 100,000 / >= RESERVED_EVAL_SEED_MIN raise ValueError."""
    assert set(TRAIN_KEYSETS).isdisjoint(OOD_EVAL_KEYSETS)
    assert RESERVED_EVAL_SEED_MIN == 200_000

    for ood_ks in sorted(OOD_EVAL_KEYSETS):
        with pytest.raises(ValueError, match="OOD"):
            build_sft_dataset(
                out_dir=tmp_path / "bad_ood",
                n_train_docs=4,
                n_val_docs=2,
                seed=42,
                keysets=("procurement_v1", ood_ks),
            )

    for bad_seed in (-1, 100_000, RESERVED_EVAL_SEED_MIN, 200_001):
        with pytest.raises(ValueError, match="seed"):
            build_sft_dataset(
                out_dir=tmp_path / "bad_seed",
                n_train_docs=4,
                n_val_docs=2,
                seed=bad_seed,
            )


def test_sft_builder_generates_certified_extract_and_retry_samples(tmp_path: Path) -> None:
    """Run `build_sft_data.py` on n_train_docs=12, n_val_docs=6 and re-verify 100% of samples."""
    out_a = tmp_path / "sft_a"
    out_b = tmp_path / "sft_b"
    manifest_a = build_sft_dataset(
        out_dir=out_a,
        n_train_docs=12,
        n_val_docs=6,
        repair_ratio=0.30,
        seed=42,
    )
    manifest_b = build_sft_dataset(
        out_dir=out_b,
        n_train_docs=12,
        n_val_docs=6,
        repair_ratio=0.30,
        seed=42,
    )
    assert manifest_a == manifest_b
    assert manifest_a["max_used_doc_seed"] < 100_000 < RESERVED_EVAL_SEED_MIN
    assert manifest_a["train"]["dropped_samples"] == 0
    assert manifest_a["val"]["dropped_samples"] == 0

    train_rows = [
        json.loads(line)
        for line in (out_a / "train.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    val_rows = [
        json.loads(line)
        for line in (out_a / "val.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(train_rows) == manifest_a["train"]["retained_samples"]
    assert len(val_rows) == manifest_a["val"]["retained_samples"]

    train_tasks = {r["task"] for r in train_rows}
    assert train_tasks == {"extract_v1", "retry_v1"}
    assert manifest_a["train"]["by_task"]["extract_v1"] >= 12
    assert manifest_a["train"]["by_task"]["retry_v1"] >= 2

    # Verify every emitted JSONL record has valid structure, zero OOD domain, and varied key counts
    field_counts: set[int] = set()
    keyset_specs = {name: {k.key: k for k in load_keyset(name).keys} for name in TRAIN_KEYSETS}
    for row in train_rows + val_rows:
        assert row["domain"] in TRAIN_KEYSETS
        assert row["domain"] not in OOD_EVAL_KEYSETS
        assert row["format"] in ("docx", "xlsx", "pdf")
        assert row["difficulty"] in ("easy", "medium", "hard", "long_hard")
        assert [m["role"] for m in row["messages"]] == ["system", "user"]
        comp_obj = json.loads(row["completion"])
        assert "fields" in comp_obj and len(comp_obj["fields"]) >= 1
        if row["task"] == "extract_v1":
            field_counts.add(len(comp_obj["fields"]))
        for f in comp_obj["fields"]:
            assert f["key"] in keyset_specs[row["domain"]]
            if f["value"] is None:
                assert f["evidence"] == []
            else:
                assert len(f["evidence"]) >= 1
                for ev in f["evidence"]:
                    # User prompt renders `[block_id ...]` lines; verify referenced block_id appears in prompt
                    assert f"[{ev['block_id']}" in row["messages"][1]["content"]

    assert len(field_counts) >= 2, "Expected randomized key subset sizes across training samples"


def test_sft_v2_realistic_augmentation_guardrails_and_certification(tmp_path: Path) -> None:
    """Verify `realistic_ratio=0.50` builds deterministic, Verifier-certified v2 samples with zero OOD leakage."""
    out_a = tmp_path / "sft_v2_a"
    out_b = tmp_path / "sft_v2_b"
    manifest_a = build_sft_dataset(
        out_dir=out_a,
        n_train_docs=24,
        n_val_docs=16,
        repair_ratio=0.30,
        realistic_ratio=0.45,
        seed=103,
    )
    manifest_b = build_sft_dataset(
        out_dir=out_b,
        n_train_docs=24,
        n_val_docs=16,
        repair_ratio=0.30,
        realistic_ratio=0.45,
        seed=103,
    )
    assert manifest_a == manifest_b
    assert manifest_a["builder_version"] == "sft-builder-v2"
    assert manifest_a["max_used_doc_seed"] < 100_000 < RESERVED_EVAL_SEED_MIN
    assert manifest_a["train"]["retention_rate"] >= 0.94
    assert manifest_a["val"]["retention_rate"] >= 0.94

    by_arch = manifest_a["train"]["by_archetype"]
    assert by_arch.get("classic", 0) > 0
    assert by_arch.get("pre_execution_negative", 0) > 0
    assert by_arch.get("listed_disclosure", 0) > 0
    assert by_arch.get("hkex_traditional", 0) > 0

    rows = [
        json.loads(line)
        for line in (out_a / "train.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for row in rows:
        assert row["domain"] in TRAIN_KEYSETS
        assert row["domain"] not in OOD_EVAL_KEYSETS
        comp_obj = json.loads(row["completion"])
        assert "fields" in comp_obj and len(comp_obj["fields"]) >= 1


def test_sft_v3_archetypes_and_real_disjointness_guardrail(tmp_path: Path) -> None:
    """Verify v3 10-archetype builder & strict zero-overlap guardrail against held-out eval manifest."""
    import hashlib

    out_v3 = tmp_path / "sft_v3"
    manifest = build_sft_dataset(
        out_dir=out_v3,
        n_train_docs=36,
        n_val_docs=16,
        repair_ratio=0.30,
        realistic_ratio=0.67,
        realistic_version="v3",
        seed=104,
    )
    assert manifest["builder_version"] == "sft-builder-v3"
    assert manifest["realistic_version"] == "v3"
    assert manifest["max_used_doc_seed"] < 100_000 < RESERVED_EVAL_SEED_MIN
    assert manifest["train"]["retention_rate"] >= 0.94
    assert 0.0 <= manifest["train"]["extract_v1_null_rate"] <= 1.0

    by_arch = manifest["train"]["by_archetype"]
    for req_arch in (
        "hkex_glossary_explicit_rhs",
        "issuer_is_seller_buyer_absent",
        "checkbox_and_dense_table",
        "amendment_and_ocr_noise",
    ):
        assert by_arch.get(req_arch, 0) > 0, f"Expected v3 archetype {req_arch} in train"

    # Guardrail test: overlapping SHA-256 with held-out eval manifest MUST raise ValueError
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    sample_bytes = b"dummy-eval-file"
    sample_sha = hashlib.sha256(sample_bytes).hexdigest()
    (raw_dir / "0123456789abcdef.pdf").write_bytes(sample_bytes)

    eval_manifest = tmp_path / "eval_manifest.jsonl"
    eval_manifest.write_text(
        json.dumps({"doc_id": "0123456789abcdef", "sha256": sample_sha, "url": "https://example.org/a.pdf"}) + "\n",
        encoding="utf-8",
    )
    bad_ann = tmp_path / "bad_ann.json"
    bad_ann.write_text(
        json.dumps({
            "documents": [{
                "doc_id": "0123456789abcdef",
                "sha256": sample_sha,
                "format": "pdf",
                "keyset_name": "procurement_v1",
                "split": "train",
                "fields": {},
            }]
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="overlaps with held-out eval manifest"):
        validate_real_train_disjointness(
            real_annotations_path=bad_ann,
            real_raw_dir=raw_dir,
            eval_manifest_path=eval_manifest,
            allowed_keysets=TRAIN_KEYSETS,
        )

    # Guardrail test: OOD keyset in real annotations MUST raise ValueError
    bad_ood_ann = tmp_path / "bad_ood_ann.json"
    bad_ood_ann.write_text(
        json.dumps({
            "documents": [{
                "doc_id": "0123456789abcdef",
                "sha256": "a" * 64,
                "format": "pdf",
                "keyset_name": "bidding_award_v1",
                "split": "train",
                "fields": {},
            }]
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="forbidden OOD eval keyset"):
        validate_real_train_disjointness(
            real_annotations_path=bad_ood_ann,
            real_raw_dir=raw_dir,
            eval_manifest_path=eval_manifest,
            allowed_keysets=TRAIN_KEYSETS,
        )


def test_certify_completion_rejects_hallucinations(tmp_path: Path) -> None:
    """Directly verify `certify_completion` catches hallucinated quotes/values while passing Oracle."""
    ks = load_keyset("sales_order_v1")
    cfg = GenerationConfig(
        seed=77,
        n_docs=1,
        formats=[DocFormat.DOCX],
        keyset=ks,
        difficulty=load_preset("easy"),
    )
    syn = next(generate(cfg, tmp_path / "gate_check"))
    doc_path = tmp_path / "gate_check" / syn.relative_path
    doc = build_default_registry().for_path(doc_path).parse(doc_path)
    verifier = CoreVerifier(include_hidden_cells=True)

    # Corrupt completion with non-existent quote -> must be rejected by gate
    bad_completion = json.dumps(
        {
            "fields": [
                {
                    "key": spec.key,
                    "evidence": [{"block_id": doc.blocks[0].block_id, "quote": "不存在的编造引文999"}],
                    "value": "999",
                }
                for spec in ks.keys
            ]
        },
        ensure_ascii=False,
    )
    ok, _, reason = certify_completion(bad_completion, doc, ks.keys, verifier)
    assert not ok
    assert reason is not None and "forbidden_code" in reason


class _MockQwen3Tokenizer:
    """Pure-Python mock replicating Qwen3's `<think>\\n\\n</think>\\n\\n` generation-prompt divergence."""

    eos_token_id = 151643
    unk_token_id = 0
    pad_token_id = 151643
    IM_END_ID = 151645

    def convert_tokens_to_ids(self, token: str) -> int:
        if token == IM_END_TOKEN:
            return self.IM_END_ID
        return self.unk_token_id

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        del add_special_tokens
        return [200 + b for b in text.encode("utf-8")]

    def apply_chat_template(
        self,
        messages: list[dict[str, str]],
        *,
        tokenize: bool = True,
        add_generation_prompt: bool = False,
        enable_thinking: bool = True,
    ) -> list[int]:
        assert tokenize is True
        ids: list[int] = []
        for m in messages:
            # Deliberately omit `<think>` on historical assistant turns to mirror Qwen3 Jinja gotcha!
            ids.extend([10, *self.encode(f"{m['role']}:{m['content']}"), self.IM_END_ID])
        if add_generation_prompt:
            think_stub = [9001, 9002] if not enable_thinking else [9001]
            ids.extend([10, *self.encode("assistant:"), *think_stub])
        return ids


def test_masking_builds_bit_exact_qwen3_prefix_and_rejects_overlength() -> None:
    tok = _MockQwen3Tokenizer()
    primary_eos, stop_ids = resolve_stop_token_ids(tok)
    assert primary_eos == _MockQwen3Tokenizer.IM_END_ID
    assert stop_ids == [_MockQwen3Tokenizer.IM_END_ID, _MockQwen3Tokenizer.eos_token_id]

    messages = [
        {"role": "system", "content": "你是抽取助手"},
        {"role": "user", "content": "[para1] 订单编号为HT-2025-0001。"},
    ]
    completion = '{"fields":[{"key":"订单编号","evidence":[{"block_id":"para1","quote":"HT-2025-0001"}],"value":"HT-2025-0001"}]}'

    expected_prompt = tok.apply_chat_template(
        messages, tokenize=True, add_generation_prompt=True, enable_thinking=False
    )
    expected_comp = tok.encode(completion, add_special_tokens=False) + [primary_eos]

    feat = encode_sft_example(tok, messages, completion, max_seq_length=4096)
    assert feat is not None
    assert feat["input_ids"] == expected_prompt + expected_comp
    assert feat["input_ids"][: len(expected_prompt)] == expected_prompt
    assert feat["input_ids"][-1] == _MockQwen3Tokenizer.IM_END_ID
    assert feat["labels"][: len(expected_prompt)] == [IGNORE_INDEX] * len(expected_prompt)
    assert feat["labels"][len(expected_prompt) :] == expected_comp
    assert feat["attention_mask"] == [1] * len(feat["input_ids"])

    # Overlength sequence returns None
    assert (
        encode_sft_example(
            tok,
            messages,
            completion,
            max_seq_length=len(feat["input_ids"]) - 1,
        )
        is None
    )
    # Empty completion returns None
    assert encode_sft_example(tok, messages, "", max_seq_length=4096) is None
    assert tokenize_completion_only([1, 2, 3], [1, 2, 3], max_seq_length=16) is None

    # Prefix mismatch raises ValueError immediately
    with pytest.raises(ValueError, match="prefix mismatch"):
        tokenize_completion_only([1, 2, 99], [1, 2, 3, 4, 5], max_seq_length=16)


def test_trainer_checkpoint_discovery_and_batch_collation(tmp_path: Path) -> None:
    assert find_latest_valid_checkpoint(tmp_path / "nonexistent") is None
    ckpt_dir = tmp_path / "lora_out"
    (ckpt_dir / "checkpoint-40").mkdir(parents=True)
    (ckpt_dir / "checkpoint-40" / "trainer_state.json").write_text(
        json.dumps({"global_step": 40}), encoding="utf-8"
    )
    # Incomplete checkpoint without trainer_state.json must be ignored!
    (ckpt_dir / "checkpoint-120").mkdir(parents=True)
    (ckpt_dir / "checkpoint-80").mkdir(parents=True)
    (ckpt_dir / "checkpoint-80" / "trainer_state.json").write_text(
        json.dumps({"global_step": 80}), encoding="utf-8"
    )
    latest = find_latest_valid_checkpoint(ckpt_dir)
    assert latest is not None and latest.name == "checkpoint-80"

    f1 = tokenize_completion_only([10, 11], [10, 11, 21, 22, 23], max_seq_length=32)
    f2 = tokenize_completion_only([10, 11, 12], [10, 11, 12, 31], max_seq_length=32)
    assert f1 is not None and f2 is not None
    batch = collate_sft_batch_lists([f1, f2], pad_token_id=0, pad_to_multiple_of=8)
    assert len(batch["input_ids"][0]) == 8
    assert batch["input_ids"][0] == [10, 11, 21, 22, 23, 0, 0, 0]
    assert batch["attention_mask"][0] == [1, 1, 1, 1, 1, 0, 0, 0]
    assert batch["labels"][0] == [IGNORE_INDEX, IGNORE_INDEX, 21, 22, 23, IGNORE_INDEX, IGNORE_INDEX, IGNORE_INDEX]


def test_benchmark_runner_and_hf_backend_contract_on_cpu(tmp_path: Path) -> None:
    """Verify `TransformersExtractionBackend` satisfies `ExtractionBackend` and `run_benchmark` works on CPU."""
    from training.eval_hf_backend import TransformersExtractionBackend

    class _DummyModel:
        pass

    dummy_backend = TransformersExtractionBackend(
        base_model="Qwen/Qwen3-1.7B",
        adapter_path=tmp_path / "adapter",
        _prebuilt=(_DummyModel(), _MockQwen3Tokenizer(), "cpu"),
    )
    assert isinstance(dummy_backend, ExtractionBackend)
    info = dummy_backend.info()
    assert str(tmp_path) not in info.model_dump_json()
    dummy_backend.close()

    # Exercise full benchmark suite runner with oracle + noisy_oracle (zero GPU required)
    spec_json = json.dumps(
        [
            {"label": "oracle_ref", "base_model": "oracle", "profile": "gpu-std"},
            {"label": "noisy_retry", "base_model": "noisy_oracle", "profile": "gpu-std", "max_semantic_retries": 2},
        ]
    )
    parsed_specs: list[ModelBenchmarkSpec] = parse_models_spec(spec_json)
    assert [s.label for s in parsed_specs] == ["oracle_ref", "noisy_retry"]
    assert all(s.seed >= RESERVED_EVAL_SEED_MIN for s in BENCHMARK_SUITES)

    bench_out = tmp_path / "bench"
    summary: dict[str, Any] = run_benchmark(
        model_specs=parsed_specs,
        out_dir=bench_out,
        docs_per_format=1,
    )
    assert (bench_out / "benchmark_summary.json").is_file()
    assert (bench_out / "benchmark_summary.md").is_file()

    by_label = {m["label"]: m for m in summary["models"]}
    for label in ("oracle_ref", "noisy_retry"):
        suites = by_label[label]["suites"]
        assert {
            "synth_id_hard",
            "synth_ood_bidding",
            "synth_ood_acceptance",
            "synth_ood_hard",
            "synth_long_cpu_lite",
        } <= set(suites.keys())

    # On noisy_oracle with max_semantic_retries=2, semantic retry recovers errors so final F1 >= first-pass F1
    noisy_id = by_label["noisy_retry"]["suites"]["synth_id_hard"]
    assert noisy_id["metrics"]["value_f1"]["value"] >= noisy_id["first_pass"]["first_pass_value_f1"]["value"]


def test_disable_incompatible_torchao_patches_peft_dispatch() -> None:
    """Verify Colab's preinstalled incompatible `torchao` (<0.16) is cleanly neutralized."""
    from types import SimpleNamespace
    from training.eval_hf_backend import disable_incompatible_torchao

    def _raising_torchao() -> bool:
        raise ImportError("Found an incompatible version of torchao. Found version 0.10.0")

    fake_utils = SimpleNamespace(is_torchao_available=_raising_torchao)
    fake_lora_ao = SimpleNamespace(is_torchao_available=_raising_torchao)
    modules = {
        "peft.import_utils": fake_utils,
        "peft.tuners.lora.torchao": fake_lora_ao,
    }

    assert disable_incompatible_torchao(_import_module=lambda name: modules[name]) is True
    assert fake_utils.is_torchao_available() is False
    assert fake_lora_ao.is_torchao_available() is False
    # Idempotent on subsequent calls
    assert disable_incompatible_torchao(_import_module=lambda name: modules[name]) is False

