"""HuggingFace `transformers` + `peft` in-process backend implementing `ExtractionBackend`.

All `torch`, `transformers`, and `peft` imports are strictly lazy so this module
can be imported and inspected in pure-Python CPU environments without PyTorch.
"""

from __future__ import annotations

import gc
import inspect
import re
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from citecell.interfaces import BackendError  # noqa: E402
from citecell.models import BackendInfo, ChatRequest, ChatResponse  # noqa: E402
from training.masking import apply_chat_prompt_ids, resolve_stop_token_ids  # noqa: E402

_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _slugify(text: str, max_len: int = 80) -> str:
    cleaned = _SLUG_RE.sub("-", text).strip("-")
    return (cleaned or "hf-model")[:max_len]


def disable_incompatible_torchao(*, _import_module: Any = None) -> bool:
    """Guard against PEFT raising ImportError when Colab preinstalls old `torchao` (<0.16)."""
    import importlib

    loader = _import_module or importlib.import_module
    try:
        peft_import_utils = loader("peft.import_utils")
    except ImportError:
        return False

    check_fn = getattr(peft_import_utils, "is_torchao_available", None)
    if not callable(check_fn):
        return False
    try:
        check_fn()
        return False
    except ImportError:
        pass

    def _not_available() -> bool:
        return False

    setattr(peft_import_utils, "is_torchao_available", _not_available)
    try:
        peft_lora_torchao = loader("peft.tuners.lora.torchao")
        if hasattr(peft_lora_torchao, "is_torchao_available"):
            setattr(peft_lora_torchao, "is_torchao_available", _not_available)
    except ImportError:
        pass
    return True


