"""HTTP API.

POST /v1/converse   the device endpoint: body = 16 kHz s16le mono PCM (may be
                    sent chunked while recording) or WAV; response = streamed
                    24 kHz s16le mono PCM. Text input: Content-Type text/plain.
Everything else serves the web simulator/dashboard.
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import audio, prompts
from .config import TUNABLE, Settings
from .pipeline import Assistant, Turn
from .providers.stt import STTError
from .providers.tts import EDGE_VOICES, OPENAI_VOICES
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jarvis")

STATIC = Path(__file__).parent / "static"
PCM_MEDIA = "audio/L16;rate=24000;channels=1"

settings = Settings.from_env()
store = Store(settings.data_dir / "jarvis.db")
assistant = Assistant(settings, store)
OPEN_MODE = not settings.device_keys and not settings.admin_key


@asynccontextmanager
async def lifespan(_: FastAPI):
    if OPEN_MODE:
        log.warning("No DEVICE_KEYS/ADMIN_KEY set: API is OPEN (fine for localhost, never deploy like this)")
    if not settings.openrouter_api_key:
        log.warning("OPENROUTER_API_KEY missing: STT, Claude and openai_audio TTS will fail")
    yield
    await assistant.aclose()


class BasePath:
    """Serve the app under a path prefix (BASE_PATH, e.g. /jarvis) as well as at /.

    The Cloudflare tunnel forwards /jarvis/... unchanged, so the prefix is cut here
    and the app routes as if it were mounted at /. The web UI uses only relative
    URLs, so it works either way; /jarvis redirects to /jarvis/ so they resolve
    inside the prefix.
    """

    def __init__(self, app, prefix: str):
        self.app, self.prefix = app, prefix

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            if path == self.prefix:
                query = scope.get("query_string", b"").decode("latin-1")
                target = self.prefix + "/" + (f"?{query}" if query else "")
                await RedirectResponse(target, status_code=308)(scope, receive, send)
                return
            if path.startswith(self.prefix + "/"):
                scope = dict(scope, path=path[len(self.prefix):])
                raw = scope.get("raw_path")
                if raw and raw.startswith(self.prefix.encode() + b"/"):
                    scope["raw_path"] = raw[len(self.prefix):]
        await self.app(scope, receive, send)


app = FastAPI(title="Jarvis", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
if settings.base_path:
    app.add_middleware(BasePath, prefix=settings.base_path)


# ---------------------------------------------------------------------- auth

def _key(request: Request) -> str:
    key = request.headers.get("x-device-key", "")
    auth = request.headers.get("authorization", "")
    if not key and auth.lower().startswith("bearer "):
        key = auth[7:].strip()
    return key


def is_admin(request: Request) -> bool:
    return OPEN_MODE or (bool(settings.admin_key) and _key(request) == settings.admin_key)


def require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(401, "admin key required")


def device_for(request: Request) -> str:
    key = _key(request)
    if key and key in settings.device_keys:
        return settings.device_keys[key]
    if is_admin(request):
        return (request.headers.get("x-device-id") or "web")[:40]
    raise HTTPException(401, "unknown device key")


async def read_body(request: Request, limit: int) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(413, "recording too long")
    return bytes(buf)


# ---------------------------------------------------------------------- device API

@app.post("/v1/converse")
async def converse(request: Request):
    device_id = device_for(request)
    s = assistant.settings
    turn = Turn(device_id=device_id)
    ctype = request.headers.get("content-type", "")

    if ctype.startswith("text/plain"):
        text = (await read_body(request, 4000)).decode("utf-8", "replace").strip()
        turn.transcript = text
        turn.timings["input"] = "text"
    else:
        limit = s.max_record_seconds * s.input_sample_rate * 2 + 4096
        body = await read_body(request, limit)
        turn.mark("upload_ms")
        try:
            pcm, rate = audio.decode(body, ctype, s.input_sample_rate)
        except audio.AudioError as exc:
            raise HTTPException(400, str(exc)) from exc
        pcm = audio.resample(pcm, rate, s.input_sample_rate)
        info = audio.prepare(pcm, s.input_sample_rate)
        turn.timings.update(input_ms=info.input_ms, speech_ms=info.speech_ms, peak_dbfs=round(info.peak_dbfs, 1))
        if info.has_speech:
            try:
                result = await assistant.stt(s).transcribe(audio.to_wav(info.pcm, info.rate))
                turn.transcript, turn.stt_model = result.text, result.model
                turn.timings["stt_ms"] = result.ms
            except STTError as exc:
                turn.errors.append(f"stt: {exc}")
                turn.t_input = time.perf_counter()
                return _stream(turn, assistant.canned(turn, prompts.ERROR, "stt_error"))

    turn.t_input = time.perf_counter()
    turn.mark("input_ready_ms")
    if not turn.transcript:
        return _stream(turn, assistant.canned(turn, prompts.NO_SPEECH, "no_speech"))
    log.info("[%s] %s: %s", turn.id, device_id, turn.transcript)
    return _stream(turn, assistant.respond(turn, turn.transcript, s))


def _stream(turn: Turn, body) -> StreamingResponse:
    return StreamingResponse(
        body,
        media_type=PCM_MEDIA,
        headers={
            "X-Turn-Id": turn.id,
            "X-Transcript": quote(turn.transcript or "", safe=""),
            "X-Sample-Rate": "24000",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/v1/reset")
async def reset_own(request: Request):
    device_id = device_for(request)
    store.reset(device_id)
    return {"ok": True, "device_id": device_id}


@app.get("/v1/turns/{turn_id}")
async def get_turn(turn_id: str, request: Request):
    device_id = device_for(request)
    turn = store.get_turn(turn_id)
    if not turn or (turn["device_id"] != device_id and not is_admin(request)):
        raise HTTPException(404)
    return turn


# ---------------------------------------------------------------------- dashboard API

@app.get("/v1/turns")
async def list_turns(request: Request, limit: int = 50):
    require_admin(request)
    return store.list_turns(min(max(limit, 1), 500))


@app.post("/v1/devices/{device_id}/reset")
async def reset_device(device_id: str, request: Request):
    require_admin(request)
    store.reset(device_id)
    return {"ok": True}


@app.get("/v1/settings")
async def get_settings(request: Request):
    require_admin(request)
    s = assistant.settings
    return {
        "effective": s.public(),
        "overrides": store.get_settings(),
        "tunable": list(TUNABLE),
        "tts_status": assistant.tts.status(s),
        "open_mode": OPEN_MODE,
    }


@app.put("/v1/settings")
async def put_settings(request: Request):
    require_admin(request)
    body = await request.json()
    values = {k: v for k, v in body.items() if k in TUNABLE}
    try:
        settings.with_overrides({k: v for k, v in values.items() if v is not None})  # validate types
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"invalid value: {exc}") from exc
    store.put_settings({k: (None if v in ("", None) else v) for k, v in values.items()})
    return {"ok": True, "effective": assistant.settings.public()}


@app.get("/v1/voices")
async def voices(request: Request):
    require_admin(request)
    eleven: list | dict = []
    provider = assistant.tts.providers.get("elevenlabs")
    if provider and provider.available:
        try:
            eleven = await provider.voices()
        except Exception as exc:  # noqa: BLE001
            eleven = {"error": str(exc)[:200]}
    return {"openai_audio": OPENAI_VOICES, "edge": EDGE_VOICES, "elevenlabs": eleven}


@app.post("/v1/tts/preview")
async def tts_preview(request: Request):
    require_admin(request)
    body = await request.json()
    text = (body.get("text") or "Halo, aku Jarvis. Ada yang bisa aku bantu hari ini?")[:400]
    provider = body.get("provider")
    if provider and provider not in assistant.tts.providers:
        raise HTTPException(400, "unknown provider")
    s = assistant.settings.with_overrides({k: v for k, v in (body.get("settings") or {}).items() if k in TUNABLE})
    used: list[str] = []

    async def gen():
        try:
            async for pcm in assistant.tts.synth(text, "", s, used, only=provider):
                yield pcm
        except Exception as exc:  # noqa: BLE001
            log.warning("preview failed: %s", exc)

    return StreamingResponse(gen(), media_type=PCM_MEDIA, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------- misc

@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
