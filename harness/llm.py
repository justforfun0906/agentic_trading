"""Async Qwen client (OpenAI-compatible) with tool calling, retries and usage accounting."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

import openai
from openai import AsyncOpenAI

from .config import env, settings

log = logging.getLogger(__name__)

try:
    from opencc import OpenCC

    _s2twp = OpenCC("s2twp").convert
except ImportError:
    _s2twp = None


def to_traditional(obj):
    """Recursively convert strings to Traditional Chinese (Taiwan phrasing). ASCII is untouched."""
    if _s2twp is None or not settings()["llm"].get("to_traditional", True):
        return obj
    if isinstance(obj, str):
        # s2twp writes 臺; official stock names (台積電, 台光電…) and common usage use 台
        return _s2twp(obj).replace("臺", "台")
    if isinstance(obj, list):
        return [to_traditional(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_traditional(v) for k, v in obj.items()}
    return obj


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0

    def add(self, other: "Usage"):
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.calls += other.calls


@dataclass
class Completion:
    message: dict                      # assistant message, ready to append to the history
    content: str
    tool_calls: list[dict] = field(default_factory=list)   # [{id, name, arguments(str)}]
    usage: Usage = field(default_factory=Usage)


class LLM:
    def __init__(self):
        cfg = settings()["llm"]
        self.cfg = cfg
        self.client = AsyncOpenAI(api_key=env("QWEN_API_KEY"), base_url=cfg["base_url"],
                                  timeout=cfg.get("request_timeout_s", 180))
        self._sem: asyncio.Semaphore | None = None

    def model_of(self, tier: str) -> str:
        return self.cfg["tiers"][tier]["model"]

    async def complete(self, tier: str, messages: list[dict], tools: list[dict] | None = None,
                       tool_choice: str | dict | None = None) -> Completion:
        t = self.cfg["tiers"][tier]
        kwargs = dict(model=t["model"], messages=messages, temperature=self.cfg.get("temperature", 0))
        if t.get("extra_body"):
            kwargs["extra_body"] = t["extra_body"]
        if tools:
            kwargs["tools"] = tools
            kwargs["parallel_tool_calls"] = True
            if tool_choice:
                kwargs["tool_choice"] = tool_choice

        if self._sem is None:  # created lazily so it binds to the running event loop
            self._sem = asyncio.Semaphore(self.cfg.get("max_concurrent_requests", 12))
        for attempt in range(self.cfg.get("max_retries", 3) + 1):
            try:
                async with self._sem:
                    resp = await self.client.chat.completions.create(**kwargs)
                break
            except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError,
                    openai.InternalServerError) as e:
                if attempt >= self.cfg.get("max_retries", 3):
                    raise
                wait = min(2 ** attempt * 3, 60)
                log.warning("LLM %s failed (%s), retry in %ss", t["model"], type(e).__name__, wait)
                await asyncio.sleep(wait)

        msg = resp.choices[0].message
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments or "{}"}
                 for c in (msg.tool_calls or [])]
        history_msg = {"role": "assistant", "content": msg.content or ""}
        if calls:
            history_msg["tool_calls"] = [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in calls]
        u = resp.usage
        return Completion(message=history_msg, content=msg.content or "", tool_calls=calls,
                          usage=Usage(u.prompt_tokens if u else 0, u.completion_tokens if u else 0, 1))
