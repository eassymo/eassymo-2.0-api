"""Create Actividad, 2dsphere, and additive source change-discovery indexes.

Reuses the planner of scripts.create_group_car_indexes: an index whose key already exists is skipped,
whatever its name. Checks for malformed `groups.location` documents before creating the 2dsphere index.

Usage:
  python -m scripts.create_activity_indexes            # dry run: reads only, prints the plan
  python -m scripts.create_activity_indexes --apply    # creates the missing indexes
"""

from __future__ import annotations

import argparse
from typing import Any, Dict, List, Optional

from pymongo import ASCENDING, DESCENDING

from app.services.activity.projector import is_valid_geojson_point
from scripts.create_group_car_indexes import create, plan_indexes


def _index(collection: str, name: str, *keys) -> Dict[str, Any]:
    return {"collection": collection, "name": name, "keys": list(keys)}


INDEXES: List[Dict[str, Any]] = [
    # Geo index required by ActivityMarket $geoNear
    _index("groups", "location_2dsphere", ("location", "2dsphere")),
    # ActivityRecords
    _index("ActivityRecords", "group_side_createdAt", ("group_id", ASCENDING), ("side", ASCENDING), ("created_at", DESCENDING)),
    _index(
        "ActivityRecords",
        "group_side_outcome_createdAt",
        ("group_id", ASCENDING),
        ("side", ASCENDING),
        ("outcome", ASCENDING),
        ("created_at", DESCENDING),
    ),
    _index(
        "ActivityRecords",
        "group_side_actor_createdAt",
        ("group_id", ASCENDING),
        ("side", ASCENDING),
        ("actor_uid", ASCENDING),
        ("created_at", DESCENDING),
    ),
    _index("ActivityRecords", "request_id", ("request_id", ASCENDING)),
    _index("ActivityRecords", "folio_id", ("folio_id", ASCENDING)),
    _index("ActivityRecords", "side_outcome_createdAt", ("side", ASCENDING), ("outcome", ASCENDING), ("created_at", ASCENDING)),
    _index("ActivityRecords", "run_id", ("run_id", ASCENDING)),
    # ActivityDaily
    _index("ActivityDaily", "group_side_day", ("group_id", ASCENDING), ("side", ASCENDING), ("day", DESCENDING)),
    # ActivityMarket
    _index("ActivityMarket", "group_side_days", ("group_id", ASCENDING), ("side", ASCENDING), ("days", ASCENDING)),
    # ActivityJobRuns
    _index("ActivityJobRuns", "kind_status_startedAt", ("kind", ASCENDING), ("status", ASCENDING), ("started_at", DESCENDING)),
    _index("ActivityJobRuns", "started_at", ("started_at", DESCENDING)),
    # Additive source change-discovery indexes (all non-unique)
    _index("PartRequests", "updatedAt", ("updatedAt", ASCENDING)),
    _index("Offers", "updatedAt", ("updatedAt", ASCENDING)),
    _index("OffersArchive", "withdrawal_at", ("withdrawal.at", ASCENDING)),
    _index("OffersArchive", "discard_at", ("discard.at", ASCENDING)),
    _index("Orders", "updated_at", ("updated_at", ASCENDING)),
    _index("RequestStatusByGroup", "updatedAt", ("updatedAt", ASCENDING)),
    _index("MostradorFolios", "updated_at", ("updated_at", ASCENDING)),
    _index("notifications", "metaData_offerId_createdAt", ("metaData.offerId", ASCENDING), ("createdAt", ASCENDING)),
    _index("notifications", "createdAt", ("createdAt", ASCENDING)),
]


def existing_indexes(db) -> Dict[str, List[Dict[str, Any]]]:
    names = set(db.list_collection_names())
    collections = {s["collection"] for s in INDEXES}
    return {c: (list(db[c].list_indexes()) if c in names else []) for c in collections}


def find_malformed_locations(db, limit: int = 50) -> List[Dict[str, Any]]:
    """Find groups documents whose non-null `location` field is not a valid GeoJSON Point."""
    names = set(db.list_collection_names())
    if "groups" not in names and not hasattr(db["groups"], "find"):
        return []
    malformed: List[Dict[str, Any]] = []
    for doc in db["groups"].find({"location": {"$exists": True, "$ne": None}}, {"_id": 1, "name": 1, "location": 1}):
        if not is_valid_geojson_point(doc.get("location")):
            malformed.append({"_id": str(doc.get("_id")), "name": doc.get("name"), "location": doc.get("location")})
            if len(malformed) >= limit:
                break
    return malformed


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report only (default)")
    parser.add_argument("--apply", action="store_true", help="create the missing indexes (default: dry run)")
    args = parser.parse_args(argv)

    from app.config import database

    db = database.db
    rows = plan_indexes(existing_indexes(db), INDEXES)
    malformed = find_malformed_locations(db)

    for r in rows:
        print(f"{r['collection']:22s} {r['name']:32s} {r['action']}")

    if malformed:
        print(f"WARNING: {len(malformed)} group(s) have malformed `location` (blocking location_2dsphere):")
        for item in malformed:
            print(f"  - _id={item['_id']} name={item.get('name')!r} location={item.get('location')!r}")
    else:
        print("groups.location GeoJSON check: OK (0 malformed locations).")

    if not (args.apply and not args.dry_run):
        print("Dry run: nothing written. Re-run with --apply to create the indexes.")
        return 0

    if any(r["action"] == "mismatch" for r in rows):
        print("Refusing: an index with the same key exists with different options; fix it by hand.")
        return 1

    for r in rows:
        if r["action"] != "create":
            continue
        if r["name"] == "location_2dsphere" and malformed:
            print("Skipped location_2dsphere: fix malformed groups.location documents first.")
            continue
        create(db, r)
        print(f"Created {r['collection']}.{r['name']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
