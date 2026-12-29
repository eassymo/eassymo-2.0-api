"""MongoDB repository for global and per-store WhatsApp bot configuration."""

from datetime import datetime, timezone
from typing import Optional

from app.config import database
from app.repositories import WhatsappUsageRepository as usage_repo

COLLECTION = "WhatsappBotConfig"
GLOBAL_ID = "global"
GROUP_PREFIX = "group:"
CONFIG_KEYS = (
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


def _col():
    return database.db[COLLECTION]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(doc: Optional[dict]) -> dict:
    if not doc:
        return {}
    return {k: v for k, v in doc.items() if k in CONFIG_KEYS}


def _set_doc(doc_id: str, target: str, fields: dict, actor_uid: str) -> dict:
    before = _clean(_col().find_one({"_id": doc_id}))
    to_set = {k: v for k, v in fields.items() if k in CONFIG_KEYS and v is not None}
    to_unset = {k: "" for k, v in fields.items() if k in CONFIG_KEYS and v is None}
    if not to_set and not to_unset:
        return before
    to_set["updated_at"] = _now()
    update: dict = {"$set": to_set}
    if to_unset:
        update["$unset"] = to_unset
    _col().update_one({"_id": doc_id}, update, upsert=True)
    after = _clean(_col().find_one({"_id": doc_id}))
    usage_repo.write_audit(actor_uid, "bot_config.update", target, before, after)
    return after


def get_global() -> dict:
    return _clean(_col().find_one({"_id": GLOBAL_ID}))


def get_group(group_id: str) -> dict:
    return _clean(_col().find_one({"_id": f"{GROUP_PREFIX}{group_id}"}))


def set_global(fields: dict, actor_uid: str) -> dict:
    return _set_doc(GLOBAL_ID, "global", fields, actor_uid)


def set_group(group_id: str, fields: dict, actor_uid: str) -> dict:
    return _set_doc(f"{GROUP_PREFIX}{group_id}", group_id, fields, actor_uid)
