"""One conversational turn: transcript -> Claude (streamed) -> TTS (streamed).

Latency plan: Claude's reply is cut into speakable chunks as it streams
(first chunk at the first clause), each chunk goes to TTS as soon as it
exists, and up to two chunks synthesize ahead of playback. Audio is yielded
the moment the first PCM bytes arrive.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx2 as httpx

from . import prompts
from .config import Settings
from .providers.llm import Brain, LLMResult
from .providers.stt import OpenRouterSTT
from .providers.tts import BYTES_PER_SECOND, EdgeTTS, ElevenLabsTTS, OpenAIAudioTTS, TTSRouter
from .store import Store
from .text import SpeechChunker

log = logging.getLogger("jarvis.pipeline")

TTS_LOOKAHEAD = 2


@dataclass
class Turn:
    device_id: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: float = field(default_factory=time.time)
    t0: float = field(default_factory=time.perf_counter)  # request start
    t_input: float | None = None  # body received + transcribed
    status: str = "started"
    transcript: str = ""
    reply: str = ""
    stt_model: str | None = None
    llm_model: str | None = None
    tts_used: list[str] = field(default_factory=list)
    timings: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def mark(self, name: str, since: float | None = None) -> None:
        self.timings[name] = int((time.perf_counter() - (since if since is not None else self.t0)) * 1000)

    def as_row(self) -> dict:
        used = list(dict.fromkeys(self.tts_used))
        return {
            "id": self.id,
            "device_id": self.device_id,
            "created_at": self.created_at,
            "status": self.status,
            "transcript": self.transcript,
            "reply": self.reply,
            "stt_model": self.stt_model,
            "llm_model": self.llm_model,
            "tts_provider": ",".join(used) or None,
            "timings": self.timings,
            "error": "; ".join(self.errors)[:1000] or None,
        }


class Assistant:
    def __init__(self, base: Settings, store: Store):
        self.base = base
        self.store = store
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=5),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=120),
        )
        self.tts = TTSRouter([
            OpenAIAudioTTS(self.http, base.openrouter_api_key),
            EdgeTTS(),
            ElevenLabsTTS(self.http, base.elevenlabs_api_key),
        ])
        self.brain = Brain(
            primary=(base.llm_base_url, base.openrouter_api_key, base.llm_model),
            fallback=(base.llm_fallback_base_url, base.deepseek_api_key, base.llm_fallback_model) if base.deepseek_api_key else None,
            max_tokens=base.llm_max_tokens,
        )
        self._canned: dict[tuple, bytes] = {}

    async def aclose(self) -> None:
        await self.http.aclose()

    @property
    def settings(self) -> Settings:
        return self.base.with_overrides(self.store.get_settings())

    def stt(self, s: Settings) -> OpenRouterSTT:
        return OpenRouterSTT(self.http, s.openrouter_api_key, s.stt_models, s.stt_hedge_after_s, s.assistant_name)

    # ------------------------------------------------------------------ speaking

    async def canned(self, turn: Turn, line: str, status: str) -> AsyncIterator[bytes]:
        """Speak a fixed line (cached per voice setup), then save the turn."""
        s = self.settings
        key = (line, tuple(self.tts.chain(s)), s.tts_openai_voice, s.tts_edge_voice, s.tts_eleven_voice, s.speech_rate)
        turn.status = status
        turn.reply = line
        try:
            if key in self._canned:
                pcm = self._canned[key]
                turn.mark("first_audio_ms", turn.t_input)
                for i in range(0, len(pcm), 9600):
                    yield pcm[i : i + 9600]
            else:
                buf = bytearray()
                async for pcm in self.tts.synth(line, "", s, turn.tts_used):
                    if not buf:
                        turn.mark("first_audio_ms", turn.t_input)
                    buf += pcm
                    yield pcm
                if buf and not any("partial" in u for u in turn.tts_used):
                    self._canned[key] = bytes(buf)
        except asyncio.CancelledError:
            turn.status = "aborted"
            raise
        except Exception as exc:  # noqa: BLE001
            turn.errors.append(f"canned: {exc}")
        finally:
            turn.mark("total_ms", turn.t_input)
            self.store.save_turn(turn.as_row())

    async def respond(self, turn: Turn, user_text: str, s: Settings | None = None) -> AsyncIterator[bytes]:
        """Stream the spoken reply to `user_text`; record everything on `turn`."""
        s = s or self.settings
        self.brain.set_primary_model(s.llm_model)
        system = prompts.system_prompt(s.assistant_name, s.timezone, s.persona)
        history = self.store.history(turn.device_id, s.session_idle_minutes, s.history_turns)
        messages = history + [{"role": "user", "content": user_text}]
        llm = LLMResult()
        t_input = turn.t_input or time.perf_counter()

        chunks: asyncio.Queue[str | None] = asyncio.Queue()
        slots: asyncio.Queue[asyncio.Queue | None] = asyncio.Queue()
        synth_tasks: list[asyncio.Task] = []
        lookahead = asyncio.Semaphore(TTS_LOOKAHEAD)

        async def write_text() -> None:
            chunker = SpeechChunker()

            async def put(chunk: str) -> None:
                if "first_chunk_ms" not in turn.timings:
                    turn.mark("first_chunk_ms", t_input)
                await chunks.put(chunk)

            try:
                async for delta in self.brain.stream(system, messages, llm):
                    for chunk in chunker.feed(delta):
                        await put(chunk)
                for chunk in chunker.flush():
                    await put(chunk)
            finally:
                await chunks.put(None)

        async def synth_into(text: str, prev: str, out: asyncio.Queue) -> None:
            try:
                async for pcm in self.tts.synth(text, prev, s, turn.tts_used):
                    await out.put(pcm)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - skip the chunk, keep talking
                turn.errors.append(f"tts: {exc}")
                log.warning("chunk lost to TTS failure: %s", exc)
            finally:
                lookahead.release()
                await out.put(None)

        async def schedule() -> None:
            prev = ""
            try:
                while (chunk := await chunks.get()) is not None:
                    await lookahead.acquire()
                    out: asyncio.Queue = asyncio.Queue()
                    synth_tasks.append(asyncio.create_task(synth_into(chunk, prev, out)))
                    await slots.put(out)
                    prev = f"{prev} {chunk}".strip()
            finally:
                await slots.put(None)

        text_task = asyncio.create_task(write_text())
        sched_task = asyncio.create_task(schedule())
        audio_bytes = 0
        try:
            while (slot := await slots.get()) is not None:
                while (pcm := await slot.get()) is not None:
                    if audio_bytes == 0:
                        turn.mark("first_audio_ms", t_input)
                    audio_bytes += len(pcm)
                    yield pcm
            await text_task  # surface LLM errors
            turn.status = "ok"
            if audio_bytes == 0:  # empty answer or refusal
                turn.status = "refusal" if llm.stop_reason == "refusal" else "empty"
                line = "Maaf, aku nggak bisa bantu soal itu." if llm.stop_reason == "refusal" else prompts.ERROR
                async for pcm in self.tts.synth(line, "", s, turn.tts_used):
                    yield pcm
        except asyncio.CancelledError:
            turn.status = "aborted"  # client hung up or barged in
            raise
        except Exception as exc:  # noqa: BLE001
            turn.status = "error"
            turn.errors.append(f"llm: {exc}")
            log.exception("turn %s failed", turn.id)
            if audio_bytes == 0:
                try:
                    async for pcm in self.tts.synth(prompts.ERROR, "", s, turn.tts_used):
                        yield pcm
                except Exception as exc2:  # noqa: BLE001
                    turn.errors.append(f"tts(error line): {exc2}")
        finally:
            for task in (text_task, sched_task, *synth_tasks):
                task.cancel()
            turn.reply = llm.text.strip()
            turn.llm_model = llm.model
            turn.errors.extend(llm.errors)
            if llm.ttft_ms is not None:
                turn.timings["llm_ttft_ms"] = llm.ttft_ms
            turn.timings["llm_tokens"] = [llm.input_tokens, llm.output_tokens]
            turn.timings["audio_ms"] = int(audio_bytes * 1000 / BYTES_PER_SECOND)
            turn.mark("total_ms", t_input)
            if turn.reply and turn.status in ("ok", "aborted"):
                self.store.add_exchange(turn.device_id, user_text, turn.reply)
            self.store.save_turn(turn.as_row())
