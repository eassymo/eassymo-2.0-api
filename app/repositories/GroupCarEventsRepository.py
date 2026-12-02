"""Audit trail of garage cars (collection GroupCarEvents)."""
from datetime import datetime, timezone
from typing import List

from pymongo import DESCENDING

from app.config import database

EVENT_KINDS = frozenset(
    {"created", "edited", "hidden", "restored", "photo_added", "photo_removed", "photo_restored",
     "photo_retagged", "cover_set"}
)


def _events():
    return database.db["GroupCarEvents"]


def record(vehicle_id: str, group: str, by: str, kind: str, fields: dict) -> None:
    if kind not in EVENT_KINDS:
        raise ValueError(f"unknown garage event kind: {kind}")
    _events().insert_one({
        "vehicleId": str(vehicle_id),
        "group": group,
        "by": by,
        "at": datetime.now(timezone.utc),
        "kind": kind,
        "fields": fields or {},
    })


def list_for(vehicle_id: str, limit: int) -> List[dict]:
    return list(_events().find({"vehicleId": str(vehicle_id)}).sort("at", DESCENDING).limit(limit))
