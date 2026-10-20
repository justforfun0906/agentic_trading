"""Thin async client for Qwen over an OpenAI-compatible endpoint.

DashScope (Alibaba Model Studio), OpenRouter and most Qwen hosts expose the OpenAI
chat-completions API, so one client covers them all; switch hosts via .env only.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from openai import AsyncOpenAI

try:
    from opencc import OpenCC

    _s2twp = OpenCC("s2twp")
except ImportError:  # conversion is optional for the smoke test
    _s2twp = None


@dataclass(frozen=True)
class QwenConfig:
    api_key: str
    base_url: str
    model: str
    temperature: float
    max_tokens: int
    system_prompt: str
    to_traditional: bool

    @classmethod
    def from_env(cls) -> "QwenConfig":
        api_key = os.environ.get("QWEN_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("QWEN_API_KEY is not set (see discord_bot/.env.example)")
        return cls(
            api_key=api_key,
            base_url=os.environ.get(
                "QWEN_BASE_URL", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
            ),
            model=os.environ.get("QWEN_MODEL", "qwen-plus"),
            temperature=float(os.environ.get("QWEN_TEMPERATURE", "0")),
            max_tokens=int(os.environ.get("QWEN_MAX_TOKENS", "1500")),
            system_prompt=os.environ.get(
                "QWEN_SYSTEM_PROMPT", "你是一位專業的台股研究助理。請以繁體中文（台灣用語）簡潔回答。"
            ),
            to_traditional=os.environ.get("QWEN_TO_TRADITIONAL", "1") == "1",
        )


@dataclass
class Reply:
    text: str
    input_tokens: int
    output_tokens: int


class QwenClient:
    def __init__(self, cfg: QwenConfig):
        self.cfg = cfg
        self._client = AsyncOpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=120)

    async def chat(self, messages: list[dict]) -> Reply:
        """`messages` is the conversation without the system prompt; it is prepended here."""
        resp = await self._client.chat.completions.create(
            model=self.cfg.model,
            messages=[{"role": "system", "content": self.cfg.system_prompt}, *messages],
            temperature=self.cfg.temperature,
            max_tokens=self.cfg.max_tokens,
        )
        text = resp.choices[0].message.content or ""
        if self.cfg.to_traditional and _s2twp is not None:
            text = _s2twp.convert(text)
        usage = resp.usage
        return Reply(
            text=text,
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
        )
