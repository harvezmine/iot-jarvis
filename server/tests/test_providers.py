import asyncio
import base64
import json

import httpx2 as httpx
import pytest

from app.config import Settings
from app.providers.stt import OpenRouterSTT, STTError
from app.providers.tts import OpenAIAudioTTS, TTSError, TTSRejected, TTSRouter

S = Settings(tts_providers=["a", "b"])


def sse(events: list[dict]) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events] + ["data: [DONE]\n\n"]
    return "".join(lines).encode()


def ev(transcript: str = "", audio: bytes = b"") -> dict:
    a = {}
    if transcript:
        a["transcript"] = transcript
    if audio:
        a["data"] = base64.b64encode(audio).decode()
    return {"choices": [{"delta": {"audio": a}}]}


def audio_tts(events: list[dict], status: int = 200) -> OpenAIAudioTTS:
    transport = httpx.MockTransport(lambda req: httpx.Response(status, content=sse(events) if status == 200 else b'{"error":"x"}'))
    return OpenAIAudioTTS(httpx.AsyncClient(transport=transport), "k")


async def collect(agen) -> bytes:
    return b"".join([c async for c in agen])


# ------------------------------------------------------------------ openai_audio guard

async def test_guard_passes_verbatim_reading_and_releases_held_audio():
    events = [ev("Lub"), ev(audio=b"\x01\x00" * 10), ev("ang hitam"), ev(" itu"), ev(audio=b"\x02\x00" * 10)]
    out = await collect(audio_tts(events).synth("Lubang hitam itu besar.", "", S))
    assert out == b"\x01\x00" * 10 + b"\x02\x00" * 10


async def test_guard_rejects_preamble_before_any_audio_leaks():
    events = [ev("Tentu, "), ev("saya akan "), ev(audio=b"\x01\x00" * 50), ev("ucapkan.")]
    tts = audio_tts(events)
    got = []
    with pytest.raises(TTSRejected):
        async for pcm in tts.synth("Lubang hitam itu besar.", "", S):
            got.append(pcm)
    assert got == []  # nothing reached the speaker


async def test_guard_handles_one_word_line():
    out = await collect(audio_tts([ev("Oke!"), ev(audio=b"\x05\x00" * 4)]).synth("Oke!", "", S))
    assert out == b"\x05\x00" * 4


async def test_guard_rejects_one_word_line_that_became_an_answer():
    with pytest.raises(TTSRejected):
        await collect(audio_tts([ev("Baiklah, "), ev(audio=b"\x05\x00" * 4)]).synth("Oke!", "", S))


async def test_guard_cuts_overrun():
    events = [ev("Halo semua. "), ev(audio=b"\x01\x00")] + [ev("tambahan kata lain "), ev(audio=b"\x02\x00")] * 6
    out = await collect(audio_tts(events).synth("Halo semua.", "", S))
    assert out.count(b"\x02\x00") < 6


async def test_auth_error_is_hard():
    with pytest.raises(TTSError) as err:
        await collect(audio_tts([], status=402).synth("Halo.", "", S))
    assert err.value.hard


# ------------------------------------------------------------------ router

class FakeTTS:
    def __init__(self, name, chunks=(b"\x01\x00",), fail=None, hard=False, fail_after=None):
        self.name, self.chunks, self.fail, self.hard, self.fail_after = name, chunks, fail, hard, fail_after
        self.available = True
        self.calls = 0

    async def synth(self, text, prev, s):
        self.calls += 1
        for i, c in enumerate(self.chunks):
            if self.fail_after is not None and i == self.fail_after:
                raise TTSError("mid-stream", hard=self.hard)
            yield c
        if self.fail:
            raise TTSError(self.fail, hard=self.hard)


async def test_router_falls_back_and_benches_hard_failures():
    a = FakeTTS("a", chunks=(), fail="billing", hard=True)
    b = FakeTTS("b", chunks=(b"\x07\x00",))
    router = TTSRouter([a, b])
    used = []
    assert await collect(router.synth("hi", "", S, used)) == b"\x07\x00"
    assert used == ["b"]
    assert router.chain(S) == ["b"]  # 'a' is benched
    await collect(router.synth("hi", "", S, used))
    assert a.calls == 1


async def test_router_does_not_repeat_after_partial_audio():
    a = FakeTTS("a", chunks=(b"\x01\x00", b"\x02\x00"), fail_after=1)
    b = FakeTTS("b")
    used = []
    out = await collect(TTSRouter([a, b]).synth("hi", "", S, used))
    assert out == b"\x01\x00" and b.calls == 0 and used == ["a(partial)"]


async def test_router_keeps_samples_aligned():
    a = FakeTTS("a", chunks=(b"\x01", b"\x00\x02", b"\x00"))
    out = [c async for c in TTSRouter([a]).synth("hi", "", S, [])]
    assert all(len(c) % 2 == 0 for c in out) and b"".join(out) == b"\x01\x00\x02\x00"


# ------------------------------------------------------------------ STT hedging

class ScriptedSTT(OpenRouterSTT):
    def __init__(self, script, **kw):
        super().__init__(None, "k", kw.get("models", ["m1", "m2"]), kw.get("hedge", 0.05), "Jarvis")
        self.script = list(script)
        self.started = []

    async def _one(self, model, b64):
        self.started.append(model)
        delay, result = self.script.pop(0)
        await asyncio.sleep(delay)
        if isinstance(result, Exception):
            raise result
        return result


async def test_stt_hedges_slow_request_with_same_model():
    stt = ScriptedSTT([(0.5, "lambat"), (0.01, "cepat")])
    r = await stt.transcribe(b"wav")
    assert r.text == "cepat" and stt.started == ["m1", "m1"]


async def test_stt_moves_to_next_model_on_error():
    stt = ScriptedSTT([(0.0, STTError("boom")), (0.0, "dari m2")], hedge=5)
    r = await stt.transcribe(b"wav")
    assert (r.text, r.model) == ("dari m2", "m2")


async def test_stt_empty_on_silence_marker():
    assert (await ScriptedSTT([(0.0, "<kosong>")]).transcribe(b"wav")).text == ""


async def test_stt_all_fail():
    with pytest.raises(STTError):
        await ScriptedSTT([(0.0, STTError("a")), (0.0, STTError("b"))], hedge=5).transcribe(b"wav")
