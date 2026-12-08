"""Pretend to be the ESP32: stream a recording to /v1/converse and save the reply.

    python tools/fake_device.py question.wav            # audio question (16 kHz mono WAV)
    python tools/fake_device.py --text "Halo, apa kabar?"
    python tools/fake_device.py q.wav --url https://bca.ai.id/jarvis --key DEVICE_KEY

Like the firmware, the audio is uploaded with chunked transfer encoding in
real time (as if it were being recorded), so the numbers printed are what
the device would see: time from button release to first audio.
"""

from __future__ import annotations

import argparse
import asyncio
import time
import wave
from pathlib import Path
from urllib.parse import unquote

import httpx2 as httpx


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("wav", nargs="?", help="16 kHz mono 16-bit WAV to send")
    ap.add_argument("--text", help="send text instead of audio")
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--key", default="", help="device key (X-Device-Key)")
    ap.add_argument("--out", default="reply.wav")
    ap.add_argument("--no-realtime", action="store_true", help="upload as fast as possible")
    args = ap.parse_args()

    headers = {"X-Device-Key": args.key} if args.key else {}
    marks: dict[str, float] = {}

    if args.text:
        headers["Content-Type"] = "text/plain; charset=utf-8"
        content = args.text.encode()
        marks["released"] = time.perf_counter()
    else:
        with wave.open(args.wav) as w:
            assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2, "need 16 kHz mono s16 WAV"
            pcm = w.readframes(w.getnframes())
        headers["Content-Type"] = "audio/L16; rate=16000; channels=1"

        async def content_gen():
            step = 16000 * 2 // 10  # 100 ms of audio per chunk, like the firmware
            for i in range(0, len(pcm), step):
                yield pcm[i : i + step]
                if not args.no_realtime:
                    await asyncio.sleep(0.1)
            marks["released"] = time.perf_counter()

        content = content_gen()

    out = bytearray()
    async with httpx.AsyncClient(timeout=60) as client:
        async with client.stream("POST", f"{args.url.rstrip('/')}/v1/converse", headers=headers, content=content) as r:
            marks["headers"] = time.perf_counter()
            if r.status_code != 200:
                print("HTTP", r.status_code, (await r.aread())[:300])
                return
            transcript = unquote(r.headers.get("x-transcript", ""))
            turn_id = r.headers.get("x-turn-id")
            async for chunk in r.aiter_bytes():
                if chunk and "first_audio" not in marks:
                    marks["first_audio"] = time.perf_counter()
                out += chunk
            marks["done"] = time.perf_counter()
        turn = (await client.get(f"{args.url.rstrip('/')}/v1/turns/{turn_id}", headers=headers)).json()

    rel = marks["released"]
    print(f"transcript : {transcript!r}")
    print(f"reply      : {turn.get('reply')!r}")
    print(f"tts        : {turn.get('tts_provider')}  status={turn.get('status')}  error={turn.get('error')}")
    print(f"server     : {turn.get('timings')}")
    print(
        "device view: headers +%.2fs | first audio +%.2fs | stream done +%.2fs | reply %.1fs of audio"
        % (marks["headers"] - rel, marks.get("first_audio", marks["done"]) - rel, marks["done"] - rel, len(out) / 48000)
    )
    with wave.open(args.out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(bytes(out))
    print(f"saved      : {Path(args.out).resolve()}")


if __name__ == "__main__":
    asyncio.run(main())
