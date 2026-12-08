"""Input audio handling: decode, clean up, detect speech, re-encode for STT.

Everything is 16-bit mono PCM. The ESP32 sends raw little-endian PCM at
16 kHz (Content-Type: audio/L16; rate=16000); the web simulator sends the
same, and WAV uploads are accepted too.
"""

from __future__ import annotations

import io
import re
import wave
from dataclasses import dataclass

import numpy as np

FRAME_MS = 20


class AudioError(ValueError):
    pass


def parse_rate(content_type: str, default: int) -> int:
    match = re.search(r"rate=(\d+)", content_type or "")
    return int(match.group(1)) if match else default


def decode(body: bytes, content_type: str, default_rate: int = 16000) -> tuple[np.ndarray, int]:
    """Return (int16 mono samples, sample_rate)."""
    if body[:4] == b"RIFF" and body[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(body)) as w:
                if w.getsampwidth() != 2:
                    raise AudioError("only 16-bit WAV is supported")
                rate, channels = w.getframerate(), w.getnchannels()
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        except wave.Error as exc:
            raise AudioError(f"bad WAV: {exc}") from exc
        if channels > 1:
            pcm = pcm[: len(pcm) - len(pcm) % channels].reshape(-1, channels).mean(axis=1).astype(np.int16)
        return pcm, rate
    if len(body) % 2:
        body = body[:-1]
    return np.frombuffer(body, dtype="<i2"), parse_rate(content_type, default_rate)


def resample(pcm: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or len(pcm) == 0:
        return pcm
    n = int(round(len(pcm) * dst / src))
    x = np.linspace(0, len(pcm) - 1, n)
    return np.interp(x, np.arange(len(pcm)), pcm.astype(np.float32)).astype(np.int16)


@dataclass
class SpeechInfo:
    pcm: np.ndarray  # trimmed + normalized
    rate: int
    input_ms: int
    speech_ms: int
    peak_dbfs: float

    @property
    def has_speech(self) -> bool:
        return self.speech_ms >= 250


def _dbfs(value: float) -> float:
    return 20 * np.log10(max(value, 1e-9) / 32768.0)


def prepare(pcm: np.ndarray, rate: int) -> SpeechInfo:
    """Remove DC, find speech by frame energy, trim silence, normalize level."""
    input_ms = int(len(pcm) * 1000 / rate) if rate else 0
    if len(pcm) < rate // 10:
        return SpeechInfo(pcm=pcm[:0], rate=rate, input_ms=input_ms, speech_ms=0, peak_dbfs=-120.0)

    x = pcm.astype(np.float32)
    x -= x.mean()  # cheap MEMS mics (INMP441) carry a DC offset

    frame = max(1, rate * FRAME_MS // 1000)
    n_frames = len(x) // frame
    frames = x[: n_frames * frame].reshape(n_frames, frame)
    rms = np.sqrt((frames**2).mean(axis=1) + 1e-9)

    # Adaptive threshold: ~10 dB above the noise floor, but never more than
    # 20 dB below the loudest frame (when someone talks from the first to the
    # last frame, the "floor" is speech itself), and never below -55 dBFS.
    # Erring towards "speech" only costs an STT call; the reverse drops words.
    noise_floor = float(np.percentile(rms, 15))
    threshold = max(min(noise_floor * 3.0, float(rms.max()) * 0.1), 32768.0 * 10 ** (-55 / 20))
    voiced = rms > threshold

    # Ignore isolated blips (clicks, button noise): need 3+ consecutive frames.
    kernel = np.convolve(voiced.astype(int), np.ones(3, dtype=int), mode="same")
    voiced &= kernel >= 2
    speech_ms = int(voiced.sum() * FRAME_MS)

    peak = float(np.abs(x).max())
    if speech_ms == 0:
        return SpeechInfo(pcm=pcm[:0], rate=rate, input_ms=input_ms, speech_ms=0, peak_dbfs=_dbfs(peak))

    idx = np.flatnonzero(voiced)
    pad = 300 // FRAME_MS
    start = max(0, idx[0] - pad) * frame
    end = min(n_frames, idx[-1] + 1 + pad) * frame
    y = x[start:end]

    # Normalize: bring speech peak near -3 dBFS, cap gain so noise isn't blown up.
    seg_peak = float(np.abs(y).max()) or 1.0
    gain = min((32768.0 * 10 ** (-3 / 20)) / seg_peak, 30.0)
    y = np.clip(y * gain, -32768, 32767).astype(np.int16)
    return SpeechInfo(pcm=y, rate=rate, input_ms=input_ms, speech_ms=speech_ms, peak_dbfs=_dbfs(peak))


def to_wav(pcm: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.astype("<i2").tobytes())
    return buf.getvalue()


def scale_pcm(chunk: bytes, gain: float) -> bytes:
    if gain == 1.0 or not chunk:
        return chunk
    a = np.frombuffer(chunk[: len(chunk) - len(chunk) % 2], dtype="<i2").astype(np.float32) * gain
    return np.clip(a, -32768, 32767).astype("<i2").tobytes()
