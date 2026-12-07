# CiteCell One-Shot Blind Generalization Benchmark (`blind_real_v1`)

> **Strict One-Shot Blind Discipline:**
> - **Zero retraining, zero prompt edits, zero `CoreVerifier` or pipeline changes** were made for this benchmark. Both `qwen3_4b_lora_v3` and `qwen3_1_7b_lora_v3` adapters were evaluated unmodified as certified at commit `2a76a2c`.
> - **Brand-new unseen domains & unseen KeySets:** `lease_agreement_v1` (commercial/equipment lease disclosures) and `construction_contract_v1` (EPC & construction contract disclosures) — neither domain nor KeySet appeared in v1/v2.1/v3 SFT training or `multisource_real_v1`.
> - **Zero document overlap & PII=0:** All 20 real public documents (`180` blind records) were verified to have **0 SHA-256 and 0 URL overlap** against all 64 prior real documents (`37` in `multisource_real_v1` + `27` in `train_v3`) and `pii_hits == 0`.
> - **Independent native-coordinate gold annotations (ADR-004 / ADR-013):** PDF mention bounding boxes were extracted directly via `pdfminer.six` `LTChar` without importing `citecell.parsing`, `citecell.verify`, `citecell.values`, or `citecell.extract`. Raw third-party documents remain strictly outside git (ADR-017).

---

## 1. Blind Corpus Summary (`data/manifest/pointer/blind_real_v1/`)

| Suite | Unseen KeySet | Docs | Formats | Sources | Records (Present / Absent) | Absent Rate | Median Blocks/Doc | Distractor Mentions |
|---|---|---:|---|---|---:|---:|---:|---:|
| `real_lease_blind` | `lease_agreement_v1` (9 keys) | 10 | 9 PDF, 1 XLSX | 6 CNINFO, 3 HKEX, 1 Gov (neg) | 90 (37 / 53) | 58.9% | 45.5 | 78 |
| `real_construction_blind` | `construction_contract_v1` (9 keys) | 10 | 9 PDF, 1 XLSX | 5 CNINFO, 4 HKEX, 1 Gov (neg) | 90 (43 / 47) | 52.2% | 72.0 | 104 |
| **`real_blind_pooled`** | **2 unseen KeySets (18 keys)** | **20** | **18 PDF, 2 XLSX** | **11 CNINFO, 7 HKEX, 2 Gov** | **180 (80 / 100)** | **55.6%** | **61.0** | **182** |

Includes deliberate real-world hard negative controls:
- `25806385ceb6d6ea` (CNINFO lease *termination* announcement reciting old lease terms; all 9 active-lease fields absent)
- `a1e406d5225d6d16` (HKEX 8-contract multi-subsidiary summary announcement; no single primary contract)
- `e7ad6638ae3f6857` & `f84bf9d55873d0bd` (Municipal government budget/statistics XLSX sheets; all 9 fields absent)

---

## 2. Main Head-to-Head Blind Results (NVIDIA L4 22.0 GB, Unmodified `CiteCellPipeline + CoreVerifier`)

### 2.1 Pooled Blind (`real_blind_pooled`, 20 docs / 180 records)

| Model | Quant | 1st-Pass Schema | 1st-Pass F1 | **Final Value F1 [95% Wilson CI]** | Precision | Recall | Localization Acc | **Silent Error** | **Absent Halluc** | Needs Review |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `oracle_ceiling` | — | 100.0% (20/20) | 96.8% | **96.8%** `[92.7, 98.6]` | 100.0% (75/75) | 93.8% (75/80) | 98.7% (74/75) | 0.0% (0/70) | 0.0% (0/100) | 3.3% (6/180) |
| **`qwen3_4b_lora_v3`** | bf16 | **100.0%** (20/20) | **73.6%** | **74.1%** `[66.8, 80.2]` | **73.2%** (60/82) | 75.0% (60/80) | **91.7%** (55/60) | **25.3%** (19/75) | **13.0%** (13/100) | **13.9%** (25/180) |
| **`qwen3_1_7b_lora_v3`** | bf16 | **100.0%** (20/20) | 73.3% | **74.4%** `[67.4, 80.4]` | 69.6% (64/92) | **80.0%** (64/80) | 87.5% (56/64) | 30.1% (25/83) | 22.0% (22/100) | 15.0% (27/180) |
| `qwen3_4b_base` | bf16 | 35.0% (7/20) | 30.9% | 62.3% `[55.1, 69.0]` | 55.3% (57/103) | 71.2% (57/80) | 78.9% (45/57) | 43.2% (35/81) | 37.0% (37/100) | 43.3% (78/180) |
| `qwen3_8b_ref` | NF4 | 90.0% (18/20) | 47.5% | 56.9% `[49.9, 63.6]` | 47.9% (56/117) | 70.0% (56/80) | 87.5% (49/56) | 42.5% (37/87) | 51.0% (51/100) | 46.1% (83/180) |

