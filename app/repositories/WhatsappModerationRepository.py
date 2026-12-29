"""MongoDB repository for WhatsApp voice moderation state, events, and rules."""

import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from app.config import database
from app.repositories import WhatsappUsageRepository as usage_repo

logger = logging.getLogger(__name__)

PHONES_COLLECTION = "WhatsappPhoneModeration"
EVENTS_COLLECTION = "WhatsappModerationEvents"
RULES_COLLECTION = "WhatsappModerationRules"

EVENTS_TTL_SECONDS = 30 * 86400
STRIKE_WINDOW_SECONDS = 15 * 60
ROLLING_DAY_SECONDS = 24 * 3600
AUDIO_HITS_MAX_KEEP = 500
RECORD_STRIKE_MAX_ATTEMPTS = 3
CIRCUIT_BREAKER_KEY = "system:circuit_breaker"
RULES_ID = "global"
SNIPPET_MAX_CHARS = 160
RULE_KEYS = ("severe_terms", "casual_terms", "non_lexical_tokens")

DEFAULT_MODERATION_RULES = {
    "severe_terms": [
        "puto",
        "puta",
        "joto",
        "maricon",
        "verga",
        "cogeme",
        "cogerte",
        "chupamela",
        "violacion",
        "violar",
        "te voy a matar",
        "te mato",
        "hijo de puta",
        "hija de puta",
        "chinga tu madre",
        "chingatumadre",
        "pinche perro",
        "mamame",
    ],
    "casual_terms": [
        "pendejo",
        "pendeja",
        "cabron",
        "cabrona",
        "no mames",
        "nomames",
        "chingada",
        "chingadera",
        "chingado",
        "chingar",
        "pinche",
        "culero",
        "culera",
        "idiota",
        "estupido",
        "estupida",
        "imbecil",
        "nmms",
    ],
    "non_lexical_tokens": [
        "ah",
        "oh",
        "eh",
        "uh",
        "mm",
        "mmm",
        "hm",
        "hmm",
        "ja",
        "jaja",
        "jeje",
        "jiji",
        "ay",
        "oo",
        "ooh",
        "aah",
        "uuh",
    ],
}

_indexes_ready = False


def _phones():
    return database.db[PHONES_COLLECTION]


def _events():
    return database.db[EVENTS_COLLECTION]


