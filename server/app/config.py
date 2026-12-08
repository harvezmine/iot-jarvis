"""Configuration: environment variables (with .env support) as defaults.

Runtime-tunable values (voice, model, persona) can be overridden from the
dashboard; those overrides live in SQLite (see store.py) and are merged in
`Settings.effective()`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_ROOT = Path(__file__).resolve().parents[1]


def _load_dotenv() -> None:
    """Load KEY=VALUE pairs from .env files without overriding real env vars."""
    for path in (Path.cwd() / ".env", SERVER_ROOT / ".env", REPO_ROOT / ".env"):
        if not path.is_file():
            continue
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def _env_list(*names: str, default: str = "") -> list[str]:
    return [item.strip() for item in _env(*names, default=default).split(",") if item.strip()]


def _parse_devices(raw: str) -> dict[str, str]:
    """"esp32-01:secret,kitchen:secret2" -> {secret: device_id}."""
    devices: dict[str, str] = {}
    for item in raw.split(","):
        if ":" in item:
            device_id, _, key = item.strip().partition(":")
            if device_id and key:
                devices[key.strip()] = device_id.strip()
    return devices


def _normalize_base_path(raw: str) -> str:
    """"jarvis/", "/jarvis" -> "/jarvis"; "", "/" -> ""."""
    path = raw.strip().strip("/")
    return f"/{path}" if path else ""


# Values the dashboard may override at runtime.
TUNABLE = (
    "llm_model",
    "tts_providers",
    "tts_openai_voice",
    "tts_edge_voice",
    "tts_eleven_voice",
    "tts_eleven_model",
    "persona",
    "speech_rate",
)


@dataclass(frozen=True)
class Settings:
    # Provider credentials
    openrouter_api_key: str = ""
    elevenlabs_api_key: str = ""
    deepseek_api_key: str = ""

    # Brain (Claude via OpenRouter's Anthropic-compatible endpoint)
    llm_base_url: str = "https://openrouter.ai/api"
    llm_model: str = "anthropic/claude-haiku-5.5"
    llm_max_tokens: int = 600
    # Fallback brain when OpenRouter fails before the first token.
    llm_fallback_base_url: str = "https://api.deepseek.com/anthropic"
    llm_fallback_model: str = "deepseek-chat"

    # Ears (speech-to-text through OpenRouter audio-capable models)
    stt_models: list[str] = field(default_factory=lambda: ["google/gemini-3.5-flash-lite", "google/gemini-3.1-flash-lite"])
    stt_hedge_after_s: float = 1.5  # duplicate the request if the first answer is this slow

    # Mouth (text-to-speech), tried in order
    tts_providers: list[str] = field(default_factory=lambda: ["openai_audio", "edge"])
    tts_openai_model: str = "openai/gpt-audio-mini"
    tts_openai_voice: str = "sage"
    tts_edge_voice: str = "id-ID-GadisNeural"
    tts_eleven_voice: str = "hAiGVB2GdXVPlylkAP9C"  # "Leya" (Indonesian, female)
    tts_eleven_model: str = "eleven_flash_v2_5"
    speech_rate: float = 1.0  # 0.8 - 1.2

    # Persona
    assistant_name: str = "Jarvis"
    persona: str = ""  # optional extra instructions appended to the system prompt
    timezone: str = "Asia/Jakarta"
    session_idle_minutes: int = 10
    history_turns: int = 8

    # Audio
    output_sample_rate: int = 24000
    input_sample_rate: int = 16000
    max_record_seconds: int = 30

    # Access
    device_keys: dict[str, str] = field(default_factory=dict)  # key -> device id
    admin_key: str = ""

    # URL prefix when served under a path of a shared domain, e.g. "/jarvis".
    # The proxy (Cloudflare tunnel) does not strip it, so the app does.
    base_path: str = ""

    data_dir: Path = SERVER_ROOT / "data"

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        d = cls()
        return cls(
            openrouter_api_key=_env("OPENROUTER_API_KEY", "OPENROUTER_APIKEY"),
            elevenlabs_api_key=_env("ELEVENLABS_API_KEY", "ELEVENLABS_APIKEY"),
            deepseek_api_key=_env("DEEPSEEK_API_KEY", "DEEPSEEK_APIKEY"),
            llm_base_url=_env("LLM_BASE_URL", default=d.llm_base_url),
            llm_model=_env("LLM_MODEL", default=d.llm_model),
            llm_max_tokens=int(_env("LLM_MAX_TOKENS", default=str(d.llm_max_tokens))),
            llm_fallback_base_url=_env("LLM_FALLBACK_BASE_URL", default=d.llm_fallback_base_url),
            llm_fallback_model=_env("LLM_FALLBACK_MODEL", default=d.llm_fallback_model),
            stt_models=_env_list("STT_MODELS", default=",".join(d.stt_models)),
            stt_hedge_after_s=float(_env("STT_HEDGE_AFTER_S", default=str(d.stt_hedge_after_s))),
            tts_providers=_env_list("TTS_PROVIDERS", default=",".join(d.tts_providers)),
            tts_openai_model=_env("TTS_OPENAI_MODEL", default=d.tts_openai_model),
            tts_openai_voice=_env("TTS_OPENAI_VOICE", default=d.tts_openai_voice),
            tts_edge_voice=_env("TTS_EDGE_VOICE", default=d.tts_edge_voice),
            tts_eleven_voice=_env("TTS_ELEVEN_VOICE", default=d.tts_eleven_voice),
            tts_eleven_model=_env("TTS_ELEVEN_MODEL", default=d.tts_eleven_model),
            speech_rate=float(_env("SPEECH_RATE", default=str(d.speech_rate))),
            assistant_name=_env("ASSISTANT_NAME", default=d.assistant_name),
            persona=_env("PERSONA", default=""),
            timezone=_env("TIMEZONE", "TZ", default=d.timezone),
            session_idle_minutes=int(_env("SESSION_IDLE_MINUTES", default=str(d.session_idle_minutes))),
            history_turns=int(_env("HISTORY_TURNS", default=str(d.history_turns))),
            max_record_seconds=int(_env("MAX_RECORD_SECONDS", default=str(d.max_record_seconds))),
            device_keys=_parse_devices(_env("DEVICE_KEYS")),
            admin_key=_env("ADMIN_KEY"),
            base_path=_normalize_base_path(_env("BASE_PATH")),
            data_dir=Path(_env("DATA_DIR", default=str(d.data_dir))),
        )

    def with_overrides(self, overrides: dict) -> "Settings":
        """Apply dashboard overrides (only TUNABLE keys, type-coerced)."""
        known = {f.name: f for f in fields(self)}
        clean: dict = {}
        for key, value in overrides.items():
            if key not in TUNABLE or key not in known or value in (None, ""):
                continue
            current = getattr(self, key)
            if isinstance(current, list):
                value = [v.strip() for v in (value.split(",") if isinstance(value, str) else value) if str(v).strip()]
            elif isinstance(current, float):
                value = float(value)
            elif isinstance(current, int):
                value = int(value)
            else:
                value = str(value)
            clean[key] = value
        return replace(self, **clean)

    def public(self) -> dict:
        """Settings safe to show in the dashboard (no secrets)."""
        return {
            "llm_model": self.llm_model,
            "llm_fallback_model": self.llm_fallback_model if self.deepseek_api_key else None,
            "stt_models": self.stt_models,
            "tts_providers": self.tts_providers,
            "tts_openai_model": self.tts_openai_model,
            "tts_openai_voice": self.tts_openai_voice,
            "tts_edge_voice": self.tts_edge_voice,
            "tts_eleven_voice": self.tts_eleven_voice,
            "tts_eleven_model": self.tts_eleven_model,
            "speech_rate": self.speech_rate,
            "assistant_name": self.assistant_name,
            "persona": self.persona,
            "timezone": self.timezone,
            "session_idle_minutes": self.session_idle_minutes,
            "keys": {
                "openrouter": bool(self.openrouter_api_key),
                "elevenlabs": bool(self.elevenlabs_api_key),
                "deepseek": bool(self.deepseek_api_key),
            },
        }
