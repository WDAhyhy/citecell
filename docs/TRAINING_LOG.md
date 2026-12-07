# CiteCell 训练留痕账本（Training Provenance & Experiment Registry）

> 本文件作为 CiteCell LoRA 微调实验的永久性训练留痕台账，记录每一版迭代（`v1` → `v2.1` → `v3`）的代码提交 SHA、数据构建器与零泄漏校验哈希、训练超参数、算力与耗时、Loss 收敛轨迹、落盘权重 SHA-256 校验和及独立基准成绩。
>
> **合规与隔离红线（ADR-014 / ADR-017 / ADR-018）**：
> - 真实评测集（`multisource_real_v1`，37 份 / 333 条）与合成隔离集（`seed >= 200,000`）严格分列报告；
> - 域外 OOD 键集（`bidding_award_v1`、`acceptance_settlement_v1`）100% 排除在所有训练/验证数据之外；
> - 原始第三方文档与模型权重均存放在 Git 仓库之外或 `.gitignore` 忽略目录中，仓库仅跟踪指针清单、标注元信息与文本留痕台账。

---

## 1. 训练版本总览台账（v1 → v2.1 → v3）

| 版本 | 模型 | Git Commit | 数据构建器 | 训练/验证样本 (超长丢弃) | 空值率 (`extract_v1`) | GPU / 精度 | `max_seq_len` | Steps / Epochs | Peak VRAM | 耗时 | `final_train_loss` | `best_eval_loss` | 真实多源 F1 (37份) | 合成 ID / OOD / Long F1 |
|---|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **v1** | `Qwen3-1.7B` | `33b103fa8d9c` | `sft-builder-v1` | 505 / 73 (0) | ~12% | T4 / QLoRA | 4096 | 64 / 2.0 | 3,815 MB | 2,829s | `0.00407` | `0.01057` | `57.8%` | 97.6% / 96.1% / 90.7% |
| **v1** | `Qwen3-4B` | `33b103fa8d9c` | `sft-builder-v1` | 505 / 73 (0) | ~12% | T4 / QLoRA | 4096 | 64 / 2.0 | 6,287 MB | 6,503s | `0.00307` | `0.00657` | `66.1%` | 99.6% / 98.8% / 95.2% |
| **v2.1** | `Qwen3-1.7B` | `f98a85049860` | `sft-builder-v2` | 795 / 96 (0) | 20.5% | L4 / `bf16` | 4096 | 100 / 2.0 | 8,888 MB | 2,922s | `0.05158` | `0.04708` | `69.6%` | 98.0% / 96.9% / 91.7% |
| **v2.1** | `Qwen3-4B` | `f98a85049860` | `sft-builder-v2` | 795 / 96 (0) | 20.5% | L4 / `bf16` | 4096 | 100 / 2.0 | 12,233 MB | 5,119s | `0.04112` | `0.03985` | `76.4%` | 97.6% / 97.7% / 93.9% |
| **v3** | `Qwen3-1.7B` | `54627f6bfed0` | `sft-builder-v3` | 911 / 110 (8) | 25.3% | T4 / QLoRA | **6144** | 114 / 2.0 | 5,067 MB | 6,998s | `0.04476` | `0.05249` | **`74.1%`** | **98.8%** / **96.9%** / **91.1%** |
| **v3** | `Qwen3-4B` | `54627f6bfed0` | `sft-builder-v3` | 911 / 110 (8) | 25.3% | T4 / QLoRA | **6144** | 114 / 2.0 | 8,191 MB | 16,297s | `0.03660` | `0.04308` | **`83.1%`** | **99.6%** / **98.8%** / **95.2%** |

> **注（中间诊断版 `v2.0` 留痕）**：在 `v2.1` 之前曾进行过一次中间校准实验 `v2.0`（`seed=102`，`realistic_ratio=0.50`，`extract_v1` 空值率高达 `30.0%`），在真实多源集上触发过度判空（`4B = 72.4%`），且当时 Colab 容器缺少 `fonts-noto-cjk` 导致合成 PDF 抽字异常。随后在 `f98a850`（`v2.1`）中将空值率校准至 `20.5%` 并固化 `fonts-noto-cjk` 预检，实测 `4B` 真实集回升至 `76.4%`（`+4.0pp`）；`v3` 在引入真实高稀疏公开文档后通过调整合成配比将空值率精准稳定在 `25.3%`，实测真实集 `FN_NOT_FOUND = 0`（零漏抽判空）。

---

## 2. 数据集清单与零泄漏审计哈希

### 2.1 数据集 Manifest 校验和

