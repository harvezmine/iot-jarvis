"""Text-to-speech providers. All of them yield raw PCM: s16le, mono, 24 kHz.

openai_audio  gpt-audio-mini via OpenRouter. Most natural voice we can reach
              with the available keys (~0.75 s to first audio). It is a chat
              model, so a guard checks the streamed transcript (which arrives
              before the audio) and rejects the chunk if the model starts
              saying something other than the requested line.
edge          Microsoft Edge neural voices (id-ID Gadis/Ardi). Free, always
              verbatim, ~0.4 s to first audio from the server.
elevenlabs    Best quality; needs a paid-up ElevenLabs account.

TTSRouter tries providers in the configured order, falls back on failure, and
benches a provider for a while after auth/billing errors.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import time
from collections.abc import AsyncIterator

import edge_tts
import httpx2 as httpx

from ..config import Settings
from ..prompts import TTS_USER_TURN, tts_script_prompt
from ..text import same_word, words

log = logging.getLogger("jarvis.tts")

SAMPLE_RATE = 24000
BYTES_PER_SECOND = SAMPLE_RATE * 2

OPENAI_VOICES = ["sage", "coral", "shimmer", "ballad", "alloy", "ash", "echo", "verse", "marin", "cedar"]
EDGE_VOICES = [
    "id-ID-GadisNeural",
    "id-ID-ArdiNeural",
    "en-US-AvaMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "en-US-AndrewMultilingualNeural",
    "en-US-BrianMultilingualNeural",
]


class TTSError(RuntimeError):
    def __init__(self, message: str, hard: bool = False):
        super().__init__(message)
        self.hard = hard  # auth/billing problem: bench the provider


class TTSRejected(TTSError):
    """The audio model did not say the requested line."""


# --------------------------------------------------------------------- openai_audio


class OpenAIAudioTTS:
    name = "openai_audio"
    URL = "https://openrouter.ai/api/v1/chat/completions"
    HOLD_LIMIT_BYTES = BYTES_PER_SECOND * 3  # release held audio if the transcript lags this much

    def __init__(self, http: httpx.AsyncClient, api_key: str):
        self.http = http
        self.api_key = api_key

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    async def synth(self, text: str, prev_text: str, s: Settings) -> AsyncIterator[bytes]:
        body = {
            "model": s.tts_openai_model,
            "stream": True,
            "modalities": ["text", "audio"],
            "audio": {"voice": s.tts_openai_voice, "format": "pcm16"},
            "messages": [
                {"role": "system", "content": tts_script_prompt(text)},
                {"role": "user", "content": TTS_USER_TURN},
            ],
        }
        expected = words(text)
        need = min(2, len(expected))
        transcript = ""
        held = bytearray()
        verified = False

        async with self.http.stream(
            "POST", self.URL, headers={"Authorization": f"Bearer {self.api_key}"}, json=body, timeout=httpx.Timeout(20, connect=5)
        ) as r:
            if r.status_code != 200:
                detail = (await r.aread())[:300]
                raise TTSError(f"HTTP {r.status_code}: {detail!r}", hard=r.status_code in (401, 402, 403))
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if "error" in event:
                    raise TTSError(f"stream error: {str(event['error'])[:200]}")
                audio = ((event.get("choices") or [{}])[0].get("delta") or {}).get("audio") or {}
                if audio.get("transcript"):
                    transcript += audio["transcript"]
                pcm = base64.b64decode(audio["data"]) if audio.get("data") else b""

                if not verified:
                    said = words(transcript)
                    complete = said if transcript[-1:].isspace() or not transcript[-1:].isalnum() else said[:-1]
                    k = min(len(complete), need)
                    if any(not same_word(a, b) for a, b in zip(complete[:k], expected[:k])):
                        raise TTSRejected(f"model said {transcript[:60]!r} instead of {text[:40]!r}")
                    if need and k >= need:
                        verified = True
                    elif len(held) + len(pcm) > self.HOLD_LIMIT_BYTES:
                        verified = True  # transcript lagging; trust it rather than stall
                    if verified and held:
                        yield bytes(held)
                        held.clear()

                if pcm:
                    if verified:
                        yield pcm
                    else:
                        held += pcm

                if verified and len(words(transcript)) > len(expected) + 4:
                    log.warning("openai_audio overran the line, cutting: %r", transcript[-80:])
                    break

        if not verified:
            said = words(transcript)
            if held and (not said or all(same_word(a, b) for a, b in zip(said[:need], expected[:need]))):
                yield bytes(held)
            elif held or said:
                raise TTSRejected(f"model said {transcript[:60]!r} instead of {text[:40]!r}")
            else:
                raise TTSError("no audio returned")


# --------------------------------------------------------------------- edge


class EdgeTTS:
    name = "edge"

    def __init__(self):
        self.ffmpeg = shutil.which("ffmpeg")

    @property
    def available(self) -> bool:
        return self.ffmpeg is not None

    async def synth(self, text: str, prev_text: str, s: Settings) -> AsyncIterator[bytes]:
        rate = f"{int(round((s.speech_rate - 1.0) * 100)):+d}%"
        communicate = edge_tts.Communicate(text, s.tts_edge_voice, rate=rate)
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-probesize", "32",
            "-analyzeduration", "0", "-f", "mp3", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )

        async def feed() -> int:
            sent = 0
            try:
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        proc.stdin.write(chunk["data"])
                        await proc.stdin.drain()
                        sent += len(chunk["data"])
            finally:
                proc.stdin.close()
            return sent

        feeder = asyncio.create_task(feed())
        try:
            while data := await proc.stdout.read(8192):
                yield data
            if await feeder == 0:
                raise TTSError("edge returned no audio")
        except edge_tts.exceptions.NoAudioReceived as exc:
            raise TTSError(f"edge: {exc}") from exc
        finally:
            feeder.cancel()
            if proc.returncode is None:
                proc.kill()
            await proc.wait()


# --------------------------------------------------------------------- elevenlabs


class ElevenLabsTTS:
    name = "elevenlabs"
    URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream"

    def __init__(self, http: httpx.AsyncClient, api_key: str):
        self.http = http
        self.api_key = api_key

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    async def synth(self, text: str, prev_text: str, s: Settings) -> AsyncIterator[bytes]:
        body = {
            "text": text,
            "model_id": s.tts_eleven_model,
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.8,
                "style": 0.0,
                "use_speaker_boost": True,
                "speed": max(0.7, min(1.2, s.speech_rate)),
            },
        }
        if prev_text:
            body["previous_text"] = prev_text[-300:]  # keeps intonation continuous across chunks
        if "v2_5" in s.tts_eleven_model:
            body["language_code"] = "id"
        async with self.http.stream(
            "POST",
            self.URL.format(voice=s.tts_eleven_voice),
            params={"output_format": f"pcm_{SAMPLE_RATE}"},
            headers={"xi-api-key": self.api_key},
            json=body,
            timeout=httpx.Timeout(20, connect=5),
        ) as r:
            if r.status_code != 200:
                detail = (await r.aread())[:300]
                raise TTSError(f"HTTP {r.status_code}: {detail!r}", hard=r.status_code in (401, 402, 403))
            async for data in r.aiter_bytes():
                yield data

    async def voices(self) -> list[dict]:
        r = await self.http.get("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": self.api_key}, timeout=10)
        r.raise_for_status()
        out = []
        for v in r.json().get("voices", []):
            langs = [x.get("language") for x in (v.get("verified_languages") or [])]
            out.append({"id": v["voice_id"], "name": v["name"], "indonesian": "id" in langs})
        out.sort(key=lambda v: (not v["indonesian"], v["name"]))
        return out


# --------------------------------------------------------------------- router


class TTSRouter:
    BENCH_SECONDS = 600

    def __init__(self, providers: list):
        self.providers = {p.name: p for p in providers}
        self.benched_until: dict[str, float] = {}

    def chain(self, s: Settings) -> list[str]:
        now = time.monotonic()
        names = [n for n in s.tts_providers if n in self.providers and self.providers[n].available]
        ready = [n for n in names if self.benched_until.get(n, 0) <= now]
        return ready or names  # if everything is benched, try anyway

    def status(self, s: Settings) -> dict:
        now = time.monotonic()
        return {
            n: {
                "available": p.available,
                "benched_for_s": max(0, int(self.benched_until.get(n, 0) - now)),
                "in_chain": n in s.tts_providers,
            }
            for n, p in self.providers.items()
        }

    async def synth(self, text: str, prev_text: str, s: Settings, used: list[str], only: str | None = None) -> AsyncIterator[bytes]:
        """Yield PCM for `text`, trying providers in order. `used` collects who spoke."""
        chain = [only] if only else self.chain(s)
        errors = []
        for name in chain:
            provider = self.providers[name]
            emitted = False
            carry = b""
            try:
                async for pcm in provider.synth(text, prev_text, s):
                    pcm = carry + pcm
                    if len(pcm) % 2:  # keep 16-bit samples aligned
                        pcm, carry = pcm[:-1], pcm[-1:]
                    else:
                        carry = b""
                    if pcm:
                        emitted = True
                        yield pcm
                used.append(name)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any provider failure falls through to the next
                hard = isinstance(exc, TTSError) and exc.hard
                if hard:
                    self.benched_until[name] = time.monotonic() + self.BENCH_SECONDS
                errors.append(f"{name}: {exc}")
                log.warning("TTS %s failed (%s): %s", name, "benched" if hard else "soft", exc)
                if emitted:  # partial audio already went out; don't repeat the line
                    used.append(name + "(partial)")
                    return
        raise TTSError("; ".join(errors) or "no TTS provider available")
