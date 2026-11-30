"""Colab GPU LoRA / QLoRA Trainer for CiteCell (`extract_v1` + `retry_v1`).

All ML dependencies (`torch`, `transformers`, `peft`) are imported **lazily** inside
`run_training()` so that CLI argument parsing, checkpoint discovery, and batch-padding
helpers can be imported and tested on CPU-only machines without PyTorch installed.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from training.masking import IGNORE_INDEX, encode_sft_example  # noqa: E402

_CKPT_RE = re.compile(r"^checkpoint-(\d+)$")

DEFAULT_TARGET_MODULES: tuple[str, ...] = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
)


def find_latest_valid_checkpoint(out_dir: Path) -> Path | None:
    """Return highest-step `checkpoint-*` directory containing a valid `trainer_state.json`."""
    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return None
    candidates: list[tuple[int, Path]] = []
    for entry in out_dir.iterdir():
        if not entry.is_dir():
            continue
        m = _CKPT_RE.match(entry.name)
        if m is None:
            continue
        state_file = entry / "trainer_state.json"
        if not state_file.is_file():
            continue
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and "global_step" in data:
            candidates.append((int(m.group(1)), entry))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def collate_sft_batch_lists(
    features: Sequence[dict[str, list[int]]],
    *,
    pad_token_id: int,
    pad_to_multiple_of: int = 8,
) -> dict[str, list[list[int]]]:
    """Pure-Python right-padding logic for completion-only SFT batches."""
    if not features:
        raise ValueError("Cannot collate an empty batch")
    max_len = max(len(f["input_ids"]) for f in features)
    if pad_to_multiple_of > 1 and max_len % pad_to_multiple_of != 0:
        max_len = ((max_len + pad_to_multiple_of - 1) // pad_to_multiple_of) * pad_to_multiple_of

    batch_ids: list[list[int]] = []
    batch_mask: list[list[int]] = []
    batch_labels: list[list[int]] = []
    for f in features:
        ids = f["input_ids"]
        mask = f["attention_mask"]
        labels = f["labels"]
        pad_n = max_len - len(ids)
        batch_ids.append(ids + [pad_token_id] * pad_n)
        batch_mask.append(mask + [0] * pad_n)
        batch_labels.append(labels + [IGNORE_INDEX] * pad_n)
    return {
        "input_ids": batch_ids,
        "attention_mask": batch_mask,
        "labels": batch_labels,
    }


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if s:
                rows.append(json.loads(s))
    return rows


def _encode_split(
    records: Sequence[dict[str, Any]],
    tokenizer: Any,
    max_seq_length: int,
) -> tuple[list[dict[str, list[int]]], int]:
    encoded: list[dict[str, list[int]]] = []
    dropped = 0
    for rec in records:
        feat = encode_sft_example(
            tokenizer,
            rec["messages"],
            rec["completion"],
            max_seq_length=max_seq_length,
            enable_thinking=False,
        )
        if feat is None:
            dropped += 1
        else:
            encoded.append(feat)
    return encoded, dropped


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Train CiteCell LoRA / QLoRA adapter on Colab GPU with auto-resume."
    )
    parser.add_argument("--model", required=True, help="Base HF model ID (e.g. Qwen/Qwen3-1.7B)")
    parser.add_argument("--data-dir", required=True, help="Directory with train.jsonl & val.jsonl")
    parser.add_argument("--out-dir", required=True, help="Output directory for checkpoints & adapter")
    parser.add_argument("--epochs", type=float, default=2.0)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--lora-dropout", type=float, default=0.05)
    parser.add_argument("--max-seq-length", type=int, default=4096)
    parser.add_argument("--per-device-batch-size", type=int, default=2)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--save-steps", type=int, default=40)
    parser.add_argument("--eval-steps", type=int, default=40)
    parser.add_argument("--logging-steps", type=int, default=10)
    parser.add_argument("--warmup-ratio", type=float, default=0.05)
    parser.add_argument("--weight-decay", type=float, default=0.01)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--qlora",
        action="store_true",
        help="Use 4-bit NF4 QLoRA (BitsAndBytesConfig); default is native bf16 LoRA",
    )
    parser.add_argument(
        "--resume-auto",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically resume from latest valid checkpoint-* in --out-dir (default: True)",
    )
    parser.add_argument(
        "--git-commit",
        default=os.environ.get("CITECELL_GIT_COMMIT"),
        help="Optional commit SHA recorded into train_manifest.json",
    )
    return parser


def run_training(args: argparse.Namespace) -> dict[str, Any]:
    """Execute GPU LoRA/QLoRA fine-tuning (lazy-imports torch, transformers, peft)."""
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    import torch
    import torch.nn.functional as F
    from training.eval_hf_backend import disable_incompatible_torchao

    disable_incompatible_torchao()
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from torch.utils.data import Dataset
    from transformers import AutoModelForCausalLM, AutoTokenizer, Trainer, TrainingArguments, set_seed
    from transformers.modeling_outputs import CausalLMOutputWithPast

    if not torch.cuda.is_available():
        raise RuntimeError(
            "CUDA GPU is required for train_lora.py! Refusing to run training on CPU."
        )

    set_seed(args.seed)
    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = data_dir / "dataset_manifest.json"
    dataset_manifest_sha256 = (
        hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        if manifest_path.is_file()
        else None
    )

    tokenizer = AutoTokenizer.from_pretrained(args.model, trust_remote_code=False)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    raw_train = _load_jsonl(data_dir / "train.jsonl")
    raw_val = _load_jsonl(data_dir / "val.jsonl")
    train_features, dropped_train = _encode_split(raw_train, tokenizer, args.max_seq_length)
    val_features, dropped_val = _encode_split(raw_val, tokenizer, args.max_seq_length)
    if not train_features:
        raise ValueError("No training samples remained after tokenization / length filtering")
    if not val_features:
        raise ValueError("No validation samples remained after tokenization / length filtering")

    class _ListDataset(Dataset):  # type: ignore[misc]
        def __init__(self, items: list[dict[str, list[int]]]) -> None:
            self._items = items

        def __len__(self) -> int:
            return len(self._items)

        def __getitem__(self, idx: int) -> dict[str, list[int]]:
            return self._items[idx]

    pad_id = int(tokenizer.pad_token_id)

    def _collator(features: list[dict[str, list[int]]]) -> dict[str, Any]:
        padded = collate_sft_batch_lists(features, pad_token_id=pad_id, pad_to_multiple_of=8)
        return {
            "input_ids": torch.tensor(padded["input_ids"], dtype=torch.long),
            "attention_mask": torch.tensor(padded["attention_mask"], dtype=torch.long),
            "labels": torch.tensor(padded["labels"], dtype=torch.long),
        }

    cc_major, _ = torch.cuda.get_device_capability(0)
    use_bf16 = cc_major >= 8
    compute_dtype = torch.bfloat16 if use_bf16 else torch.float16
    if cc_major >= 8:
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True

    torch.cuda.empty_cache()
    torch.cuda.reset_peak_memory_stats()

    model_kwargs: dict[str, Any] = {
        "attn_implementation": "sdpa",
        "trust_remote_code": False,
    }
    if args.qlora:
        from transformers import BitsAndBytesConfig

        model_kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=compute_dtype,
        )
        model_kwargs["device_map"] = {"": 0}
    else:
        model_kwargs["dtype" if "dtype" in inspect.signature(AutoModelForCausalLM.from_pretrained).parameters else "torch_dtype"] = compute_dtype

    try:
        model = AutoModelForCausalLM.from_pretrained(args.model, **model_kwargs)
    except TypeError:
        model_kwargs.pop("dtype", None)
        if not args.qlora:
            model_kwargs["torch_dtype"] = compute_dtype
        model = AutoModelForCausalLM.from_pretrained(args.model, **model_kwargs)

    model.config.use_cache = False
    if not args.qlora:
        model.to("cuda")

    if args.qlora:
        model = prepare_model_for_kbit_training(
            model, use_gradient_checkpointing=True
        )
    else:
        model.gradient_checkpointing_enable(
            gradient_checkpointing_kwargs={"use_reentrant": False}
        )
        if hasattr(model, "enable_input_require_grads"):
            model.enable_input_require_grads()

    lora_cfg = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        lora_dropout=args.lora_dropout,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=list(DEFAULT_TARGET_MODULES),
    )
    model = get_peft_model(model, lora_cfg)
    if not use_bf16:
        # On Turing GPUs (e.g. T4, fp16=True), GradScaler requires trainable params in fp32.
        for p in model.parameters():
            if p.requires_grad:
                p.data = p.data.to(torch.float32)
    model.print_trainable_parameters()

    steps_per_epoch = max(
        1, math.ceil(math.ceil(len(train_features) / args.per_device_batch_size) / args.grad_accum)
    )
    total_steps = max(1, int(math.ceil(steps_per_epoch * args.epochs)))
    warmup_steps = max(1, int(round(total_steps * args.warmup_ratio)))

    ta_params = inspect.signature(TrainingArguments.__init__).parameters
    eval_key = "eval_strategy" if "eval_strategy" in ta_params else "evaluation_strategy"
    ta_kwargs: dict[str, Any] = {
        "output_dir": str(out_dir),
        "num_train_epochs": args.epochs,
        "learning_rate": args.lr,
        "per_device_train_batch_size": args.per_device_batch_size,
        "per_device_eval_batch_size": args.per_device_batch_size,
        "gradient_accumulation_steps": args.grad_accum,
        "warmup_steps": warmup_steps,
        "weight_decay": args.weight_decay,
        "lr_scheduler_type": "cosine",
        "logging_steps": args.logging_steps,
        eval_key: "steps",
        "eval_steps": args.eval_steps,
        "save_strategy": "steps",
        "save_steps": args.save_steps,
        "save_total_limit": 2,
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
        "greater_is_better": False,
        "prediction_loss_only": True,
        "bf16": use_bf16,
        "fp16": not use_bf16,
        "gradient_checkpointing": True,
        "optim": "paged_adamw_8bit" if args.qlora else "adamw_torch",
        "report_to": "none",
        "remove_unused_columns": False,
        "dataloader_num_workers": 2,
        "seed": args.seed,
    }
    if "gradient_checkpointing_kwargs" in ta_params:
        ta_kwargs["gradient_checkpointing_kwargs"] = {"use_reentrant": False}

    training_args = TrainingArguments(**ta_kwargs)

    class _ActiveCompletionTrainer(Trainer):  # type: ignore[misc]
        """Projects only unmasked (`labels != -100`) hidden states through `lm_head`.

        For Qwen3 (`vocab_size=151,936`) at 3K-4K sequence length, standard CausalLM
        materializes `[B, L, 151936]` fp32 logits (~3.5-5.0 GiB forward + ~3.5-5.0 GiB
        backward) even though ~95% of positions are prompt tokens with `labels == -100`.
        Indexing `shift_hidden[shift_labels != -100]` before `lm_head` produces the exact
        same cross-entropy loss and gradients while reducing logit activation memory by >95%.
        """

        def compute_loss(
            self,
            model: Any,
            inputs: dict[str, Any],
            return_outputs: bool = False,
            num_items_in_batch: Any = None,
        ) -> Any:
            labels = inputs["labels"]
            unwrapped = model.module if hasattr(model, "module") else model
            causal_lm = (
                unwrapped.get_base_model()
                if hasattr(unwrapped, "get_base_model")
                else unwrapped
            )
            backbone = getattr(causal_lm, "model", None)
            lm_head = getattr(causal_lm, "lm_head", None)
            if backbone is not None and lm_head is not None:
                backbone_out = backbone(
                    input_ids=inputs["input_ids"],
                    attention_mask=inputs.get("attention_mask"),
                    use_cache=False,
                )
                hidden = backbone_out[0]
                shift_hidden = hidden[:, :-1, :].reshape(-1, hidden.size(-1))
                shift_labels = labels[:, 1:].reshape(-1)
                mask = shift_labels != IGNORE_INDEX
                active_labels = shift_labels[mask]
                if active_labels.numel() == 0:
                    loss = hidden.sum() * 0.0
                else:
                    logits = lm_head(shift_hidden[mask]).float()
                    if num_items_in_batch is not None:
                        denom = (
                            num_items_in_batch.to(logits.device)
                            if hasattr(num_items_in_batch, "to")
                            else float(num_items_in_batch)
                        )
                        loss = F.cross_entropy(logits, active_labels, reduction="sum") / denom
                    else:
                        loss = F.cross_entropy(logits, active_labels, reduction="mean")
                if return_outputs:
                    return loss, CausalLMOutputWithPast(loss=loss)
                return loss
            return super().compute_loss(
                model,
                inputs,
                return_outputs=return_outputs,
                num_items_in_batch=num_items_in_batch,
            )

    trainer_kwargs: dict[str, Any] = {
        "model": model,
        "args": training_args,
        "train_dataset": _ListDataset(train_features),
        "eval_dataset": _ListDataset(val_features),
        "data_collator": _collator,
    }
    tr_params = inspect.signature(Trainer.__init__).parameters
    if "processing_class" in tr_params:
        trainer_kwargs["processing_class"] = tokenizer
    elif "tokenizer" in tr_params:
        trainer_kwargs["tokenizer"] = tokenizer

    trainer = _ActiveCompletionTrainer(**trainer_kwargs)

    resume_ckpt: Path | None = None
    if args.resume_auto:
        resume_ckpt = find_latest_valid_checkpoint(out_dir)

    t0 = time.perf_counter()
    train_output = trainer.train(
        resume_from_checkpoint=str(resume_ckpt) if resume_ckpt is not None else None
    )
    eval_metrics = trainer.evaluate()
    wall_time_s = round(time.perf_counter() - t0, 3)

    adapter_dir = out_dir / "adapter"
    adapter_dir.mkdir(parents=True, exist_ok=True)
    trainer.model.save_pretrained(str(adapter_dir))
    tokenizer.save_pretrained(str(adapter_dir))

    log_history = list(trainer.state.log_history)
    (out_dir / "log_history.json").write_text(
        json.dumps(log_history, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    gpu_props = torch.cuda.get_device_properties(0)
    gpu_name = str(gpu_props.name)
    gpu_vram_gb = round(gpu_props.total_memory / (1024**3), 2)
    peak_vram_mb = round(torch.cuda.max_memory_allocated(0) / (1024**2), 2)

    eval_losses = [
        float(entry["eval_loss"]) for entry in log_history if "eval_loss" in entry
    ]
    if "eval_loss" in eval_metrics:
        eval_losses.append(float(eval_metrics["eval_loss"]))
    best_eval_loss = round(min(eval_losses), 6) if eval_losses else None

    train_losses = [float(entry["loss"]) for entry in log_history if "loss" in entry]
    final_train_loss = (
        round(train_losses[-1], 6)
        if train_losses
        else round(float(train_output.training_loss), 6)
    )

    manifest: dict[str, Any] = {
        "model": args.model,
        "qlora": bool(args.qlora),
        "lora_r": args.lora_r,
        "lora_alpha": args.lora_alpha,
        "lora_dropout": args.lora_dropout,
        "learning_rate": args.lr,
        "max_seq_length": args.max_seq_length,
        "per_device_batch_size": args.per_device_batch_size,
        "grad_accum": args.grad_accum,
        "effective_batch_size": args.per_device_batch_size * args.grad_accum,
        "gpu_name": gpu_name,
        "gpu_vram_gb": gpu_vram_gb,
        "peak_vram_mb": peak_vram_mb,
        "git_commit": args.git_commit,
        "train_samples": len(train_features),
        "val_samples": len(val_features),
        "dropped_overlength": dropped_train + dropped_val,
        "dropped_overlength_by_split": {"train": dropped_train, "val": dropped_val},
        "epochs": args.epochs,
        "global_steps": int(trainer.state.global_step),
        "final_train_loss": final_train_loss,
        "best_eval_loss": best_eval_loss,
        "wall_time_s": wall_time_s,
        "dataset_manifest_sha256": dataset_manifest_sha256,
        "resumed_from_checkpoint": resume_ckpt.name if resume_ckpt is not None else None,
        "adapter_dir": "adapter",
    }
    (out_dir / "train_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(
        f"Training complete: model={args.model} steps={manifest['global_steps']} "
        f"train_loss={final_train_loss} best_eval_loss={best_eval_loss} "
        f"peak_vram_mb={peak_vram_mb} wall_time_s={wall_time_s}"
    )
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    run_training(args)
    return 0


__all__ = [
    "DEFAULT_TARGET_MODULES",
    "build_arg_parser",
    "collate_sft_batch_lists",
    "find_latest_valid_checkpoint",
    "main",
    "run_training",
]


if __name__ == "__main__":
    raise SystemExit(main())
