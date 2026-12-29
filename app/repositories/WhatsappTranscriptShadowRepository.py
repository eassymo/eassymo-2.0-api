"""MongoDB repository for shadow-mode WhatsApp voice-note transcripts."""

from datetime import datetime, timezone
from typing import List

from app.config import database

COLLECTION = "WhatsappTranscriptShadow"


def _col():
    return database.db[COLLECTION]


def ensure_indexes() -> None:
    _col().create_index([("burst_id", 1)])
    _col().create_index([("created_at", 1)])


def insert(doc: dict) -> None:
    payload = dict(doc)
    if payload.get("created_at") is None:
        payload["created_at"] = datetime.now(timezone.utc)
    _col().insert_one(payload)


def attach_folio(burst_id: str, folio_id: str) -> None:
    if not burst_id or not folio_id:
        return
    _col().update_many(
        {"burst_id": burst_id},
        {"$set": {"folio_id": folio_id}},
    )


def list_since(since: datetime) -> List[dict]:
    ensure_indexes()
    cursor = _col().find({"created_at": {"$gte": since}}).sort("created_at", 1)
    out: List[dict] = []
    for doc in cursor:
        item = dict(doc)
        if "_id" in item:
            item["_id"] = str(item["_id"])
        out.append(item)
    return out
