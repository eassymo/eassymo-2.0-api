"""MongoDB repository for per-store WhatsApp audio transcript deduplication cache."""

import logging
from datetime import datetime, timezone
from typing import Optional

from pymongo import ASCENDING

from app.config import database

logger = logging.getLogger(__name__)

COLLECTION = "WhatsappAudioTranscriptCache"
TTL_SECONDS = 7 * 86400
_RESULT_FIELDS = ("text", "seconds", "cut", "provider", "model")

_indexes_ready = False


def _col():
    return database.db[COLLECTION]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_indexes() -> None:
    global _indexes_ready
    if _indexes_ready or database.db is None:
        return
    col = _col()
    col.create_index([("group_id", ASCENDING), ("audio_sha256", ASCENDING)], unique=True)
    col.create_index([("created_at", ASCENDING)], expireAfterSeconds=TTL_SECONDS)
    _indexes_ready = True


def get(group_id: str, audio_sha256: str) -> Optional[dict]:
    """Return cached clean transcript metadata for `(group_id, audio_sha256)` or `None`."""
    if not group_id or not audio_sha256:
        return None
    try:
        ensure_indexes()
        doc = _col().find_one({"group_id": group_id, "audio_sha256": audio_sha256})
    except Exception as exc:
        logger.warning("whatsapp_transcript_cache: get failed (fail-open): %s", exc)
        return None
    if not doc:
        return None
    return {k: doc.get(k) for k in _RESULT_FIELDS}


def put(group_id: str, audio_sha256: str, result: dict) -> None:
    """Upsert a clean transcript entry; no-op when keys are missing."""
    if not group_id or not audio_sha256 or not isinstance(result, dict):
        return
    payload = {k: result.get(k) for k in _RESULT_FIELDS}
    payload["created_at"] = _now()
    try:
        ensure_indexes()
        _col().update_one(
            {"group_id": group_id, "audio_sha256": audio_sha256},
            {"$set": payload},
            upsert=True,
        )
    except Exception as exc:
        logger.warning("whatsapp_transcript_cache: put failed (fail-open): %s", exc)
