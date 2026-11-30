# CiteCell Verifier-Certified LoRA Training & Held-Out Benchmark Suite

This directory implements CiteCell's multi-domain supervised fine-tuning (`extract_v1` + `retry_v1`) and end-to-end pipeline evaluation suite designed to run on remote GPU VMs (such as Google Colab L4 / A100), while keeping dataset construction, completion-only token masking, and unit tests **100% pure-Python CPU-only** (`torch`, `transformers`, and `peft` are imported lazily inside GPU execution functions only).

---

## 1. Architecture & Train/Eval Isolation Guarantees

### Domain Split (Zero Schema Leakage)
* **Training KeySets** (`TRAIN_KEYSETS`, allowed in `build_sft_data.py`):
  * `configs/keysets/procurement_v1.json` (采购合同)
  * `configs/keysets/sales_order_v1.json` (销售供货订单)
  * `configs/keysets/service_sla_v1.json` (技术服务协议)
  * `configs/keysets/equipment_quote_v1.json` (设备采购报价单)
* **Strictly Held-Out OOD Evaluation KeySets** (`OOD_EVAL_KEYSETS`, rejected with `ValueError` if passed to `build_sft_data.py`):
  * `configs/keysets/bidding_award_v1.json` (中标成交通知书)
  * `configs/keysets/acceptance_settlement_v1.json` (项目验收结算单)

### Seed Split (Zero Document Overlap)
* **Training & Validation Seeds**: strictly in `[0, 100_000)` (`train` buckets in `[0, 80_000)`, `val` buckets in `[80_000, 100_000)`).
* **Held-Out Benchmark Seeds**: strictly `>= 200_000` (`RESERVED_EVAL_SEED_MIN = 200_000`):
  * `synth_id_hard`: `procurement_v1`, `hard.json`, `seed=200_001` (`docx`, `xlsx`, `pdf`)
  * `synth_ood_bidding`: `bidding_award_v1`, `hard.json`, `seed=200_002` (`docx`, `xlsx`, `pdf`)
  * `synth_ood_acceptance`: `acceptance_settlement_v1`, `hard.json`, `seed=200_003` (`docx`, `xlsx`, `pdf`)
  * `synth_long_cpu_lite`: `procurement_v1`, `long_hard.json`, `seed=200_004` (`docx`, `pdf`, `context_budget_tokens=3000` multi-window BM25 + `SimpleMerger`)

### Verifier-Certified SFT + Self-Repair (`extract_v1` & `retry_v1`)
1. **Arbitrary Key Count & Order**: For each generated document, `build_sft_data.py` samples a randomized subset and permutation of keys (`4..N` keys 60% of the time; full keyset in original/shuffled order 40% of the time) and alternates `table_style` (`cell_lines` 75% / `row_lines` 25%).
2. **Deterministic Verifier Gate**: Every `OracleBackend` target JSON is parsed with `parse_llm_output` and checked key-by-key with `CoreVerifier(include_hidden_cells=True)`. Any window with missing keys, schema issues, unlocated quotes, boundary cuts, negation conflicts, or unit mismatches is rejected (retention rate is asserted `>= 94%`; measured `98.06%` on train with CJK fonts installed).
3. **Verifier-Feedback Self-Repair (`retry_v1`)**: On `repair_ratio` (default `30%`) of windows, `NoisyOracleBackend` injects realistic citation, quote, value, missing-key, and malformed-JSON errors. Failed retryable records (`RETRYABLE_ISSUE_CODES`) are rendered through `PromptRendererV1.render_retry` (identical to `LLMCandidateProducer`) and paired with Verifier-certified `OracleBackend` repair completions.

### Qwen3 Prefix-Exact Completion-Only Masking (`training/masking.py`)
In Qwen3's Jinja `chat_template` with `enable_thinking=False`, calling `apply_chat_template` with `add_generation_prompt=True` appends `<|im_start|>assistant\n<think>\n\n</think>\n\n`, whereas formatting an assistant message with `add_generation_prompt=False` can format `<think>` tags differently across `transformers` versions.