**Head-to-Head Deltas (`qwen3_4b_lora_v3` on 100%-Unseen Domains & KeySets):**
- **vs `qwen3_4b_base` (same 4B backbone):**
  - 1st-Pass Schema: **+65.0 pp** (`35.0% → 100.0%`)
  - 1st-Pass Value F1: **+42.7 pp** (`30.9% → 73.6%`)
  - Final Value F1: **+11.8 pp** (`62.3% → 74.1%`)
  - Localization Accuracy: **+12.8 pp** (`78.9% → 91.7%`)
  - Silent Error Rate: **-17.9 pp** (`43.2% → 25.3%`)
  - Absent Hallucination Rate: **-24.0 pp** (`37.0% → 13.0%`, **2.8× fewer hallucinations**)
  - P50 Attempt Latency: **~3× faster** (`24.3–24.9s → 7.4–9.9s`)
- **vs `qwen3_8b_ref` (2× larger un-tuned reference):**
  - Final Value F1: **+17.2 pp** (`56.9% → 74.1%`, **non-overlapping 95% Wilson CIs**: `[49.9, 63.6]` vs `[66.8, 80.2]`)
  - Absent Hallucination Rate: **-38.0 pp** (`51.0% → 13.0%`, **3.9× fewer hallucinations**)
  - Needs-Review Escalation Ratio: **-32.2 pp** (`46.1% → 13.9%`)
  - P50 Attempt Latency: **~3.3× faster** (`27.6–27.8s → 7.4–9.9s`)

### 2.2 Per-Domain Breakdown

| Suite | Model | 1st-Pass F1 | Final Value F1 | Precision | Recall | Loc Acc | Silent Err | Absent Halluc | Attempts/Key | P50 Latency |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`real_lease_blind`**<br>(`lease_agreement_v1`, 90 rec) | `oracle_ceiling` | 98.6% | 98.6% | 100.0% | 97.3% | 97.2% | 0.0% | 0.0% | 1.09 | — |
| | `qwen3_4b_lora_v3` | 68.4% | 69.3% | 68.4% | 70.3% | **92.3%** | **29.4%** | **13.2%** | **1.34** | **7.4s** |
| | `qwen3_1_7b_lora_v3` | **75.3%** | **75.3%** | **72.5%** | **78.4%** | 86.2% | **29.4%** | 15.1% | **1.34** | 8.8s |
| | `qwen3_4b_base` | 32.7% | 62.1% | 54.0% | 73.0% | 81.5% | 42.1% | 34.0% | 1.60 | 24.9s |
| | `qwen3_8b_ref` | 54.9% | 56.5% | 47.3% | 70.3% | 88.5% | 43.9% | 43.4% | 1.88 | 27.8s |
| **`real_construction_blind`**<br>(`construction_contract_v1`, 90 rec) | `oracle_ceiling` | 95.1% | 95.1% | 100.0% | 90.7% | 100.0% | 0.0% | 0.0% | 1.04 | — |
| | `qwen3_4b_lora_v3` | **78.2%** | **78.2%** | **77.3%** | 79.1% | **91.2%** | **22.0%** | **12.8%** | **1.21** | 9.9s |
| | `qwen3_1_7b_lora_v3` | 71.6% | 73.7% | 67.3% | **81.4%** | 88.6% | 30.6% | 29.8% | 1.29 | **4.9s** |
| | `qwen3_4b_base` | 29.1% | 62.5% | 56.6% | 69.8% | 76.7% | 44.2% | 40.4% | 1.56 | 24.3s |
| | `qwen3_8b_ref` | 40.0% | 57.1% | 48.4% | 69.8% | 86.7% | 41.3% | 59.6% | 1.84 | 27.6s |

### 2.3 Institutional Source Slices (`real_blind_pooled`)

| Source Slice | `oracle_ceiling` | `qwen3_4b_lora_v3` | `qwen3_1_7b_lora_v3` | `qwen3_4b_base` | `qwen3_8b_ref` |
|---|---|---|---|---|---|
| **`cninfo` (Simplified A-share PDFs, 11 docs)** | F1 **99.0%**, Halluc 0.0% | F1 **79.2%**, Silent **17.8%**, Halluc **12.0%** | F1 **86.3%**, Silent 18.0%, Halluc 16.0% | F1 72.7%, Silent 34.7%, Halluc 42.0% | F1 65.5%, Silent 30.0%, Halluc 52.0% |
| **`hkex` (Traditional HKEX PDFs, 7 docs)** | F1 **93.1%**, Halluc 0.0% | F1 **66.7%**, Silent **36.7%**, Halluc **21.9%** | F1 57.1%, Silent 48.5%, Halluc 43.8% | F1 46.6%, Silent 56.2%, Halluc 50.0% | F1 46.9%, Silent 55.9%, Halluc 68.8% |
| **`gov` (Negative-control XLSX, 2 docs / 18 absent)** | Halluc **0.0%** (0/18) | Halluc **0.0%** (0/18) | Halluc **0.0%** (0/18) | Halluc **0.0%** (0/18) | Halluc **16.7%** (3/18) |

---

