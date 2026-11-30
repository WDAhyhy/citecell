"""Pure-Python completion-only label masking for CiteCell SFT (`extract_v1` / `retry_v1`).

Why `prompt_ids + comp_ids + [eos_id]` instead of dual `apply_chat_template` calls?
-----------------------------------------------------------------------------------
In Qwen3's Jinja `chat_template` when `enable_thinking=False`:
- `apply_chat_template(messages, tokenize=True, add_generation_prompt=True, enable_thinking=False)`
  emits the exact inference prompt ending with:
  `<|im_start|>assistant\\n<think>\\n\\n</think>\\n\\n`
- Formatting `messages + [{"role": "assistant", "content": completion}]` with
  `add_generation_prompt=False` can differ in `<think>...</think>` prefix handling or
  trailing newline tokens across `transformers` / Jinja template versions, breaking the
  prefix invariant `full_ids[:len(prompt_ids)] == prompt_ids`.

By constructing:
1. `prompt_ids = apply_chat_prompt_ids(tokenizer, messages)` (`add_generation_prompt=True, enable_thinking=False`)
2. `comp_ids = tokenizer.encode(completion, add_special_tokens=False) + [im_end_or_eos_id]`
3. `full_ids = prompt_ids + comp_ids`
4. `labels = [-100] * len(prompt_ids) + comp_ids`

the training prefix is **100% bit-for-bit identical** to the runtime generation prompt
fed to `model.generate(...)`, and the supervised target teaches the model to emit the
exact JSON object immediately after `<think>\\n\\n</think>\\n\\n` and stop cleanly at `<|im_end|>`.

This module has **zero** `torch` or `transformers` imports so it can be unit-tested on CPU.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

IGNORE_INDEX = -100
IM_END_TOKEN = "<|im_end|>"


def tokenize_completion_only(
    prompt_ids: list[int] | Sequence[int],
    full_ids: list[int] | Sequence[int],
    max_seq_length: int,
) -> dict[str, list[int]] | None:
    """Build completion-only SFT features (`input_ids`, `attention_mask`, `labels`).

     enforces:
    - `max_seq_length >= 1` and non-empty `prompt_ids`
    - exact prefix match `full_ids[:len(prompt_ids)] == prompt_ids` (raises `ValueError` on mismatch)
    - returns `None` when assistant completion is empty (`len(full_ids) == len(prompt_ids)`)
      or `len(full_ids) > max_seq_length`
    """
    if max_seq_length < 1:
        raise ValueError("max_seq_length must be >= 1")
    p_ids = [int(t) for t in prompt_ids]
    f_ids = [int(t) for t in full_ids]
    if not p_ids:
        raise ValueError("prompt_ids must not be empty")
    p_len = len(p_ids)
    if f_ids[:p_len] != p_ids:
        raise ValueError(
            f"full_ids prefix mismatch: full_ids[:{p_len}] != prompt_ids "
            "(chat template prefix diverged between prompt and full sequence)"
        )
    comp_len = len(f_ids) - p_len
    if comp_len <= 0:
        return None
    if len(f_ids) > max_seq_length:
        return None
    labels = [IGNORE_INDEX] * p_len + f_ids[p_len:]
    attention_mask = [1] * len(f_ids)
    return {
        "input_ids": f_ids,
        "attention_mask": attention_mask,
        "labels": labels,
    }


def _extract_token_ids(raw: Any) -> list[int]:
    """Normalize `apply_chat_template(..., tokenize=True)` return types across transformers versions."""
    if isinstance(raw, Mapping) and "input_ids" in raw:
        raw = raw["input_ids"]
    elif hasattr(raw, "input_ids"):
        raw = raw.input_ids
    if raw and isinstance(raw[0], list):
        raw = raw[0]
    return [int(x) for x in raw]


def resolve_stop_token_ids(tokenizer: Any) -> tuple[int, list[int]]:
    """Return `(primary_eos_id, all_stop_ids)` preferring `<|im_end|>` for ChatML/Qwen models."""
    candidates: list[int] = []
    unk_id = getattr(tokenizer, "unk_token_id", None)
    convert = getattr(tokenizer, "convert_tokens_to_ids", None)
    if callable(convert):
        try:
            im_end_id = convert(IM_END_TOKEN)
        except Exception:
            im_end_id = None
        if isinstance(im_end_id, int) and im_end_id >= 0 and im_end_id != unk_id:
            candidates.append(im_end_id)

    eos_id = getattr(tokenizer, "eos_token_id", None)
    if isinstance(eos_id, int) and eos_id >= 0:
        if eos_id not in candidates:
            candidates.append(eos_id)
    elif isinstance(eos_id, (list, tuple)):
        for eid in eos_id:
            if isinstance(eid, int) and eid >= 0 and eid not in candidates:
                candidates.append(eid)

    if not candidates:
        raise ValueError("Tokenizer has neither valid '<|im_end|>' token nor eos_token_id")
    return candidates[0], candidates


def apply_chat_prompt_ids(
    tokenizer: Any,
    messages: Sequence[Mapping[str, str]],
    *,
    enable_thinking: bool = False,
) -> list[int]:
    """Render chat messages into exact generation-prompt token IDs."""
    msg_list = [{"role": str(m["role"]), "content": str(m["content"])} for m in messages]
    try:
        raw = tokenizer.apply_chat_template(
            msg_list,
            tokenize=True,
            add_generation_prompt=True,
            enable_thinking=enable_thinking,
        )
    except TypeError:
        raw = tokenizer.apply_chat_template(
            msg_list,
            tokenize=True,
            add_generation_prompt=True,
        )
    return _extract_token_ids(raw)


def encode_sft_example(
    tokenizer: Any,
    messages: Sequence[Mapping[str, str]],
    completion: str,
    *,
    max_seq_length: int,
    enable_thinking: bool = False,
) -> dict[str, list[int]] | None:
    """Encode a `(messages, completion)` SFT sample with bit-exact prompt prefix masking."""
    if not completion or not completion.strip():
        return None
    prompt_ids = apply_chat_prompt_ids(tokenizer, messages, enable_thinking=enable_thinking)
    primary_eos_id, _ = resolve_stop_token_ids(tokenizer)
    comp_body = [int(t) for t in tokenizer.encode(completion, add_special_tokens=False)]
    if not comp_body:
        return None
    full_ids = prompt_ids + comp_body + [primary_eos_id]
    return tokenize_completion_only(prompt_ids, full_ids, max_seq_length=max_seq_length)


__all__ = [
    "IGNORE_INDEX",
    "IM_END_TOKEN",
    "apply_chat_prompt_ids",
    "encode_sft_example",
    "resolve_stop_token_ids",
    "tokenize_completion_only",
]