class TransformersExtractionBackend:
    """Satisfies `citecell.interfaces.ExtractionBackend` via local/Colab GPU `model.generate`.

    When `adapter_path` is provided and `load_in_4bit=False` (default `bfloat16`),
    wraps the base model with `PeftModel.from_pretrained` and calls `merge_and_unload()`
    so LoRA inference runs with **zero** adapter runtime overhead.
    """

    def __init__(
        self,
        *,
        base_model: str,
        adapter_path: str | Path | None = None,
        backend_id: str | None = None,
        load_in_4bit: bool = False,
        enable_thinking: bool = False,
        max_tokens: int = 2048,
        temperature: float = 0.0,
        _prebuilt: tuple[Any, Any, str] | None = None,
    ) -> None:
        self.base_model = base_model
        self.adapter_path = Path(adapter_path) if adapter_path else None
        self.load_in_4bit = bool(load_in_4bit)
        self.enable_thinking = bool(enable_thinking)
        self._max_tokens = max_tokens
        self._temperature = temperature

        adapter_tag = f"+lora:{self.adapter_path.name}" if self.adapter_path else ""
        self._model_label = f"{base_model}{adapter_tag}"[:200]
        default_id = f"hf-{_slugify(base_model)}" + (
            f"-{_slugify(self.adapter_path.parent.name or self.adapter_path.name, 24)}"
            if self.adapter_path
            else ""
        )
        self.backend_id = (backend_id or default_id)[:100]

        if _prebuilt is not None:
            self._model, self._tokenizer, self._device = _prebuilt
            self._quant_name = "prebuilt"
        else:
            self._model, self._tokenizer, self._device, self._quant_name = self._load_hf_model()

        _, self._stop_ids = resolve_stop_token_ids(self._tokenizer)
        pad_id = getattr(self._tokenizer, "pad_token_id", None)
        self._pad_id = int(pad_id if pad_id is not None else self._stop_ids[0])

    def _load_hf_model(self) -> tuple[Any, Any, str, str]:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        if not torch.cuda.is_available():
            raise RuntimeError(
                "CUDA GPU is required for TransformersExtractionBackend! "
                "Refusing to download or execute HuggingFace models on CPU."
            )

        tok_source = (
            str(self.adapter_path)
            if self.adapter_path is not None and (self.adapter_path / "tokenizer_config.json").is_file()
            else self.base_model
        )
        tokenizer = AutoTokenizer.from_pretrained(tok_source, trust_remote_code=False)
        if tokenizer.pad_token_id is None:
            tokenizer.pad_token = tokenizer.eos_token

        cc_major, _ = torch.cuda.get_device_capability(0)
        compute_dtype = torch.bfloat16 if cc_major >= 8 else torch.float16
        quant_label = "nf4_4bit" if self.load_in_4bit else ("bf16" if cc_major >= 8 else "fp16")

        model_kwargs: dict[str, Any] = {
            "attn_implementation": "sdpa",
            "trust_remote_code": False,
        }
        if self.load_in_4bit:
            from transformers import BitsAndBytesConfig

            model_kwargs["quantization_config"] = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
                bnb_4bit_compute_dtype=compute_dtype,
            )
            model_kwargs["device_map"] = {"": 0}
        else:
            dtype_key = (
                "dtype"
                if "dtype" in inspect.signature(AutoModelForCausalLM.from_pretrained).parameters
                else "torch_dtype"
            )
            model_kwargs[dtype_key] = compute_dtype

        try:
            model = AutoModelForCausalLM.from_pretrained(self.base_model, **model_kwargs)
        except TypeError:
            model_kwargs.pop("dtype", None)
            if not self.load_in_4bit:
                model_kwargs["torch_dtype"] = compute_dtype
            model = AutoModelForCausalLM.from_pretrained(self.base_model, **model_kwargs)

        if not self.load_in_4bit:
            model.to("cuda")

        if self.adapter_path is not None:
            disable_incompatible_torchao()
            from peft import PeftModel

            model = PeftModel.from_pretrained(model, str(self.adapter_path))
            if not self.load_in_4bit:
                model = model.merge_and_unload()
                quant_label = f"{quant_label}_merged_lora"
            else:
                quant_label = f"{quant_label}_peft_lora"

        model.eval()
        return model, tokenizer, "cuda", quant_label

    def info(self) -> BackendInfo:
        return BackendInfo(
            backend_id=self.backend_id,
            provider="openai_compatible",
            base_url_host="inproc:transformers",
            model=self._model_label,
            quantization=self._quant_name,
            structured_output="none",
            thinking=self.enable_thinking,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            max_concurrency=1,
            extra_params={
                "engine": "transformers",
                "base_model": self.base_model,
                "has_lora_adapter": self.adapter_path is not None,
                "load_in_4bit": self.load_in_4bit,
            },
        )

    async def chat(self, request: ChatRequest) -> ChatResponse:
        if self._model is None or self._tokenizer is None:
            raise BackendError("TransformersExtractionBackend has already been closed")

        messages = [{"role": m.role, "content": m.content} for m in request.messages]
        try:
            prompt_ids = apply_chat_prompt_ids(
                self._tokenizer,
                messages,
                enable_thinking=self.enable_thinking,
            )
        except Exception as exc:
            raise BackendError(f"Prompt tokenization failed: {type(exc).__name__}") from exc

        import torch

        t0 = time.perf_counter()
        try:
            input_ids = torch.tensor([prompt_ids], dtype=torch.long, device=self._device)
            attention_mask = torch.ones_like(input_ids)
            do_sample = request.temperature > 0.0
            gen_kwargs: dict[str, Any] = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
                "max_new_tokens": request.max_tokens,
                "do_sample": do_sample,
                "eos_token_id": self._stop_ids,
                "pad_token_id": self._pad_id,
            }
            if do_sample:
                gen_kwargs["temperature"] = request.temperature
                if request.top_p is not None:
                    gen_kwargs["top_p"] = request.top_p
            else:
                gen_kwargs["temperature"] = None
                gen_kwargs["top_p"] = None
                gen_kwargs["top_k"] = None

            with torch.inference_mode():
                out = self._model.generate(**gen_kwargs)
            if self._device == "cuda":
                torch.cuda.synchronize()
        except Exception as exc:
            raise BackendError(f"Generation failed: {type(exc).__name__}") from exc

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        gen_tensor = out[0][len(prompt_ids) :]
        gen_ids = [int(x) for x in gen_tensor.tolist()]
        content = self._tokenizer.decode(gen_ids, skip_special_tokens=True)

        stopped_by_eos = bool(gen_ids) and gen_ids[-1] in self._stop_ids
        finish_reason = (
            "length"
            if len(gen_ids) >= request.max_tokens and not stopped_by_eos
            else "stop"
        )
        return ChatResponse(
            content=content,
            finish_reason=finish_reason,
            prompt_tokens=len(prompt_ids),
            completion_tokens=len(gen_ids),
            latency_ms=latency_ms,
            model_reported=self._model_label,
            cache_hit=False,
        )

    def close(self) -> None:
        """Release GPU weights and clear CUDA cache so sequential benchmarks never OOM."""
        self._model = None
        self._tokenizer = None
        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass


__all__ = ["TransformersExtractionBackend", "disable_incompatible_torchao"]
