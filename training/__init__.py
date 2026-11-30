"""CiteCell LoRA training, completion-only masking, and real-model benchmark suite.

All PyTorch / HuggingFace (`torch`, `transformers`, `peft`) imports are strictly
lazy and isolated inside GPU-side execution functions (`train_lora.py`,
`eval_hf_backend.py`, `run_benchmark.py`) so that dataset generation, masking
verification, and CPU unit tests run in pure Python without ML dependencies.
"""

from __future__ import annotations

__all__ = ["masking"]
