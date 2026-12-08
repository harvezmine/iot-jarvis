import asyncio

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import main
from app.pipeline import Turn
from app.providers.llm import thinking_for
from app.store import Store

DEVICE = {"X-Device-Key": "dev-secret"}
ADMIN = {"Authorization": "Bearer admin-secret"}


class FakeBrain:
    def __init__(self, deltas, fail=None):
        self.deltas, self.fail, self.calls = deltas, fail, []

    def set_primary_model(self, model):
        pass

    async def stream(self, system, messages, result):
        self.calls.append(messages)
        result.model = "fake-claude"
        result.ttft_ms = 5
        for d in self.deltas:
            await asyncio.sleep(0)
            result.text += d
            yield d
        if self.fail:
            raise RuntimeError(self.fail)


class EchoTTS:
    """Returns the text's bytes padded to even length, so order is checkable."""

    name = "echo"
    available = True

    async def synth(self, text, prev, s):
        data = text.encode()
        yield data + (b" " if len(data) % 2 else b"")


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = Store(tmp_path / "t.db")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main.assistant, "store", store)
    monkeypatch.setattr(main.assistant, "_canned", {})
    main.assistant.tts.providers = {"echo": EchoTTS()}
    main.assistant.tts.benched_until = {}
    store.put_settings({"tts_providers": "echo"})
    with TestClient(main.app) as c:
        yield c, store


def speech_pcm() -> bytes:
    t = np.arange(16000) / 16000
    sig = np.concatenate([np.zeros(4000), 0.3 * np.sin(2 * np.pi * 220 * t), np.zeros(4000)])
    return (sig * 32767).astype("<i2").tobytes()


def test_auth_required(client):
    c, _ = client
    assert c.post("/v1/converse", content=b"x").status_code == 401
    assert c.post("/v1/converse", content=b"x", headers={"X-Device-Key": "nope"}).status_code == 401
    assert c.get("/v1/turns", headers=DEVICE).status_code == 401  # devices can't read the whole log
    assert c.get("/v1/turns", headers=ADMIN).status_code == 200


def test_text_turn_streams_chunks_in_order_and_remembers(client, monkeypatch):
    c, store = client
    brain = FakeBrain(["Jakarta itu ibu kota Indonesia, ", "dan kotanya ramai banget. ", "Mau tahu lagi?"])
    monkeypatch.setattr(main.assistant, "brain", brain)
    r = c.post("/v1/converse", content="Apa ibu kota Indonesia?".encode(), headers={**DEVICE, "Content-Type": "text/plain"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/L16")
    spoken = r.content.decode().replace("  ", " ")
    assert spoken.index("Jakarta") < spoken.index("ramai") < spoken.index("Mau tahu")

    turn = c.get(f"/v1/turns/{r.headers['x-turn-id']}", headers=DEVICE).json()
    assert turn["status"] == "ok"
    assert turn["reply"].startswith("Jakarta itu ibu kota")
    assert turn["tts_provider"] == "echo"
    assert "first_audio_ms" in turn["timings"]

    # second turn sees the first exchange as history
    c.post("/v1/converse", content=b"Terus?", headers={**DEVICE, "Content-Type": "text/plain"})
    assert [m["role"] for m in brain.calls[1]] == ["user", "assistant", "user"]
    assert store.history("esp32-test", 10, 8)[0]["content"] == "Apa ibu kota Indonesia?"


def test_silence_gets_canned_reply_without_stt(client, monkeypatch):
    c, _ = client

    def boom(*a, **k):
        raise AssertionError("STT must not run on silence")

    monkeypatch.setattr(main.assistant, "stt", boom)
    r = c.post("/v1/converse", content=b"\x00\x00" * 16000, headers={**DEVICE, "Content-Type": "audio/L16; rate=16000"})
    assert r.status_code == 200 and b"kedengeran" in r.content
    assert r.headers["x-transcript"] == ""


def test_audio_turn_uses_stt_and_sends_transcript_header(client, monkeypatch):
    c, _ = client

    class FakeSTT:
        async def transcribe(self, wav):
            assert wav[:4] == b"RIFF"
            from app.providers.stt import Transcript
            return Transcript(text="Halo Jarvis", model="fake-stt", ms=10)

    monkeypatch.setattr(main.assistant, "stt", lambda s: FakeSTT())
    monkeypatch.setattr(main.assistant, "brain", FakeBrain(["Halo juga! Ada apa?"]))
    r = c.post("/v1/converse", content=speech_pcm(), headers={**DEVICE, "Content-Type": "audio/L16; rate=16000"})
    assert r.headers["x-transcript"] == "Halo%20Jarvis"
    assert b"Halo juga" in r.content


def test_llm_failure_speaks_error_line(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(main.assistant, "brain", FakeBrain([], fail="down"))
    r = c.post("/v1/converse", content=b"Halo", headers={**DEVICE, "Content-Type": "text/plain"})
    assert b"gangguan" in r.content
    turn = c.get(f"/v1/turns/{r.headers['x-turn-id']}", headers=ADMIN).json()
    assert turn["status"] == "error" and "down" in turn["error"]


def test_too_long_recording_rejected(client):
    c, _ = client
    big = b"\x00" * (31 * 16000 * 2 + 5000)
    r = c.post("/v1/converse", content=big, headers={**DEVICE, "Content-Type": "audio/L16; rate=16000"})
    assert r.status_code == 413


def test_settings_roundtrip(client):
    c, _ = client
    r = c.put("/v1/settings", json={"tts_edge_voice": "id-ID-ArdiNeural", "speech_rate": "1.1", "admin_key": "hack"}, headers=ADMIN)
    assert r.status_code == 200
    eff = c.get("/v1/settings", headers=ADMIN).json()["effective"]
    assert eff["tts_edge_voice"] == "id-ID-ArdiNeural" and eff["speech_rate"] == 1.1
    assert "admin_key" not in str(eff)


def test_history_respects_idle_gap(tmp_path):
    store = Store(tmp_path / "h.db")
    store.add_exchange("d", "lama", "jawaban lama")
    store._exec("UPDATE messages SET created_at = created_at - 3600")
    store.add_exchange("d", "baru", "jawaban baru")
    assert [m["content"] for m in store.history("d", idle_minutes=10, max_turns=8)] == ["baru", "jawaban baru"]


def test_thinking_settings_per_model():
    assert thinking_for("anthropic/claude-haiku-5.5") == {"thinking": {"type": "disabled"}}
    assert thinking_for("anthropic/claude-sonnet-5.5") == {"thinking": {"type": "between_tools"}}
    assert thinking_for("anthropic/claude-opus-5.5") == {"output_config": {"effort": "low"}}


def test_turn_row_dedupes_providers():
    t = Turn(device_id="d")
    t.tts_used = ["echo", "echo", "edge"]
    assert t.as_row()["tts_provider"] == "echo,edge"


def test_served_under_base_path_and_at_root(client, monkeypatch):
    c, _ = client
    r = c.get("/jarvis", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/jarvis/"
    assert c.get("/jarvis/").headers["content-type"].startswith("text/html")
    assert c.get("/jarvis/static/app.js").status_code == 200
    assert c.get("/jarvis/healthz").json() == {"ok": True}
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/jarvisx/healthz").status_code == 404
    monkeypatch.setattr(main.assistant, "brain", FakeBrain(["Halo juga."]))
    r = c.post("/jarvis/v1/converse", content=b"Halo", headers={**DEVICE, "Content-Type": "text/plain"})
    assert r.status_code == 200 and r.content.strip() == b"Halo juga."
