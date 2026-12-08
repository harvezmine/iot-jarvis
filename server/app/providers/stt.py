"""Speech-to-text through OpenRouter audio-capable models (Gemini Flash Lite).

Benchmarked on Indonesian clips (incl. noisy, quiet, one-word commands):
gemini-3.5-flash-lite was 10/10 accurate at ~1.1 s and returns "<kosong>"
on silence. Requests are hedged: if the first model is slow, the next one
starts in parallel and the first good answer wins.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass

import httpx2 as httpx

from ..prompts import STT_PROMPT
from ..text import clean_transcript

log = logging.getLogger("jarvis.stt")
URL = "https://openrouter.ai/api/v1/chat/completions"


@dataclass
class Transcript:
    text: str
    model: str
    ms: int


class STTError(RuntimeError):
    pass


class OpenRouterSTT:
    def __init__(self, http: httpx.AsyncClient, api_key: str, models: list[str], hedge_after_s: float, assistant_name: str):
        self.http = http
        self.api_key = api_key
        self.models = models
        self.hedge_after_s = hedge_after_s
        self.prompt = STT_PROMPT.format(name=assistant_name)

    async def _one(self, model: str, b64_wav: str) -> str:
        body = {
            "model": model,
            "temperature": 0,
            "max_tokens": 300,
            "messages": [
                {"role": "system", "content": self.prompt},
                {"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": b64_wav, "format": "wav"}}]},
            ],
            "provider": {"sort": "latency"},
        }
        if model.startswith("google/"):
            body["reasoning"] = {"effort": "minimal"}
        r = await self.http.post(URL, headers={"Authorization": f"Bearer {self.api_key}"}, json=body, timeout=12)
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "choices" not in data:
            raise STTError(f"{model}: HTTP {r.status_code} {str(data)[:200]}")
        return data["choices"][0]["message"].get("content") or ""

    async def transcribe(self, wav: bytes) -> Transcript:
        """Primary model first; if it is slow, send the same request again
        (slow answers are usually queueing, so a duplicate tends to win);
        on errors, move down the model list."""
        if not self.api_key:
            raise STTError("OPENROUTER_API_KEY is not set")
        if not self.models:
            raise STTError("no STT model configured")
        b64 = base64.b64encode(wav).decode()
        t0 = time.perf_counter()
        pending: dict[asyncio.Task, str] = {}
        fallbacks = list(self.models[1:])
        errors: list[str] = []
        hedged = False

        def start(model: str) -> None:
            pending[asyncio.create_task(self._one(model, b64))] = model

        start(self.models[0])
        try:
            while pending:
                timeout = None if hedged else self.hedge_after_s
                done, _ = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    hedged = True
                    log.info("STT slow (>%.1fs): hedging", self.hedge_after_s)
                    start(self.models[0])
                    continue
                for task in done:
                    model = pending.pop(task)
                    if task.exception() is None:
                        text = clean_transcript(task.result())
                        return Transcript(text=text, model=model, ms=int((time.perf_counter() - t0) * 1000))
                    errors.append(str(task.exception()))
                    log.warning("STT failed: %s", task.exception())
                    if not pending and fallbacks:
                        start(fallbacks.pop(0))
        finally:
            for task in pending:
                task.cancel()
        raise STTError("; ".join(errors))
