"""Offline DeepSeek request token counting from pinned official assets."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from functools import lru_cache
from importlib import resources
from typing import Any

from bridle.logging.jsonl import log_event

TOKENIZER_JSON_SHA256 = "ecb6f9fc369894346f0511f4074ca75cee5cd5f3b06d02f1ba35fcd39f8e121d"
TOKENIZER_CONFIG_SHA256 = "144a6d92b6012baeb4f2ac41d48ed3458e758f977a0fb5caf75ff07698fc844c"
SUPPORTED_MODELS = frozenset({"deepseek-chat", "deepseek-reasoner", "deepseek-v4-flash"})
_ASSET_PACKAGE = "bridle.agent.memory.assets"
_TOKENIZER_FILE = "deepseek_v3_tokenizer.json"
_CONFIG_FILE = "deepseek_v3_tokenizer_config.json"


class DeepSeekTokenizerError(RuntimeError):
    """Raised when a request cannot be counted with the pinned tokenizer."""


def _verified_asset(name: str, expected_sha256: str) -> Any:
    asset = resources.files(_ASSET_PACKAGE).joinpath(name)
    payload = asset.read_bytes()
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if actual_sha256 != expected_sha256:
        raise DeepSeekTokenizerError(f"tokenizer_asset_hash_mismatch:{name}")
    return asset


@lru_cache(maxsize=1)
def _load_tokenizer() -> Any:
    try:
        from transformers import PreTrainedTokenizerFast
    except ImportError as exc:  # pragma: no cover - installation contract
        raise DeepSeekTokenizerError("tokenizer_runtime_unavailable") from exc

    tokenizer_asset = _verified_asset(_TOKENIZER_FILE, TOKENIZER_JSON_SHA256)
    config_asset = _verified_asset(_CONFIG_FILE, TOKENIZER_CONFIG_SHA256)
    config = json.loads(config_asset.read_text(encoding="utf-8"))
    tokenizer = PreTrainedTokenizerFast(
        tokenizer_file=str(tokenizer_asset),
        bos_token=config["bos_token"]["content"],
        eos_token=config["eos_token"]["content"],
        pad_token=config["pad_token"]["content"],
        clean_up_tokenization_spaces=False,
    )
    tokenizer.chat_template = config["chat_template"]
    log_event(
        "deepseek_tokenizer_loaded",
        "completed",
        detail={
            "asset_version": TOKENIZER_JSON_SHA256[:12],
            "supported_model_count": len(SUPPORTED_MODELS),
        },
    )
    return tokenizer


class DeepSeekRequestTokenizer:
    """Count full chat requests without contacting DeepSeek or Hugging Face."""

    def __init__(self, *, model: str) -> None:
        normalized = model.strip().casefold()
        if normalized not in SUPPORTED_MODELS:
            raise DeepSeekTokenizerError(f"tokenizer_model_unsupported:{model}")
        self.model = normalized

    def encode_request(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> list[int]:
        tokenizer = _load_tokenizer()
        try:
            template_messages: list[dict[str, Any]] = []
            for message in messages:
                normalized = dict(message)
                if not normalized.get("tool_calls"):
                    normalized.pop("tool_calls", None)
                template_messages.append(normalized)
            encoded_messages = tokenizer.apply_chat_template(
                template_messages,
                tokenize=True,
                add_generation_prompt=True,
            )
            message_ids = (
                encoded_messages["input_ids"]
                if isinstance(encoded_messages, Mapping)
                else encoded_messages
            )
            if message_ids and isinstance(message_ids[0], list):
                message_ids = message_ids[0]
            if not isinstance(message_ids, list):
                message_ids = list(message_ids)
            if not tools:
                return message_ids
            canonical_tools = json.dumps(
                tools,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            tool_ids = tokenizer.encode(
                "\n[available_tools]" + canonical_tools,
                add_special_tokens=False,
            )
            return [*message_ids, *tool_ids]
        except DeepSeekTokenizerError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize tokenizer failures
            raise DeepSeekTokenizerError("tokenizer_request_encode_failed") from exc

    def count_request(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> int:
        return len(self.encode_request(messages=messages, tools=tools))

    def count_messages(self, messages: list[dict[str, Any]]) -> int:
        return self.count_request(messages=messages, tools=[])
