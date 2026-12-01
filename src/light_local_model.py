"""Local instruction model used by LightRAG's native extraction pipeline."""
import asyncio
import json
import os
from pathlib import Path
import threading

from corpus import RefreshError, digest
from worker import network_denied_here


MODEL_ID = "Qwen/Qwen2.5-1.5B-Instruct"
REVISION = "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"
FILES = (
    "config.json", "generation_config.json", "tokenizer_config.json", "tokenizer.json",
    "vocab.json", "merges.txt", "model.safetensors", "LICENSE",
)
MAX_CONTEXT = 8192
MAX_NEW_TOKENS = 1024


def files_ready(path):
    return path.is_absolute() and all((path / name).is_file() and (path / name).stat().st_size
                                      for name in FILES)


def model_spec(config):
    try:
        spec = json.loads((config.runtime_root / "graph-model.json").read_text())
        path = Path(spec["path"])
        if spec["model_id"] != MODEL_ID or spec["revision"] != REVISION or not files_ready(path):
            raise ValueError()
        if spec.get("device", "auto") not in {"auto", "mps", "cpu"}:
            raise ValueError()
        return spec
    except (OSError, KeyError, TypeError, ValueError):
        raise RefreshError("graph_model_setup_needed") from None


def model_identity(config):
    spec = model_spec(config)
    return digest(json.dumps([spec["model_id"], spec["revision"], "greedy-v1",
                              MAX_CONTEXT, MAX_NEW_TOKENS]).encode())


def local_completion(config):
    """Return a serialized, lazy-loading callback with the SDK's prompt interface."""
    spec = model_spec(config)
    if not network_denied_here():
        raise RefreshError("network_denial_required")
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")
    import torch
    from lightrag.utils import TruncatedResponse
    from transformers import AutoModelForCausalLM, AutoTokenizer

    device = spec.get("device", "auto")
    if device == "auto":
        device = "mps" if torch.backends.mps.is_available() else "cpu"
    if device == "mps" and not torch.backends.mps.is_available():
        raise RefreshError("graph_model_device_unavailable")
    model = tokenizer = None
    lock = threading.Lock()

    def generate(messages, budget):
        nonlocal model, tokenizer
        # A cancelled async caller can leave its generation thread running.
        # Keep the lock in that thread until the model has actually finished.
        with lock, torch.inference_mode():
            if model is None:
                options = dict(local_files_only=True, trust_remote_code=False)
                tokenizer = AutoTokenizer.from_pretrained(spec["path"], **options)
                model = AutoModelForCausalLM.from_pretrained(
                    spec["path"], **options, use_safetensors=True,
                    dtype=torch.float16 if device == "mps" else torch.float32,
                ).to(device).eval()
            inputs = tokenizer.apply_chat_template(messages, add_generation_prompt=True,
                                                   tokenize=True, return_dict=True,
                                                   return_tensors="pt").to(device)
            prompt_length = inputs["input_ids"].shape[-1]
            if prompt_length + budget > MAX_CONTEXT:
                raise RefreshError("graph_model_context_exceeded")
            output = model.generate(**inputs, max_new_tokens=budget, do_sample=False,
                                    pad_token_id=tokenizer.pad_token_id)
            tokens = output[0, prompt_length:].tolist()
            text = tokenizer.decode(tokens, skip_special_tokens=True).strip()
            if not text:
                raise RefreshError("graph_model_empty_response")
            eos = model.generation_config.eos_token_id
            if len(tokens) == budget and tokens[-1] not in (eos if isinstance(eos, list) else [eos]):
                return TruncatedResponse(text)
            return text

    async def complete(prompt, system_prompt=None, history_messages=None,
                       max_tokens=None, **kwargs):
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.extend(history_messages or [])
        messages.append({"role": "user", "content": prompt})
        budget = min(max_tokens or MAX_NEW_TOKENS, MAX_NEW_TOKENS)
        return await asyncio.to_thread(generate, messages, budget)

    return complete