## 3. Honest Generalization Gap: `multisource_real_v1` vs `blind_real_v1`

Comparing our v3 models on the previously evaluated `multisource_real_v1` (37 docs, seen KeySets `procurement_v1` + `bidding_award_v1`) against brand-new unseen KeySets (`blind_real_v1`, 20 docs):

| Model | `multisource_real_v1` F1 (Seen KeySets) | `blind_real_v1` F1 (Unseen KeySets) | F1 Shift | `multisource_real_v1` Halluc | `blind_real_v1` Halluc |
|---|---:|---:|---:|---:|---:|
| `qwen3_4b_lora_v3` | 83.1% | **74.1%** | **-9.0 pp** | 9.3% | **13.0%** (+3.7 pp) |
| `qwen3_1_7b_lora_v3` | 74.1% | **74.4%** | **+0.3 pp** | 21.1% | **22.0%** (+0.9 pp) |

**Key Takeaway:**
- Our v3 LoRA fine-tuning **genuinely generalized** to completely unseen domains and KeySets: `4B LoRA v3` beats un-tuned `4B Base` by **+11.8 pp** and un-tuned `Qwen3-8B` by **+17.2 pp**, while keeping absent hallucination at **13.0%** (vs `37.0%` / `51.0%`).
- However, the **-9.0 pp shift** on `4B LoRA v3` (83.1% → 74.1%) exposes **four concrete, non-overfitted structural failure modes** that were invisible on seen KeySets.

---

## 4. Concrete Failure Mode Analysis (`qwen3_4b_lora_v3`)

Inspecting every miss, hallucination, and silent error of `qwen3_4b_lora_v3` across all 180 blind records yields four clear buckets:

1. **Unseen Enum Canonicalization (`enum_out_of_range` — 7 misses, single largest recall drop):**
   - On `lease_agreement_v1` (`租金支付周期`), the model copied surface wording (`每季度支付` / `季度结算`) instead of mapping to the KeySet's canonical option `按季支付` (3 misses).
   - On `construction_contract_v1` (`承包方式`), the model copied Traditional Chinese surface text (`施工總承包` / `工程總承包`) instead of canonical Simplified options `施工总承包` / `EPC总承包` (4 misses).
   - *Root cause:* SFT training only exposed `procurement_v1` enums, so the adapter under-learned general "map surface/Traditional phrase → KeySet enum canonical value" discipline.
2. **Document-Level Negative Controls (7 of 13 hallucinations = 54% from just 2 docs):**
   - `25806385ceb6d6ea` (lease *termination* announcement): extracted 4 fields from the terminated lease (`出租方`, `承租方`, `起租日期`, `租期`).
   - `a1e406d5225d6d16` (HKEX 8-contract multi-subsidiary summary): extracted 3 fields (`发包人`, `承包人`, `开工日期`).
   - *Root cause:* Training needs explicit document-level negative examples (termination / cancellation / multi-contract summary notices) teaching full-document abstention.
3. **Cross-Window HKEX Short-Name vs Glossary Full-Name (4 silent errors on 2 HKEX docs):**
   - On `cbf23b6adc07b0da` and `fb78d08236512167`, the model extracted valid grounded short names (`長沙御景` / `中建五局三公司`, `CGN Daesan` / `Hyundai`) from Page 1–2 instead of the full legal names in the Page 4 / Page 8 `釋義` glossary.
   - *Root cause:* When a long HKEX PDF spans multiple windows (e.g. Page 2 in Window 1 and Page 8 `釋義` in Window 2), `SimpleMerger` cannot resolve defined terms across windows without a glossary-aware merge pass.
4. **Sub-Unit vs Total Monetary Amount (2 errors in `real_lease_blind`):**
   - Extracted monthly rent (`月租金 47,575.50元` when total rent was absent; `含税月租金总额 129,729.53元` when full-term rent was `8,367,600元`).
5. **Bonus Production Parser Bug Uncovered During Blind Verification:**
   - On `fb78d08236512167.pdf` (inherited PDF `/MediaBox`), `pypdfium2`'s `page.get_mediabox()` fell back to US Letter `(0, 0, 612, 792)` instead of actual A4 `page.get_size()` `(595.276, 841.89)`, shifting top-down y-coordinates by ~50 pt. Left unpatched during this blind run to preserve strict one-shot integrity; tracked for the next release.

---

## 5. Recommended Next Steps (If Building v4)

1. **System/Verifier Fix (Zero Training Cost):** Fix inherited `/MediaBox` page sizing in `citecell/parsing/pdf.py` (use `page.get_size()`), and add Traditional-to-Simplified / alias-aware enum normalization + cross-window HKEX glossary resolution in `SimpleMerger`.
2. **Diverse Multi-KeySet SFT Data (v4):** Train across **5+ diverse KeySets** (including unseen enum paraphrasing, Traditional→Simplified enum mapping, monthly-vs-total money distractors, and termination/multi-contract full-document negative controls) — **strictly keeping `blind_real_v1` held out or retiring it and sampling a fresh blind set for v4**.