To guarantee **100% bit-for-bit prefix identity** between training and `model.generate(...)` inference, `training/masking.py` constructs:
1. `prompt_ids = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True, enable_thinking=False)`
2. `comp_ids = tokenizer.encode(completion, add_special_tokens=False) + [im_end_id]`
3. `input_ids = prompt_ids + comp_ids`
4. `labels = [-100] * len(prompt_ids) + comp_ids`

---

## 2. Usage (Remote Colab GPU VM)

### Step 1: Install Dependencies on Colab GPU VM
```bash
sudo apt-get update -qq && sudo apt-get install -y -qq fonts-noto-cjk fontconfig && fc-cache -f
pip install -e ".[synth,dev]"
pip install "torch>=2.4" "transformers>=4.51" "peft>=0.14" "accelerate>=1.2" "bitsandbytes>=0.45"
```

### Step 2: Build Verifier-Certified SFT Dataset (CPU-Only, Deterministic)
```bash
python training/build_sft_data.py \
  --out-dir outputs/sft_data \
  --n-train-docs 480 \
  --n-val-docs 60 \
  --repair-ratio 0.30 \
  --seed 42
```
Outputs `train.jsonl`, `val.jsonl`, and `dataset_manifest.json` (with SHA-256 checksums and breakdowns by task, domain, format, and difficulty).

### Step 3: Fine-Tune LoRA Adapter on Colab GPU (with Auto-Resume)
```bash
python training/train_lora.py \
  --model Qwen/Qwen3-1.7B \
  --data-dir outputs/sft_data \
  --out-dir outputs/lora_qwen3_1_7b \
  --epochs 2.0 \
  --lr 2e-4 \
  --lora-r 16 \
  --lora-alpha 32 \
  --max-seq-length 4096 \
  --per-device-batch-size 2 \
  --grad-accum 8
```
* Automatically resumes from the latest valid `checkpoint-*` in `--out-dir` if preempted (`--resume-auto` is enabled by default).
* Pass `--qlora` to enable 4-bit NF4 `BitsAndBytesConfig` if VRAM-constrained; default is native `bfloat16` LoRA with SDPA and gradient checkpointing.
* Saves `<out-dir>/adapter/`, `<out-dir>/log_history.json`, and `<out-dir>/train_manifest.json`.

### Step 4: Run Held-Out End-to-End Pipeline Benchmark
Create a `models_spec.json` file:
```json
[
  {"label": "qwen3_1_7b_base", "base_model": "Qwen/Qwen3-1.7B", "adapter_path": null, "profile": "gpu-std"},
  {"label": "qwen3_1_7b_lora", "base_model": "Qwen/Qwen3-1.7B", "adapter_path": "outputs/lora_qwen3_1_7b/adapter", "profile": "gpu-std"},
  {"label": "qwen3_4b_base", "base_model": "Qwen/Qwen3-4B", "adapter_path": null, "profile": "gpu-std"},
  {"label": "qwen3_4b_lora", "base_model": "Qwen/Qwen3-4B", "adapter_path": "outputs/lora_qwen3_4b/adapter", "profile": "gpu-std"}
]
```
Run the benchmark across all held-out suites:
```bash
python training/run_benchmark.py \
  --models-spec models_spec.json \
  --out-dir outputs/benchmark \
  --docs-per-format 6
```
* Merges LoRA adapters (`merge_and_unload()`) for zero-overhead `bfloat16` inference and frees GPU VRAM between models (`gc.collect()` + `torch.cuda.empty_cache()`).
* Writes per-model/suite `manifest.json`, `results.json`, `eval.json`, `eval.md`, `first_pass_metrics.json`, plus consolidated `benchmark_summary.json` and `benchmark_summary.md`.

---

## 3. Measured Training & Benchmark Results
See [`docs/LORA_RESULTS.md`](../docs/LORA_RESULTS.md) for full provenance hashes, Colab GPU hardware/runtime records, and 5-model held-out evaluation tables (`Qwen3-1.7B`, `Qwen3-4B`, `Qwen3-8B` base vs CiteCell-LoRA).

---

## 4. Running Fast CPU Unit Tests Locally
```bash
.venv/bin/python -m pytest tests/training -p no:cacheprovider
```