| 版本 | 本地 Manifest 文件 | Manifest `SHA-256` | `seed` / `max_used_doc_seed` | 合成保留率 (train / val) | 训练集构成 |
|---|---|---|---|---|---|
| **v1** | `outputs/models/dataset_manifest.json` | `6b669b5edf327bbc7074cc11778dc4be6af75d14b2d67b75bbd95e5582f9a048` | `42` / `99,788` | 100.0% / 100.0% | 100% 经典合成（4 训练集键集） |
| **v2.1** | `outputs/models/dataset_manifest_v2.json` | `f3b315bda8c5496b7f6e9de463bde8da4bb72823bd9738f6a94866d58f098076` | `103` / `99,354` | 97.8% / 96.0% | 55% 经典合成 + 45% 六类高拟真合成 |
| **v3** | `outputs/models/dataset_manifest_v3.json` | `e52ec68fbb67cd36ba91c3d01173773c67205462cea53bbd06270402266c4baf` | `104` / `99,509` | 98.1% / 98.2% | 489 经典合成 (53.2%) + 349 十类高拟真 v3 合成 (38.0%) + 81 公开真实文档样本 (8.8%) |

- **v3 训练集 JSONL `SHA-256`**：`2a037b33ee99342a1e2864aabce6e746621a68183b66c1fea93a2280f4471c70`（`train=919`：`711 extract_v1` + `208 retry_v1`）
- **v3 验证集 JSONL `SHA-256`**：`34bbb17037bb7cf0be173c9a661f86595aadbe6044642c21fe9a5db0cd97fbd6`（`val=110`：`86 extract_v1` + `24 retry_v1`）

### 2.2 v3 公开真实训练语料零重叠审计（`eval_disjointness_audit`）

v3 首次引入 **27 份严格隔离、PII=0 的公开真实文档**（`12 CNINFO PDF + 10 HKEX 繁体 PDF + 5 政务/医院 XLSX`，按 `doc_id` 严格切分为 **22 份训练 / 5 份验证**），全部标注严格限定在 4 个 `TRAIN_KEYSETS` 内，100% 通过 `CoreVerifier(include_hidden_cells=True)` 门控认证。

| 审计项 | 值 |
|---|---|
| 真实训练指针清单（Git 跟踪） | `data/manifest/pointer/train_v3/pointer_manifest.jsonl` |
| 真实训练指针清单 `SHA-256` | `e7bace413b40c8beba3c07b15386b257ce3a05931c5995896b020e5c105c5771` |
| 真实训练标注文件（Git 跟踪） | `data/manifest/pointer/train_v3/annotations.json` |
| 真实训练标注文件 `SHA-256` | `6c0271edd540ef4478fd5aff1a231754b76a74eaf4a9e618aa8493e9a9233dc0` |
| 对比隔离的真实测试集清单 | `data/manifest/pointer/multisource_real_v1/pointer_manifest.jsonl`（37 份） |
| 真实测试集清单 `SHA-256` | `75232f1d7c749977c79f5826b28f9be5e1b120ac2887d29ca916daf748fd1503` |
| `SHA-256` 重叠数 | **`0`**（硬拦截单测覆盖：`test_sft_v3_archetypes_and_real_disjointness_guardrail`） |
| `URL` 重叠数 | **`0`** |
| `pii_hits` 总计 | **`0`** |
| OOD 键集排除 | `bidding_award_v1`, `acceptance_settlement_v1`（0 样本泄漏） |
| 合成种子上界 | `max_used_doc_seed = 99,509 < 100,000 < RESERVED_EVAL_SEED_MIN (200,000)` |

---

## 3. 完整超参数与验证集 Loss 收敛轨迹

所有版本均保持统一的 LoRA 结构与优化器超参数以保证横向可比性：
- `lora_r = 16`, `lora_alpha = 32`, `lora_dropout = 0.05`
- `learning_rate = 2e-4`, `epochs = 2.0`, `effective_batch_size = 16`, Completion-only Loss Masking（`enable_thinking=False` + `<|im_end|>` 精确前缀校验）

