import io
import wave

import numpy as np

from app import audio

RATE = 16000


def tone(seconds: float, amp: float, freq: float = 220.0) -> np.ndarray:
    t = np.arange(int(RATE * seconds)) / RATE
    return (amp * 32767 * np.sin(2 * np.pi * freq * t)).astype(np.int16)


def noise(seconds: float, amp: float, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (rng.normal(0, amp * 32767, int(RATE * seconds))).astype(np.int16)


def test_silence_has_no_speech():
    info = audio.prepare(noise(1.5, 0.001), RATE)
    assert not info.has_speech


def test_speech_is_trimmed_and_normalized():
    quiet_speech = np.concatenate([noise(1.0, 0.001), tone(1.0, 0.02) + noise(1.0, 0.001, 2), noise(1.0, 0.001, 3)])
    info = audio.prepare(quiet_speech, RATE)
    assert info.has_speech
    assert 900 <= info.speech_ms <= 1100
    assert len(info.pcm) < len(quiet_speech)  # silence trimmed (keeps ~300 ms padding)
    assert np.abs(info.pcm).max() > 20000  # brought up towards -3 dBFS


def test_speech_without_any_pause_is_kept():
    # talking from the first to the last frame: syllable-like amplitude modulation, no silence
    t = np.arange(int(RATE * 1.5)) / RATE
    envelope = 0.15 + 0.1 * np.abs(np.sin(2 * np.pi * 3 * t))
    sig = (envelope * np.sin(2 * np.pi * 180 * t) * 32767).astype(np.int16)
    info = audio.prepare(sig, RATE)
    assert info.has_speech and info.speech_ms > 1200


def test_dc_offset_is_removed():
    sig = tone(1.0, 0.2) + 5000
    info = audio.prepare(sig.astype(np.int16), RATE)
    assert abs(int(info.pcm.astype(np.int64).mean())) < 500


def test_click_is_not_speech():
    sig = noise(1.0, 0.001)
    sig[8000:8100] = 20000  # 6 ms button click
    assert not audio.prepare(sig, RATE).has_speech


def test_decode_wav_and_raw():
    pcm = tone(0.5, 0.3)
    wav = audio.to_wav(pcm, RATE)
    decoded, rate = audio.decode(wav, "audio/wav")
    assert rate == RATE and np.array_equal(decoded, pcm)
    raw, rate = audio.decode(pcm.tobytes(), "audio/L16; rate=16000; channels=1")
    assert rate == RATE and np.array_equal(raw, pcm)


def test_decode_stereo_wav_downmixes():
    stereo = np.stack([tone(0.2, 0.3), tone(0.2, 0.3)], axis=1).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(stereo.tobytes())
    mono, _ = audio.decode(buf.getvalue(), "audio/wav")
    assert len(mono) == len(stereo)


def test_resample_length():
    pcm = tone(1.0, 0.3)
    assert len(audio.resample(pcm, 48000, 16000)) == RATE // 3
