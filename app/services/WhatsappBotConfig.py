"""Global and per-store WhatsApp bot configuration with TTL cache and fail-safe defaults."""

import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, Literal, Optional, Tuple

from app.repositories import WhatsappBotConfigRepository as config_repo

logger = logging.getLogger(__name__)

TranscriptionMode = Literal["off", "shadow", "on"]
VALID_TRANSCRIPTION_MODES = ("off", "shadow", "on")

ModerationMode = Literal["off", "shadow", "enforce"]
VALID_MODERATION_MODES = ("off", "shadow", "enforce")

DEFAULT_TRANSCRIPTION_MODE: TranscriptionMode = "off"
DEFAULT_AUDIO_MAX_SECONDS = 120
MIN_AUDIO_MAX_SECONDS = 10
MAX_AUDIO_MAX_SECONDS = 300

DEFAULT_AUDIO_MAX_BYTES = 1_572_864
MIN_AUDIO_MAX_BYTES = 262_144
MAX_AUDIO_MAX_BYTES = 5_242_880

DEFAULT_MAX_AUDIO_PER_BURST = 3
MIN_MAX_AUDIO_PER_BURST = 1
MAX_MAX_AUDIO_PER_BURST = 10

DEFAULT_MAX_AUDIO_PER_10MIN = 5
MIN_MAX_AUDIO_PER_10MIN = 1
MAX_MAX_AUDIO_PER_10MIN = 50

DEFAULT_MAX_AUDIO_PER_DAY = 25
MIN_MAX_AUDIO_PER_DAY = 1
MAX_MAX_AUDIO_PER_DAY = 200

DEFAULT_MODERATION_MODE: ModerationMode = "shadow"
DEFAULT_REJECT_NON_VOICE_AUDIO = False

DEFAULT_MUTE_STRIKE_THRESHOLD = 3
MIN_MUTE_STRIKE_THRESHOLD = 1
MAX_MUTE_STRIKE_THRESHOLD = 20

DEFAULT_MUTE_FIRST_SECONDS = 1800
MIN_MUTE_FIRST_SECONDS = 60
MAX_MUTE_FIRST_SECONDS = 86400

DEFAULT_MUTE_REPEAT_SECONDS = 86400
MIN_MUTE_REPEAT_SECONDS = 300
MAX_MUTE_REPEAT_SECONDS = 604800

ALLOWED_FIELDS = (
    "transcription_mode",
    "audio_max_seconds",
    "audio_max_bytes",
    "max_audio_per_burst",
    "max_audio_per_10min",
    "max_audio_per_day",
    "moderation_mode",
    "reject_non_voice_audio",
    "mute_strike_threshold",
    "mute_first_seconds",
    "mute_repeat_seconds",
)
CACHE_TTL_SECONDS = 30.0

_INT_LIMITS: Dict[str, Tuple[int, int, int]] = {
    "audio_max_seconds": (DEFAULT_AUDIO_MAX_SECONDS, MIN_AUDIO_MAX_SECONDS, MAX_AUDIO_MAX_SECONDS),
    "audio_max_bytes": (DEFAULT_AUDIO_MAX_BYTES, MIN_AUDIO_MAX_BYTES, MAX_AUDIO_MAX_BYTES),
    "max_audio_per_burst": (DEFAULT_MAX_AUDIO_PER_BURST, MIN_MAX_AUDIO_PER_BURST, MAX_MAX_AUDIO_PER_BURST),
    "max_audio_per_10min": (DEFAULT_MAX_AUDIO_PER_10MIN, MIN_MAX_AUDIO_PER_10MIN, MAX_MAX_AUDIO_PER_10MIN),
    "max_audio_per_day": (DEFAULT_MAX_AUDIO_PER_DAY, MIN_MAX_AUDIO_PER_DAY, MAX_MAX_AUDIO_PER_DAY),
    "mute_strike_threshold": (DEFAULT_MUTE_STRIKE_THRESHOLD, MIN_MUTE_STRIKE_THRESHOLD, MAX_MUTE_STRIKE_THRESHOLD),
    "mute_first_seconds": (DEFAULT_MUTE_FIRST_SECONDS, MIN_MUTE_FIRST_SECONDS, MAX_MUTE_FIRST_SECONDS),
    "mute_repeat_seconds": (DEFAULT_MUTE_REPEAT_SECONDS, MIN_MUTE_REPEAT_SECONDS, MAX_MUTE_REPEAT_SECONDS),
}


@dataclass(frozen=True)
class BotConfig:
    transcription_mode: TranscriptionMode = DEFAULT_TRANSCRIPTION_MODE
    audio_max_seconds: int = DEFAULT_AUDIO_MAX_SECONDS
    audio_max_bytes: int = DEFAULT_AUDIO_MAX_BYTES
    max_audio_per_burst: int = DEFAULT_MAX_AUDIO_PER_BURST
    max_audio_per_10min: int = DEFAULT_MAX_AUDIO_PER_10MIN
    max_audio_per_day: int = DEFAULT_MAX_AUDIO_PER_DAY
    moderation_mode: ModerationMode = DEFAULT_MODERATION_MODE
    reject_non_voice_audio: bool = DEFAULT_REJECT_NON_VOICE_AUDIO
    mute_strike_threshold: int = DEFAULT_MUTE_STRIKE_THRESHOLD
    mute_first_seconds: int = DEFAULT_MUTE_FIRST_SECONDS
    mute_repeat_seconds: int = DEFAULT_MUTE_REPEAT_SECONDS