| 产物目录（`outputs/models/`） | Eval Loss 轨迹 `(step, eval_loss)` | `adapter_model.safetensors` `SHA-256` | 权重大小 |
|---|---|---|---|
| `qwen3_1_7b_citecell_lora` (v1) | `(40, 0.01145) → (64, 0.01057)` | `0072b8f2f85622a3...` | 66.5 MB |
| `qwen3_4b_citecell_lora` (v1) | `(40, 0.00697) → (64, 0.00657)` | `8f43908cb63c2bcc...` | 126.1 MB |
| `qwen3_1_7b_citecell_lora_v2` (v2.1) | `(30, 0.07119) → (60, 0.05036) → (90, 0.04725) → (100, 0.04708)` | `5009dfe7b6f8a575...` | 66.5 MB |
| `qwen3_4b_citecell_lora_v2` (v2.1) | `(30, 0.05755) → (60, 0.04526) → (90, 0.03987) → (100, 0.03985)` | `dc9304adc40e7744...` | 126.1 MB |
| `qwen3_1_7b_citecell_lora_v3` (v3) | `(40, 0.06991) → (80, 0.05397) → (114, 0.05249)` | `8f30198ff5f4a2c68fe180d9915995f4f421b4ce3988748721ac0b736cd99be3` | 69,782,384 B |
| `qwen3_4b_citecell_lora_v3` (v3) | `(40, 0.05691) → (80, 0.04438) → (114, 0.04308)` | `50688460a6cdecd91d0971ec7096a8b5b98206eb9af99d8b028e17c6f9b7ad29` | 132,187,888 B |

> v3 完整校验文件位于各模型目录内的 `adapter_checksums.json`、`train_manifest.json`、`log_history.json`，端到端 Colab 原始执行日志保存于 `outputs/models/v3_pipeline_colab.log`（均保留在本地非破坏性版本化目录中，`v1` / `v2.1` / `v3` 三代产物全部完整共存）。

---

## 4. 复现命令（v3）

```bash
# 1. 构建 v3 认证 SFT 数据集（CPU-only，带零重叠硬审计）
.venv/bin/python training/build_sft_data.py \
  --out-dir /tmp/citecell_sft_v3 \
  --n-train-docs 600 \
  --n-val-docs 72 \
  --repair-ratio 0.30 \
  --realistic-ratio 0.45 \
  --realistic-version v3 \
  --seed 104 \
  --real-annotations data/manifest/pointer/train_v3/annotations.json \
  --real-raw-dir /path/to/citecell-data/real_raw/train_v3 \
  --real-views-per-doc 3 \
  --eval-manifest data/manifest/pointer/multisource_real_v1/pointer_manifest.jsonl

# 2. 训练 Qwen3-4B / Qwen3-1.7B LoRA v3（max_seq_length=6144，保留完整港交所长文档）
CITECELL_GIT_COMMIT=54627f6bfed0b4dfe3d0e44aa29c202844995f2d \
python3 training/train_lora.py \
  --model Qwen/Qwen3-4B --data-dir /tmp/citecell_sft_v3 \
  --out-dir outputs/models/qwen3_4b_citecell_lora_v3 \
  --epochs 2.0 --lr 2e-4 --lora-r 16 --lora-alpha 32 \
  --max-seq-length 6144 --per-device-batch-size 1 --grad-accum 16 \
  --save-steps 40 --eval-steps 40 --logging-steps 5 --seed 104 --qlora
```

---

## 5. 一次盲测泛化验证留痕（`blind_real_v1`，未改任何代码或权重）

在 v3 认证（`2a76a2c`）之后，我们在两个**全新未见领域与未见 KeySet**（`lease_agreement_v1`、`construction_contract_v1`）及 20 份与既有 64 份真实文档 **0 重合** 的全新公开文档（180 条盲测记录，PII=0，独立 `pdfminer.six` 标注）上，于 Colab **NVIDIA L4 (22.0 GB)** 进行了严格一次盲测，详细结果见 [BLIND_BENCHMARK_RESULTS.md](BLIND_BENCHMARK_RESULTS.md)：

| 模型 | 盲测汇总 F1 [95% CI] | 首轮 F1 | 定位准确率 | 静默错误率 | 缺失幻觉率 |
|---|---:|---:|---:|---:|---:|
| `oracle_ceiling` | **96.8%** `[92.7, 98.6]` | 96.8% | 98.7% | 0.0% | 0.0% |
| `qwen3_4b_lora_v3` | **74.1%** `[66.8, 80.2]` | **73.6%** | **91.7%** | **25.3%** | **13.0%** |
| `qwen3_1_7b_lora_v3` | **74.4%** `[67.4, 80.4]` | 73.3% | 87.5% | 30.1% | 22.0% |
| `qwen3_4b_base` | 62.3% `[55.1, 69.0]` | 30.9% | 78.9% | 43.2% | 37.0% |
| `qwen3_8b_ref` (NF4) | 56.9% `[49.9, 63.6]` | 47.5% | 87.5% | 42.5% | 51.0% |
