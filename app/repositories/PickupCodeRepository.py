"""Pickup codes live in their own collection, never on the Orders document, so they cannot leak
through the many places an order is serialized."""
import base64
import hashlib
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken
from pymongo import ASCENDING, ReturnDocument

from app.config import database

logger = logging.getLogger(__name__)

COLLECTION = "order_pickup_codes"
db = database.db


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get_fernet() -> Optional[Fernet]:
    secret = os.getenv("PICKUP_CODE_SECRET", "").strip()
    if not secret:
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def decrypt_code(doc: Optional[Dict[str, Any]]) -> Optional[str]:
    """Read code_enc first (Fernet), falling back to legacy plaintext `code`."""
    if not doc:
        return None
    code_enc = doc.get("code_enc")
    if code_enc:
        fernet = _get_fernet()
        if fernet is None:
            logger.error("PICKUP_CODE_SECRET is not set; cannot decrypt pickup code")
            return None
        try:
            return fernet.decrypt(str(code_enc).encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeError):
            logger.warning("Failed to decrypt pickup code for order %s", doc.get("order_id"))
            return None
    code = doc.get("code")
    return None if code is None else str(code)


def ensure_indexes() -> None:
    if db is None:
        return
    db[COLLECTION].create_index([("order_id", ASCENDING)], unique=True)


def upsert_code(order_id: str, code: str) -> None:
    """Creates or replaces the order's code and clears every counter."""
    fernet = _get_fernet()
    fields: Dict[str, Any] = {
        "order_id": order_id,
        "attempts": 0,
        "total_attempts": 0,
        "locked_until": None,
        "retired": False,
        "created_at": _now(),
    }
    if fernet is not None:
        fields["code_enc"] = fernet.encrypt(code.encode("utf-8")).decode("ascii")
        unset = {"code": ""}
    else:
        logger.warning("PICKUP_CODE_SECRET is not set; storing pickup code without encryption")
        fields["code"] = code
        unset = {"code_enc": ""}
    db[COLLECTION].update_one(
        {"order_id": order_id},
        {"$set": fields, "$unset": unset},
        upsert=True,
    )


def find(order_id: str) -> Optional[Dict[str, Any]]:
    return db[COLLECTION].find_one({"order_id": order_id}, {"_id": 0})


def record_wrong_attempt(order_id: str) -> Optional[Dict[str, Any]]:
    """Atomic: two simultaneous wrong guesses both count."""
    return db[COLLECTION].find_one_and_update(
        {"order_id": order_id},
        {"$inc": {"attempts": 1, "total_attempts": 1}},
        projection={"_id": 0},
        return_document=ReturnDocument.AFTER,
    )


def lock_until(order_id: str, until: datetime) -> None:
    db[COLLECTION].update_one({"order_id": order_id}, {"$set": {"locked_until": until, "attempts": 0}})


def retire(order_id: str) -> None:
    db[COLLECTION].update_one({"order_id": order_id}, {"$set": {"retired": True}})


def delete(order_id: str) -> None:
    db[COLLECTION].delete_one({"order_id": order_id})
