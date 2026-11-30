"""CPU unit tests for the multi-source real-world pointer benchmark & Synth-vs-Real gap runner."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

from citecell.models import DataSource, GoldDocument
from citecell.synth import generate
from citecell.synth.keysets import load_keyset, load_preset
from citecell.models import DocFormat, GenerationConfig
from scripts.download_real_benchmark import load_pointer_manifest, sync_and_verify
from training.run_benchmark import ModelBenchmarkSpec
from training.run_real_benchmark import (
    DEFAULT_POINTER_DIR,
    REAL_BENCHMARK_SUITES,
    RealSuiteSpec,
    run_real_benchmark,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_no_top_level_ml_or_agpl_imports() -> None:
    forbidden = {"torch", "transformers", "peft", "bitsandbytes", "trl", "fitz", "pymupdf"}
    for rel in ("training/run_real_benchmark.py", "scripts/download_real_benchmark.py"):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"Top-level {alias.name} in {rel}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, f"Top-level {node.module} in {rel}"


def test_pointer_manifest_and_gold_contracts() -> None:
    # Ensure NO binary raw documents were accidentally placed inside the git pointer directory
    for p in DEFAULT_POINTER_DIR.rglob("*"):
        if p.is_file():
            assert p.suffix in (".json", ".jsonl", ".md"), f"Forbidden raw file in repo: {p.name}"

    rows = load_pointer_manifest(DEFAULT_POINTER_DIR / "pointer_manifest.jsonl")
    assert len(rows) == 37
    formats = {r["format"] for r in rows}
    assert formats == {"pdf", "docx", "xlsx"}
    domains = {r["domain"] for r in rows}
    assert len(domains) >= 10

    sha_by_id = {r["doc_id"]: r["sha256"] for r in rows}
    total_records = 0
    for suite in REAL_BENCHMARK_SUITES:
        ks = load_keyset(suite.keyset_name)
        ks_keys = {k.key for k in ks.keys}
        raw_golds = json.loads((DEFAULT_POINTER_DIR / suite.gold_filename).read_text(encoding="utf-8"))
        golds = [GoldDocument.model_validate(item) for item in raw_golds]
        assert len(golds) >= 15
        for g in golds:
            assert g.source == DataSource.POINTER
            assert g.url and g.url.startswith(("http://", "https://"))
            assert sha_by_id[g.doc_id] == g.doc_sha256
            assert {r.key for r in g.records} == ks_keys
            total_records += len(g.records)
    assert total_records == 37 * 9


def test_download_verifier_rejects_in_repo_raw_dir(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="outside the git repository"):
        sync_and_verify(raw_dir=REPO_ROOT / "outputs" / "forbidden_raw", verify_only=True)

    # Verify offline missing-file reporting in an external temp dir
    mini_manifest = tmp_path / "m.jsonl"
    mini_manifest.write_text(
        json.dumps(
            {
                "doc_id": "0123456789abcdef",
                "sha256": "0123456789abcdef" * 4,
                "format": "pdf",
                "url": "https://example.org/test.pdf",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rep = sync_and_verify(raw_dir=tmp_path / "raw", manifest_path=mini_manifest, verify_only=True)
    assert rep["verified"] == 0
    assert len(rep["missing_or_failed"]) == 1


def test_run_real_benchmark_offline_e2e_and_gap_table(tmp_path: Path) -> None:
    # Build tiny offline pointer-formatted fixture across DOCX, XLSX, and PDF
    raw_dir = tmp_path / "raw_docs"
    raw_dir.mkdir()
    ptr_dir = tmp_path / "pointer_meta"
    ptr_dir.mkdir()

    ks_proc = load_keyset("procurement_v1")
    samples = generate(
        GenerationConfig(
            seed=250_001,
            n_docs=3,
            formats=[DocFormat.DOCX, DocFormat.XLSX, DocFormat.PDF],
            domain="procurement_v1",
            keyset=ks_proc,
            difficulty=load_preset("medium"),
        ),
        tmp_path / "gen_tmp",
    )
    pointer_golds: list[dict] = []
    for s in samples:
        src_file = tmp_path / "gen_tmp" / s.relative_path
        ext = src_file.suffix.lstrip(".")
        sha = hashlib.sha256(src_file.read_bytes()).hexdigest()
        (raw_dir / f"{sha[:16]}.{ext}").write_bytes(src_file.read_bytes())
        pg = s.gold.model_copy(
            update={
                "source": DataSource.POINTER,
                "url": f"https://example.org/{sha[:16]}.{ext}",
                "license_note": "unit-test fixture",
                "generator": None,
            }
        )
        # Add a source tag so source-slice rendering is exercised
        tagged_recs = [r.model_copy(update={"tags": [*r.tags, "source=gov"]}) for r in pg.records]
        pg = pg.model_copy(update={"records": tagged_recs})
        pointer_golds.append(pg.model_dump(mode="json"))

    (ptr_dir / "proc_gold.json").write_text(json.dumps(pointer_golds), encoding="utf-8")

    # Mock synthetic summary for Synth-vs-Real gap table check
    synth_summary_path = tmp_path / "synth_summary.json"
    synth_summary_path.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "label": "oracle_test",
                        "suites": {
                            "synth_id_hard": {
                                "metrics": {
                                    "value_f1": {"numerator": 20, "denominator": 20, "value": 1.0},
                                    "localization_accuracy": {"numerator": 10, "denominator": 10, "value": 1.0},
                                    "silent_error_rate": {"numerator": 0, "denominator": 10, "value": 0.0},
                                    "hallucination_rate_absent": {"numerator": 0, "denominator": 5, "value": 0.0},
                                    "needs_review_ratio": {"numerator": 0, "denominator": 20, "value": 0.0},
                                }
                            }
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "bench_out"
    summary = run_real_benchmark(
        model_specs=[
            ModelBenchmarkSpec(label="oracle_test", base_model="oracle", profile="cpu-lite"),
            ModelBenchmarkSpec(label="noisy_test", base_model="noisy_oracle", profile="cpu-lite"),
        ],
        raw_dir=raw_dir,
        out_dir=out_dir,
        pointer_dir=ptr_dir,
        synth_summary_path=synth_summary_path,
        suites=(
            RealSuiteSpec(
                name="real_procurement",
                keyset_name="procurement_v1",
                gold_filename="proc_gold.json",
                paired_synth_suite="synth_id_hard",
            ),
        ),
    )

    assert len(summary["models"]) == 2
    oracle_m = summary["models"][0]["suites"]["real_procurement"]["metrics"]
    assert oracle_m["silent_error_rate"]["value"] == 0.0
    assert len(summary["synth_real_gap"]) == 1
    md = (out_dir / "real_benchmark_summary.md").read_text(encoding="utf-8")
    assert "Synthetic-vs-Real Gap Table" in md
    assert "oracle_test" in md