_cache_lock = threading.Lock()
_cache: Dict[Optional[str], Tuple[float, BotConfig]] = {}
_cache_generation: int = 0


def _normalize_mode(value: Any) -> TranscriptionMode:
    if value in VALID_TRANSCRIPTION_MODES:
        return value
    return DEFAULT_TRANSCRIPTION_MODE


def _normalize_moderation_mode(value: Any) -> ModerationMode:
    if value in VALID_MODERATION_MODES:
        return value
    return DEFAULT_MODERATION_MODE


def _normalize_bool(value: Any) -> bool:
    return value if isinstance(value, bool) else DEFAULT_REJECT_NON_VOICE_AUDIO


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _clamp_audio_max(value: Any) -> int:
    return _clamp_int(value, DEFAULT_AUDIO_MAX_SECONDS, MIN_AUDIO_MAX_SECONDS, MAX_AUDIO_MAX_SECONDS)


def _clean_override(doc: Optional[dict]) -> dict:
    if not doc:
        return {}
    return {k: v for k, v in doc.items() if k in ALLOWED_FIELDS}


def _merge(*layers: Optional[dict]) -> BotConfig:
    values: Dict[str, Any] = {
        "transcription_mode": DEFAULT_TRANSCRIPTION_MODE,
        "moderation_mode": DEFAULT_MODERATION_MODE,
        "reject_non_voice_audio": DEFAULT_REJECT_NON_VOICE_AUDIO,
    }
    for key, (default, _lo, _hi) in _INT_LIMITS.items():
        values[key] = default

    for layer in layers:
        if not layer:
            continue
        if "transcription_mode" in layer and layer["transcription_mode"] is not None:
            values["transcription_mode"] = _normalize_mode(layer["transcription_mode"])
        if "moderation_mode" in layer and layer["moderation_mode"] is not None:
            values["moderation_mode"] = _normalize_moderation_mode(layer["moderation_mode"])
        if "reject_non_voice_audio" in layer and layer["reject_non_voice_audio"] is not None:
            values["reject_non_voice_audio"] = _normalize_bool(layer["reject_non_voice_audio"])
        for key, (default, lo, hi) in _INT_LIMITS.items():
            if key in layer and layer[key] is not None:
                values[key] = _clamp_int(layer[key], default, lo, hi)
    return BotConfig(**values)


def _sanitize_write_fields(fields: dict) -> dict:
    out: dict = {}
    for key in ALLOWED_FIELDS:
        if key not in fields:
            continue
        value = fields[key]
        if value is None:
            out[key] = None
        elif key == "transcription_mode":
            out[key] = _normalize_mode(value)
        elif key == "moderation_mode":
            out[key] = _normalize_moderation_mode(value)
        elif key == "reject_non_voice_audio":
            out[key] = _normalize_bool(value)
        elif key in _INT_LIMITS:
            default, lo, hi = _INT_LIMITS[key]
            out[key] = _clamp_int(value, default, lo, hi)
    return out


def clear_bot_config_cache() -> None:
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _cache.clear()


def bot_config(group_id: Optional[str] = None) -> BotConfig:
    key = group_id or None
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry is not None and now < entry[0]:
            return entry[1]
        gen = _cache_generation

    try:
        global_doc = config_repo.get_global()
        group_doc = config_repo.get_group(key) if key else {}
        cfg = _merge(global_doc, group_doc)
    except Exception:
        logger.warning("whatsapp_bot_config read failed group_id=%s", key, exc_info=True)
        return BotConfig()

    with _cache_lock:
        if _cache_generation == gen:
            _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, cfg)
    return cfg


def get_global_bot_config_view() -> dict:
    override = _clean_override(config_repo.get_global())
    effective = _merge(override)
    return {"effective": asdict(effective), "override": override}


def get_group_bot_config_view(group_id: str) -> dict:
    global_doc = _clean_override(config_repo.get_global())
    override = _clean_override(config_repo.get_group(group_id))
    effective = _merge(global_doc, override)
    return {"effective": asdict(effective), "override": override}


def set_global_bot_config(fields: dict, actor_uid: str) -> dict:
    clean = _sanitize_write_fields(fields)
    if clean:
        config_repo.set_global(clean, actor_uid)
    clear_bot_config_cache()
    return get_global_bot_config_view()


def set_group_bot_config(group_id: str, fields: dict, actor_uid: str) -> dict:
    clean = _sanitize_write_fields(fields)
    if clean:
        config_repo.set_group(group_id, clean, actor_uid)
    clear_bot_config_cache()
    return get_group_bot_config_view(group_id)
