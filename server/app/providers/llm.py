"""The brain: Claude through OpenRouter's Anthropic-compatible Messages API.

Uses the official `anthropic` SDK with base_url pointed at OpenRouter, so
switching to the Anthropic API directly is a config change. If the primary
fails before producing any text, the fallback endpoint (DeepSeek's
Anthropic-compatible API) answers instead.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import anthropic

log = logging.getLogger("jarvis.llm")


@dataclass
class LLMResult:
    model: str = ""
    text: str = ""
    ttft_ms: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str | None = None
    errors: list[str] = field(default_factory=list)


def thinking_for(model: str) -> dict:
    """Lowest-latency thinking setting each model accepts.

    Voice replies are short and conversational, so thinking stays off where
    the model allows it (Haiku accepts "disabled"; Sonnet 5.5 rejects it and
    takes "between_tools" instead). Other models: omit and use low effort.
    """
    m = model.lower()
    if "haiku" in m or "deepseek" in m:
        return {"thinking": {"type": "disabled"}}
    if "sonnet-5.5" in m or "sonnet-5-5" in m:
        return {"thinking": {"type": "between_tools"}}
    if m.startswith("anthropic/") or m.startswith("claude"):
        return {"output_config": {"effort": "low"}}
    return {}


class Brain:
    def __init__(self, primary: tuple[str, str, str], fallback: tuple[str, str, str] | None, max_tokens: int):
        """primary/fallback = (base_url, api_key, model)."""
        self.max_tokens = max_tokens
        self.endpoints = []
        for ep in (primary, fallback):
            if ep and ep[1]:
                base_url, key, model = ep
                client = anthropic.AsyncAnthropic(
                    base_url=base_url,
                    auth_token=key,
                    api_key=None,
                    max_retries=1,
                    timeout=anthropic.Timeout(30.0, connect=5.0, read=15.0),
                )
                self.endpoints.append((client, model))

    def set_primary_model(self, model: str) -> None:
        if self.endpoints:
            client, _ = self.endpoints[0]
            self.endpoints[0] = (client, model)

    async def stream(self, system: str, messages: list[dict], result: LLMResult) -> AsyncIterator[str]:
        """Yield text deltas; fills `result` as it goes."""
        if not self.endpoints:
            raise RuntimeError("no LLM endpoint configured (OPENROUTER_API_KEY missing)")
        last_exc: Exception | None = None
        for client, model in self.endpoints:
            t0 = time.perf_counter()
            produced = False
            try:
                async with client.messages.stream(
                    model=model,
                    max_tokens=self.max_tokens,
                    system=system,
                    messages=messages,
                    **thinking_for(model),
                ) as stream:
                    result.model = model
                    async for text in stream.text_stream:
                        if not produced:
                            result.ttft_ms = int((time.perf_counter() - t0) * 1000)
                            produced = True
                        result.text += text
                        yield text
                    final = await stream.get_final_message()
                    result.stop_reason = final.stop_reason
                    result.input_tokens = final.usage.input_tokens
                    result.output_tokens = final.usage.output_tokens
                return
            except (anthropic.APIConnectionError, anthropic.APIStatusError) as exc:
                last_exc = exc
                result.errors.append(f"{model}: {type(exc).__name__}: {str(exc)[:200]}")
                log.warning("LLM %s failed: %s", model, exc)
                if produced:  # can't splice two answers together
                    raise
        raise last_exc or RuntimeError("LLM failed")