def _rules():
    return database.db[RULES_COLLECTION]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    """Mongo clients without tz_aware return naive UTC datetimes."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _default_rules_copy() -> dict:
    return {k: list(DEFAULT_MODERATION_RULES[k]) for k in RULE_KEYS}


def _sanitize_terms(values) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in values or []:
        if not isinstance(raw, str):
            continue
        term = " ".join(raw.strip().lower().split())
        if not term or term in seen:
            continue
        seen.add(term)
        out.append(term)
    return out


def _clean_phone_doc(doc: Optional[dict]) -> dict:
    if not doc:
        return {}
    out = {k: v for k, v in doc.items() if k != "_id"}
    for field in (
        "audio_muted_until",
        "mute_notified_until",
        "bot_block_notified_until",
        "updated_at",
        "created_at",
    ):
        if field in out:
            out[field] = _aware(out[field])
    if isinstance(out.get("audio_hits"), list):
        out["audio_hits"] = [_aware(ts) for ts in out["audio_hits"] if ts is not None]
    if isinstance(out.get("mute_history"), list):
        out["mute_history"] = [_aware(ts) for ts in out["mute_history"] if ts is not None]
    if isinstance(out.get("strikes"), list):
        cleaned_strikes = []
        for entry in out["strikes"]:
            if isinstance(entry, dict):
                cleaned_strikes.append({**entry, "at": _aware(entry.get("at"))})
        out["strikes"] = cleaned_strikes
    return out


def _clean_event_doc(doc: Optional[dict]) -> dict:
    if not doc:
        return {}
    out = {k: v for k, v in doc.items() if k != "_id"}
    if "created_at" in out:
        out["created_at"] = _aware(out["created_at"])
    return out


def ensure_indexes() -> None:
    global _indexes_ready
    if _indexes_ready or database.db is None:
        return
    _phones().create_index([("phone_e164", ASCENDING)], unique=True)
    events = _events()
    events.create_index([("created_at", ASCENDING)], expireAfterSeconds=EVENTS_TTL_SECONDS)
    events.create_index([("created_at", DESCENDING)])
    events.create_index([("group_id", ASCENDING), ("created_at", DESCENDING)])
    _indexes_ready = True


# --- Rules ------------------------------------------------------------------

def get_rules() -> dict:
    """Return effective moderation rules merged over defaults."""
    defaults = _default_rules_copy()
    try:
        ensure_indexes()
        stored = _rules().find_one({"_id": RULES_ID}) or {}
    except Exception as exc:
        logger.warning("whatsapp_moderation: get_rules failed (using defaults): %s", exc)
        return defaults
    out = {}
    for key in RULE_KEYS:
        raw = stored.get(key)
        if isinstance(raw, list):
            out[key] = _sanitize_terms(raw)
        else:
            out[key] = defaults[key]
    return out


def set_rules(fields: dict, actor_uid: str) -> dict:
    """Sanitize and persist moderation rules with an audit entry."""
    ensure_indexes()
    before = get_rules()
    to_set = {
        key: _sanitize_terms(fields[key])
        for key in RULE_KEYS
        if key in fields and fields[key] is not None
    }
    if not to_set:
        return before
    to_set["updated_at"] = _now()
    to_set["updated_by"] = actor_uid
    _rules().update_one({"_id": RULES_ID}, {"$set": to_set}, upsert=True)
    after = get_rules()
    usage_repo.write_audit(actor_uid, "moderation_rules.update", RULES_ID, before, after)
    return after


# --- Phone state & rolling limits -------------------------------------------

def get_phone_state(phone_e164: str) -> dict:
    if not phone_e164:
        return {}
    try:
        ensure_indexes()
        return _clean_phone_doc(_phones().find_one({"phone_e164": phone_e164}))
    except Exception as exc:
        logger.warning("whatsapp_moderation: get_phone_state failed (fail-open): %s", exc)
        return {}


def record_audio_hit(phone_e164: str, now: datetime) -> None:
    """Atomically append an audio timestamp, keeping the most recent AUDIO_HITS_MAX_KEEP hits."""
    if not phone_e164:
        return
    now = _aware(now)
    try:
        ensure_indexes()
        _phones().update_one(
            {"phone_e164": phone_e164},
            {
                "$push": {"audio_hits": {"$each": [now], "$slice": -AUDIO_HITS_MAX_KEEP}},
                "$set": {"updated_at": now},
            },
            upsert=True,
        )
    except Exception as exc:
        logger.warning("whatsapp_moderation: record_audio_hit failed (fail-open): %s", exc)


def count_audio_in_window(phone_e164: str, seconds: int, now: datetime) -> int:
    if not phone_e164 or seconds <= 0:
        return 0
    now = _aware(now)
    cutoff = now - timedelta(seconds=seconds)
    state = get_phone_state(phone_e164)
    return sum(1 for ts in (state.get("audio_hits") or []) if ts is not None and ts >= cutoff)


# --- Strikes & progressive mutes --------------------------------------------

def record_strike(
    phone_e164: str,
    *,
    group_id: str,
    uid: str,
    reason: str,
    threshold: int,
    mute_first_seconds: int,
    mute_repeat_seconds: int,
    now: datetime,
) -> dict:
    """Record a strike and escalate to a 30m/24h audio mute when threshold is hit."""
    now = _aware(now)
    strike_cutoff = now - timedelta(seconds=STRIKE_WINDOW_SECONDS)
    mute_cutoff = now - timedelta(seconds=ROLLING_DAY_SECONDS)
    min_threshold = max(int(threshold), 1)

    try:
        ensure_indexes()
        action = "strike"
        should_notify = False
        muted_until_out: Optional[datetime] = None

        for _ in range(RECORD_STRIKE_MAX_ATTEMPTS):
            raw_doc = _phones().find_one({"phone_e164": phone_e164})
            current = _clean_phone_doc(raw_doc)
            active_strikes = [
                s for s in (current.get("strikes") or [])
                if s.get("at") is not None and s["at"] >= strike_cutoff
            ]
            active_strikes.append({"at": now, "reason": reason})

            mute_history = [
                ts for ts in (current.get("mute_history") or [])
                if ts is not None and ts >= mute_cutoff
            ]
            current_until = _aware(current.get("audio_muted_until"))

            to_set = {
                "group_id": group_id,
                "uid": uid,
                "updated_at": now,
            }

            if len(active_strikes) >= min_threshold:
                if len(mute_history) >= 1:
                    duration = max(int(mute_repeat_seconds), 1)
                    action = "muted_24h"
                else:
                    duration = max(int(mute_first_seconds), 1)
                    action = "muted_30m"

                candidate_until = now + timedelta(seconds=duration)
                muted_until = (
                    candidate_until
                    if current_until is None or candidate_until > current_until
                    else current_until
                )
                mute_history.append(now)
                to_set["strikes"] = []
                to_set["audio_muted_until"] = muted_until
                to_set["mute_history"] = mute_history
                to_set["mutes_in_24h"] = len(mute_history)
                should_notify = True
                muted_until_out = muted_until
            else:
                action = "strike"
                to_set["strikes"] = active_strikes
                to_set["mute_history"] = mute_history
                to_set["mutes_in_24h"] = len(mute_history)
                should_notify = False
                muted_until_out = None

            if raw_doc is None:
                try:
                    result = _phones().update_one(
                        {"phone_e164": phone_e164},
                        {"$setOnInsert": {"phone_e164": phone_e164, **to_set}},
                        upsert=True,
                    )
                    if result.upserted_id is not None:
                        break
                except DuplicateKeyError:
                    pass
                continue

            flt: dict = {"phone_e164": phone_e164}
            if "updated_at" in raw_doc:
                flt["updated_at"] = raw_doc.get("updated_at")
            else:
                flt["updated_at"] = {"$exists": False}
            result = _phones().update_one(flt, {"$set": to_set})
            if result.modified_count == 1:
                break
        else:
            logger.warning(
                "whatsapp_moderation: record_strike lost optimistic concurrency phone=%s",
                phone_e164,
            )
            return {"action": "strike", "state": {}, "should_notify": False, "muted_until": None}

        updated = _clean_phone_doc(_phones().find_one({"phone_e164": phone_e164}))
        return {
            "action": action,
            "state": updated,
            "should_notify": should_notify,
            "muted_until": muted_until_out,
        }
    except Exception as exc:
        logger.warning("whatsapp_moderation: record_strike failed (fail-open): %s", exc)
        return {"action": "strike", "state": {}, "should_notify": False, "muted_until": None}


def _claim_notified_field(
    phone_e164: str,
    field: str,
    until: datetime,
    *,
    cooldown_mode: bool = False,
) -> bool:
    if not phone_e164 or until is None:
        return False
    until = _aware(until)
    try:
        ensure_indexes()
        now = _now()
        if phone_e164 == CIRCUIT_BREAKER_KEY:
            try:
                _phones().update_one(
                    {"phone_e164": phone_e164},
                    {"$setOnInsert": {"phone_e164": phone_e164, field: None}},
                    upsert=True,
                )
            except DuplicateKeyError:
                pass
        threshold_filter = (
            {field: {"$lte": now}} if cooldown_mode else {field: {"$lt": until}}
        )
        result = _phones().update_one(
            {
                "phone_e164": phone_e164,
                "$or": [
                    {field: None},
                    {field: {"$exists": False}},
                    threshold_filter,
                ],
            },
            {"$set": {field: until, "updated_at": now}},
        )
        return result.modified_count == 1
    except Exception as exc:
        logger.warning("whatsapp_moderation: %s claim failed: %s", field, exc)
        return False


def mark_mute_notified(phone_e164: str, until: datetime) -> bool:
    """Atomically claim notification rights for the mute window ending at `until`."""
    return _claim_notified_field(
        phone_e164,
        "mute_notified_until",
        until,
        cooldown_mode=(phone_e164 == CIRCUIT_BREAKER_KEY),
    )


def mark_bot_block_notified(phone_e164: str, until: datetime) -> bool:
    """Atomically claim notification rights for the bot-block notice window ending at `until`."""
    return _claim_notified_field(
        phone_e164,
        "bot_block_notified_until",
        until,
        cooldown_mode=True,
    )


def set_phone_mute(
    phone_e164: str,
    *,
    muted_until: Optional[datetime] = None,
    bot_blocked: Optional[bool] = None,
    group_id: Optional[str] = None,
    actor_uid: str,
    clear_mute: bool = False,
    clear_strikes: bool = False,
) -> dict:
    """Admin mute/unmute/block update with explicit audit trail."""
    ensure_indexes()
    before = _clean_phone_doc(_phones().find_one({"phone_e164": phone_e164}))
    to_set: dict = {"updated_at": _now(), "updated_by": actor_uid}
    to_unset: dict = {}
    if clear_mute:
        to_set["audio_muted_until"] = None
        to_set["mute_notified_until"] = None
        to_set["strikes"] = []
    elif muted_until is not None:
        to_set["audio_muted_until"] = _aware(muted_until)
    if clear_strikes:
        to_set["strikes"] = []
    if bot_blocked is not None:
        to_set["bot_blocked"] = bool(bot_blocked)
        if bot_blocked is False:
            to_unset["bot_block_notified_until"] = ""
    if group_id is not None:
        to_set["group_id"] = group_id

    update_doc: dict = {"$set": to_set}
    if to_unset:
        update_doc["$unset"] = to_unset
    _phones().update_one({"phone_e164": phone_e164}, update_doc, upsert=True)
    after = _clean_phone_doc(_phones().find_one({"phone_e164": phone_e164}))
    usage_repo.write_audit(actor_uid, "moderation.phone_update", phone_e164, before, after)
    return after


def list_active_mutes(group_id: Optional[str] = None, now: Optional[datetime] = None) -> List[dict]:
    now = _aware(now) if now is not None else _now()
    flt: dict = {"$or": [{"bot_blocked": True}, {"audio_muted_until": {"$gt": now}}]}
    if group_id:
        flt["group_id"] = group_id
    try:
        ensure_indexes()
        cursor = _phones().find(flt).sort("updated_at", DESCENDING)
        return [_clean_phone_doc(d) for d in cursor]
    except Exception as exc:
        logger.warning("whatsapp_moderation: list_active_mutes failed (fail-open): %s", exc)
        return []


# --- Events -----------------------------------------------------------------

def log_event(doc: dict) -> None:
    if not isinstance(doc, dict):
        return
    entry = dict(doc)
    entry["created_at"] = _aware(entry.get("created_at")) or _now()
    if isinstance(entry.get("snippet"), str):
        entry["snippet"] = entry["snippet"][:SNIPPET_MAX_CHARS]
    try:
        ensure_indexes()
        _events().insert_one(entry)
    except Exception as exc:
        logger.warning("whatsapp_moderation: log_event failed (fail-open): %s", exc)


def list_events(
    page: int = 1,
    page_size: int = 50,
    *,
    group_id: Optional[str] = None,
    category: Optional[str] = None,
) -> dict:
    page = max(int(page), 1)
    page_size = max(min(int(page_size), 200), 1)
    flt: dict = {}
    if group_id:
        flt["group_id"] = group_id
    if category:
        flt["category"] = category
    try:
        ensure_indexes()
        events = _events()
        total = events.count_documents(flt)
        cursor = (
            events.find(flt)
            .sort("created_at", DESCENDING)
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        return {
            "items": [_clean_event_doc(d) for d in cursor],
            "total": int(total),
            "page": page,
            "page_size": page_size,
        }
    except Exception as exc:
        logger.warning("whatsapp_moderation: list_events failed (fail-open): %s", exc)
        return {"items": [], "total": 0, "page": page, "page_size": page_size}
