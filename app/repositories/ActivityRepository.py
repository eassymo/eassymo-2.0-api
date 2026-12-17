"""MongoDB repository for Actividad derived records, rollups, market stats, settings, and job leases."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence
from uuid import uuid4

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ASCENDING, DESCENDING, ReadPreference, ReplaceOne, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.config import database
from app.schemas.Activity import (
    CLASSIFIER_VERSION,
    DEFAULT_INSIGHT_WEIGHTS,
    ActivitySettings,
    ActivitySettingsOverride,
)

RECORDS = "ActivityRecords"
DAILY = "ActivityDaily"
MARKET = "ActivityMarket"
SETTINGS = "ActivitySettings"
SETTINGS_OVERRIDES = "ActivitySettingsOverrides"
JOB_RUNS = "ActivityJobRuns"
JOB_LEASE = "ActivityJobLease"

SETTINGS_ID = "global"
LEASE_ID = "projector"

_indexes_ready = False
_indexes_db_id: Optional[int] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def get_db():
    return database.db


def get_read_db():
    """Return a SECONDARY_PREFERRED db handle when supported, falling back to primary/mock db."""
    db = database.db
    if db is None:
        return None
    with_options = getattr(db, "with_options", None)
    if callable(with_options):
        try:
            return with_options(read_preference=ReadPreference.SECONDARY_PREFERRED)
        except Exception:
            return db
    return db


def _col(name: str, *, use_secondary: bool = False):
    db = get_read_db() if use_secondary else get_db()
    if db is None:
        return None
    return db[name]


def ensure_indexes() -> None:
    """Create Actividad collection indexes idempotently (safe under mock/fake DBs)."""
    global _indexes_ready, _indexes_db_id
    db = get_db()
    if db is None:
        return
    current_id = id(db)
    if _indexes_ready and _indexes_db_id == current_id:
        return

    try:
        rec = db[RECORDS]
        rec.create_index([("group_id", ASCENDING), ("side", ASCENDING), ("created_at", DESCENDING)], name="group_side_createdAt")
        rec.create_index(
            [("group_id", ASCENDING), ("side", ASCENDING), ("outcome", ASCENDING), ("created_at", DESCENDING)],
            name="group_side_outcome_createdAt",
        )
        rec.create_index(
            [("group_id", ASCENDING), ("side", ASCENDING), ("actor_uid", ASCENDING), ("created_at", DESCENDING)],
            name="group_side_actor_createdAt",
        )
        rec.create_index([("request_id", ASCENDING)], name="request_id")
        rec.create_index([("folio_id", ASCENDING)], name="folio_id")
        rec.create_index([("side", ASCENDING), ("outcome", ASCENDING), ("created_at", ASCENDING)], name="side_outcome_createdAt")
        rec.create_index([("run_id", ASCENDING)], name="run_id")

        db[DAILY].create_index([("group_id", ASCENDING), ("side", ASCENDING), ("day", DESCENDING)], name="group_side_day")
        db[MARKET].create_index([("group_id", ASCENDING), ("side", ASCENDING), ("days", ASCENDING)], name="group_side_days")
        db[JOB_RUNS].create_index([("kind", ASCENDING), ("status", ASCENDING), ("started_at", DESCENDING)], name="kind_status_startedAt")
        db[JOB_RUNS].create_index([("started_at", DESCENDING)], name="started_at")
    except Exception:
        # Don't block callers if a test uses a minimal mock without create_index
        pass

    _indexes_ready = True
    _indexes_db_id = current_id


# ---------------------------------------------------------------------------
# Lease lock (single active projector run)
# ---------------------------------------------------------------------------


def claim_lease(
    holder: str,
    kind: str,
    ttl_seconds: int = 1200,
    now: Optional[datetime] = None,
) -> bool:
    """Atomically acquire or renew the projector lease using stale timeout."""
    ensure_indexes()
    col = _col(JOB_LEASE)
    now_dt = _aware(now) or _now()
    lease_until = now_dt + timedelta(seconds=max(int(ttl_seconds), 1))
    stale_seed_until = now_dt - timedelta(seconds=1)

    try:
        col.update_one(
            {"_id": LEASE_ID},
            {
                "$setOnInsert": {
                    "_id": LEASE_ID,
                    "holder": holder,
                    "kind": kind,
                    "acquired_at": now_dt,
                    "lease_until": stale_seed_until,
                }
            },
            upsert=True,
        )
    except DuplicateKeyError:
        pass

    claimed = col.find_one_and_update(
        {
            "_id": LEASE_ID,
            "$or": [
                {"holder": holder},
                {"lease_until": {"$lte": now_dt}},
                {"lease_until": None},
            ],
        },
        {
            "$set": {
                "holder": holder,
                "kind": kind,
                "acquired_at": now_dt,
                "lease_until": lease_until,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    return claimed is not None and claimed.get("holder") == holder


def release_lease(holder: str) -> bool:
    """Release the projector lease only if still held by `holder`."""
    col = _col(JOB_LEASE)
    if col is None:
        return False
    res = col.delete_one({"_id": LEASE_ID, "holder": holder})
    return bool(getattr(res, "deleted_count", 0) > 0)


def get_lease() -> Optional[Dict[str, Any]]:
    col = _col(JOB_LEASE)
    if col is None:
        return None
    doc = col.find_one({"_id": LEASE_ID})
    if not doc:
        return None
    out = dict(doc)
    out["acquired_at"] = _aware(out.get("acquired_at"))
    out["lease_until"] = _aware(out.get("lease_until"))
    return out


# ---------------------------------------------------------------------------
# ActivityRecords CRUD & bulk helpers
# ---------------------------------------------------------------------------


def _bulk_replace(collection_name: str, docs: Sequence[Dict[str, Any]], chunk_size: int = 200) -> int:
    if not docs:
        return 0
    ensure_indexes()
    col = _col(collection_name)
    total = 0
    step = max(int(chunk_size), 1)
    for start in range(0, len(docs), step):
        chunk = docs[start : start + step]
        ops = [ReplaceOne({"_id": doc["_id"]}, doc, upsert=True) for doc in chunk]
        col.bulk_write(ops, ordered=False)
        total += len(chunk)
    return total


def bulk_upsert_records(records: Sequence[Dict[str, Any]], chunk_size: int = 200) -> int:
    return _bulk_replace(RECORDS, records, chunk_size=chunk_size)


def delete_orphaned_records(current_run_id: str) -> int:
    col = _col(RECORDS)
    res = col.delete_many({"run_id": {"$ne": current_run_id}})
    return int(getattr(res, "deleted_count", 0) or 0)


def delete_stale_request_records(request_ids: Sequence[str], current_run_id: str) -> int:
    ids = [str(rid) for rid in request_ids if rid]
    if not ids:
        return 0
    res = _col(RECORDS).delete_many({"request_id": {"$in": ids}, "run_id": {"$ne": current_run_id}})
    return int(getattr(res, "deleted_count", 0) or 0)


def delete_stale_folio_records(folio_ids: Sequence[str], current_run_id: str) -> int:
    ids = [str(fid) for fid in folio_ids if fid]
    if not ids:
        return 0
    res = _col(RECORDS).delete_many(
        {"folio_id": {"$in": ids}, "side": "sell", "source": "mostrador", "run_id": {"$ne": current_run_id}}
    )
    return int(getattr(res, "deleted_count", 0) or 0)


def delete_stale_group_records(group_id: str, current_run_id: str) -> int:
    res = _col(RECORDS).delete_many({"group_id": str(group_id), "run_id": {"$ne": current_run_id}})
    return int(getattr(res, "deleted_count", 0) or 0)


def find_records(
    filters: Dict[str, Any],
    *,
    projection: Optional[Dict[str, Any]] = None,
    sort: Optional[List[tuple]] = None,
    limit: Optional[int] = None,
    skip: int = 0,
    use_secondary: bool = True,
) -> List[Dict[str, Any]]:
    col = _col(RECORDS, use_secondary=use_secondary)
    cursor = col.find(filters, projection)
    if sort:
        cursor = cursor.sort(sort)
    if skip:
        cursor = cursor.skip(int(skip))
    if limit:
        cursor = cursor.limit(int(limit))
    return list(cursor)


def find_record_by_id(record_id: str, *, use_secondary: bool = True) -> Optional[Dict[str, Any]]:
    col = _col(RECORDS, use_secondary=use_secondary)
    return col.find_one({"_id": record_id})


def count_records(filters: Dict[str, Any], *, use_secondary: bool = True) -> int:
    col = _col(RECORDS, use_secondary=use_secondary)
    return int(col.count_documents(filters))


def has_any_records(group_id: str, side: Optional[str] = None, *, use_secondary: bool = True) -> bool:
    flt: Dict[str, Any] = {"group_id": str(group_id)}
    if side:
        flt["side"] = side
    doc = _col(RECORDS, use_secondary=use_secondary).find_one(flt, {"_id": 1})
    return doc is not None


# ---------------------------------------------------------------------------
# ActivityDaily CRUD & rollup helpers
# ---------------------------------------------------------------------------


def upsert_daily_docs(docs: Sequence[Dict[str, Any]], chunk_size: int = 200) -> int:
    return _bulk_replace(DAILY, docs, chunk_size=chunk_size)


def delete_daily_ids(daily_ids: Sequence[str]) -> int:
    ids = [str(did) for did in daily_ids if did]
    if not ids:
        return 0
    res = _col(DAILY).delete_many({"_id": {"$in": ids}})
    return int(getattr(res, "deleted_count", 0) or 0)


def delete_orphaned_daily(
    *,
    group_id: Optional[str] = None,
    valid_ids: Optional[Iterable[str]] = None,
) -> int:
    flt: Dict[str, Any] = {}
    if group_id is not None:
        flt["group_id"] = str(group_id)
    if valid_ids is not None:
        flt["_id"] = {"$nin": list(valid_ids)}
    res = _col(DAILY).delete_many(flt)
    return int(getattr(res, "deleted_count", 0) or 0)


def find_daily(
    group_id: str,
    side: str,
    *,
    start_day: Optional[str] = None,
    end_day: Optional[str] = None,
    use_secondary: bool = True,
) -> List[Dict[str, Any]]:
    flt: Dict[str, Any] = {"group_id": str(group_id), "side": side}
    if start_day is not None or end_day is not None:
        day_flt: Dict[str, Any] = {}
        if start_day is not None:
            day_flt["$gte"] = start_day
        if end_day is not None:
            day_flt["$lte"] = end_day
        flt["day"] = day_flt
    return list(_col(DAILY, use_secondary=use_secondary).find(flt).sort("day", DESCENDING))


# ---------------------------------------------------------------------------
# ActivityMarket CRUD
# ---------------------------------------------------------------------------


def upsert_market_docs(docs: Sequence[Dict[str, Any]], chunk_size: int = 200) -> int:
    return _bulk_replace(MARKET, docs, chunk_size=chunk_size)


def get_market_doc(
    group_id: str,
    side: str,
    days: int,
    *,
    use_secondary: bool = True,
) -> Optional[Dict[str, Any]]:
    return _col(MARKET, use_secondary=use_secondary).find_one(
        {"_id": f"{group_id}:{side}:{int(days)}"}
    )


# ---------------------------------------------------------------------------
# Settings, Overrides & AdminAuditLog
# ---------------------------------------------------------------------------


def _log_admin_action(
    admin_uid: str,
    action: str,
    entity_type: str,
    entity_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        import app.services.AdminWriteService as aws_mod
        from app.services.AdminWriteService import AdminWriteService

        if getattr(aws_mod, "db", None) is not database.db:
            aws_mod.db = database.db
        AdminWriteService._log_action(admin_uid, action, entity_type, entity_id, payload)
    except Exception:
        db = get_db()
        if db is not None:
            db["AdminAuditLog"].insert_one(
                {
                    "admin_uid": admin_uid,
                    "action": action,
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                    "payload": payload or {},
                    "created_at": _now(),
                }
            )


def get_settings() -> ActivitySettings:
    ensure_indexes()
    col = _col(SETTINGS)
    stored = col.find_one({"_id": SETTINGS_ID}) if col is not None else None
    defaults = ActivitySettings()
    if not stored:
        return defaults
    merged = defaults.model_dump(by_alias=True)
    for key, val in stored.items():
        if key == "insight_weights" and isinstance(val, dict):
            merged["insight_weights"] = {**DEFAULT_INSIGHT_WEIGHTS, **val}
        elif val is not None or key in {"updated_at", "updated_by"}:
            merged[key] = val
    merged["_id"] = SETTINGS_ID
    return ActivitySettings.model_validate(merged)


def get_settings_dict() -> Dict[str, Any]:
    return get_settings().model_dump(by_alias=True)


def update_settings(patch: Dict[str, Any], admin_uid: str) -> ActivitySettings:
    ensure_indexes()
    before = get_settings().model_dump(by_alias=True)
    clean_patch = {k: v for k, v in patch.items() if v is not None}
    if "insight_weights" in clean_patch and isinstance(clean_patch["insight_weights"], dict):
        clean_patch["insight_weights"] = {
            **before.get("insight_weights", DEFAULT_INSIGHT_WEIGHTS),
            **clean_patch["insight_weights"],
        }
    now_dt = _now()
    set_fields = {**clean_patch, "updated_at": now_dt, "updated_by": admin_uid}
    _col(SETTINGS).update_one(
        {"_id": SETTINGS_ID},
        {"$set": set_fields, "$setOnInsert": {"_id": SETTINGS_ID}},
        upsert=True,
    )
    after = get_settings()
    _log_admin_action(
        admin_uid,
        "update_activity_settings",
        "activity_settings",
        SETTINGS_ID,
        {"before": before, "after": after.model_dump(by_alias=True)},
    )
    return after


def get_store_override(group_id: str) -> Optional[ActivitySettingsOverride]:
    ensure_indexes()
    doc = _col(SETTINGS_OVERRIDES).find_one({"_id": str(group_id)})
    if not doc:
        return None
    return ActivitySettingsOverride.model_validate(doc)


def list_store_overrides() -> List[Dict[str, Any]]:
    ensure_indexes()
    docs = list(_col(SETTINGS_OVERRIDES).find({}).sort("updated_at", DESCENDING))
    out: List[Dict[str, Any]] = []
    for doc in docs:
        item = ActivitySettingsOverride.model_validate(doc).model_dump()
        out.append(item)
    return out


def set_store_override(
    group_id: str,
    patch: Dict[str, Any],
    admin_uid: str,
) -> ActivitySettingsOverride:
    ensure_indexes()
    gid = str(group_id).strip()
    try:
        ObjectId(gid)
    except (InvalidId, TypeError) as exc:
        raise ValueError("Invalid group_id") from exc

    before_obj = get_store_override(gid)
    before = before_obj.model_dump() if before_obj else None
    now_dt = _now()
    update_fields: Dict[str, Any] = {
        "group_id": gid,
        "updated_at": now_dt,
        "updated_by": admin_uid,
    }
    for key in ("enabled", "market_enabled"):
        if key in patch:
            update_fields[key] = patch[key]

    _col(SETTINGS_OVERRIDES).update_one(
        {"_id": gid},
        {"$set": update_fields, "$setOnInsert": {"_id": gid}},
        upsert=True,
    )
    after = get_store_override(gid)
    _log_admin_action(
        admin_uid,
        "set_activity_store_override",
        "activity_settings_override",
        gid,
        {"before": before, "after": after.model_dump() if after else None},
    )
    assert after is not None
    return after


def clear_store_override(group_id: str, admin_uid: str) -> bool:
    ensure_indexes()
    gid = str(group_id).strip()
    before_obj = get_store_override(gid)
    before = before_obj.model_dump() if before_obj else None
    res = _col(SETTINGS_OVERRIDES).delete_one({"_id": gid})
    deleted = bool(getattr(res, "deleted_count", 0) > 0)
    if deleted or before is not None:
        _log_admin_action(
            admin_uid,
            "clear_activity_store_override",
            "activity_settings_override",
            gid,
            {"before": before, "after": None},
        )
    return deleted


def resolve_effective_settings(group_id: str) -> ActivitySettings:
    base = get_settings()
    override = get_store_override(group_id)
    if not override:
        return base
    data = base.model_dump(by_alias=True)
    if override.enabled is not None:
        data["enabled"] = override.enabled
    if override.market_enabled is not None:
        data["market_enabled"] = override.market_enabled
    return ActivitySettings.model_validate(data)


# ---------------------------------------------------------------------------
# ActivityJobRuns
# ---------------------------------------------------------------------------


def create_job_run(
    kind: str,
    *,
    target_group_id: Optional[str] = None,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    ensure_indexes()
    rid = run_id or str(uuid4())
    started_at = _aware(now) or _now()
    doc: Dict[str, Any] = {
        "_id": rid,
        "kind": kind,
        "target_group_id": target_group_id,
        "started_at": started_at,
        "finished_at": None,
        "status": "running",
        "sources": {},
        "records_upserted": 0,
        "records_deleted": 0,
        "errors": [],
        "classifier_version": CLASSIFIER_VERSION,
    }
    _col(JOB_RUNS).insert_one(doc)
    return doc


def finish_job_run(
    run_id: str,
    *,
    status: str,
    sources: Optional[Dict[str, Any]] = None,
    records_upserted: int = 0,
    records_deleted: int = 0,
    errors: Optional[List[str]] = None,
    finished_at: Optional[datetime] = None,
) -> None:
    _col(JOB_RUNS).update_one(
        {"_id": run_id},
        {
            "$set": {
                "status": status,
                "sources": sources or {},
                "records_upserted": int(records_upserted),
                "records_deleted": int(records_deleted),
                "errors": list(errors or [])[:20],
                "finished_at": _aware(finished_at) or _now(),
            }
        },
    )


def list_job_runs(limit: int = 20) -> List[Dict[str, Any]]:
    ensure_indexes()
    cursor = _col(JOB_RUNS).find({}).sort("started_at", DESCENDING).limit(max(int(limit), 1))
    out: List[Dict[str, Any]] = []
    for doc in cursor:
        item = dict(doc)
        item["started_at"] = _aware(item.get("started_at"))
        item["finished_at"] = _aware(item.get("finished_at"))
        out.append(item)
    return out


def get_last_successful_run(kinds: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
    ensure_indexes()
    flt: Dict[str, Any] = {"status": "ok"}
    if kinds:
        flt["kind"] = {"$in": list(kinds)}
    doc = _col(JOB_RUNS).find_one(flt, sort=[("started_at", DESCENDING)])
    if not doc:
        return None
    out = dict(doc)
    out["started_at"] = _aware(out.get("started_at"))
    out["finished_at"] = _aware(out.get("finished_at"))
    return out


def get_last_projected_at(group_id: Optional[str] = None) -> Optional[datetime]:
    """Latest successful projection timestamp (either global run or store-specific recalculate)."""
    ensure_indexes()
    if group_id:
        group_run = _col(JOB_RUNS).find_one(
            {"status": "ok", "kind": "group", "target_group_id": str(group_id)},
            sort=[("finished_at", DESCENDING)],
        )
        global_run = _col(JOB_RUNS).find_one(
            {"status": "ok", "kind": {"$in": ["incremental", "full"]}},
            sort=[("finished_at", DESCENDING)],
        )
        candidates = [
            _aware(r.get("finished_at") or r.get("started_at"))
            for r in (group_run, global_run)
            if r is not None
        ]
        candidates = [c for c in candidates if c is not None]
        return max(candidates) if candidates else None

    global_run = get_last_successful_run(["incremental", "full"])
    if not global_run:
        return None
    return _aware(global_run.get("finished_at") or global_run.get("started_at"))
