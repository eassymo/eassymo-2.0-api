"""Create the Garage indexes (design 6.1). Run after scripts.backfill_group_car_keys --apply.

The unique partial index {group, plateKey} fails while two cars of a shop still share a plateKey, so
--apply refuses to create it until the backfill has settled them.

Usage:
  python -m scripts.create_group_car_indexes            # dry run: reads only, prints the plan
  python -m scripts.create_group_car_indexes --apply    # creates the missing indexes
"""
import argparse

from pymongo import ASCENDING, DESCENDING

INDEXES = [
    {"collection": "GroupCars", "name": "group_active_id",
     "keys": [("group", ASCENDING), ("active", ASCENDING), ("_id", DESCENDING)]},
    {"collection": "GroupCars", "name": "group_plateKey_unique",
     "keys": [("group", ASCENDING), ("plateKey", ASCENDING)],
     "unique": True, "partialFilterExpression": {"plateKey": {"$gt": ""}}},
    {"collection": "GroupCars", "name": "group_vinKey",
     "keys": [("group", ASCENDING), ("vinKey", ASCENDING)]},
    {"collection": "GroupCarEvents", "name": "vehicleId_at",
     "keys": [("vehicleId", ASCENDING), ("at", DESCENDING)]},
    {"collection": "PartRequests", "name": "vehicleId_createdAt",
     "keys": [("vehicleId", ASCENDING), ("createdAt", DESCENDING)]},
]


def plan_indexes(existing_by_collection, specs=None):
    """One row per spec: exists (same key already indexed, whatever its name), create, or mismatch
    (same key exists but is not unique/partial as required)."""
    rows = []
    for spec in specs or INDEXES:
        wanted_key = list(spec["keys"])
        action = "create"
        for index in existing_by_collection.get(spec["collection"], []):
            if list(dict(index["key"]).items()) != wanted_key:
                continue
            same = (bool(index.get("unique")) == bool(spec.get("unique"))
                    and index.get("partialFilterExpression") == spec.get("partialFilterExpression"))
            action = "exists" if same else "mismatch"
            break
        rows.append({"collection": spec["collection"], "name": spec["name"], "action": action, "spec": spec})
    return rows


def repeated_plate_keys(db):
    """Number of (shop, plateKey) pairs held by more than one car: they block the unique index."""
    rows = db["GroupCars"].aggregate([
        {"$match": {"plateKey": {"$gt": ""}}},
        {"$group": {"_id": {"g": "$group", "k": "$plateKey"}, "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
        {"$count": "repeated"},
    ])
    return next(iter(rows), {}).get("repeated", 0)


def existing_indexes(db):
    out = {}
    for spec in INDEXES:
        name = spec["collection"]
        if name not in out:
            out[name] = list(db[name].list_indexes()) if name in db.list_collection_names() else []
    return out


def create(db, row):
    spec = row["spec"]
    options = {"name": spec["name"]}
    for opt in ("unique", "partialFilterExpression"):
        if opt in spec:
            options[opt] = spec[opt]
    db[spec["collection"]].create_index(spec["keys"], **options)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="report only (this is the default)")
    parser.add_argument("--apply", action="store_true", help="create the missing indexes")
    args = parser.parse_args()

    from app.config import database
    db = database.db
    rows = plan_indexes(existing_indexes(db))
    repeated = repeated_plate_keys(db)
    for r in rows:
        print(f"{r['collection']:15s} {r['name']:24s} {r['action']}")
    print(f"Repeated (shop, plateKey) pairs still in GroupCars: {repeated}")

    if not (args.apply and not args.dry_run):
        print("Dry run: nothing written. Re-run with --apply to create the indexes.")
        return
    blocked = repeated and any(r["name"] == "group_plateKey_unique" and r["action"] == "create" for r in rows)
    if any(r["action"] == "mismatch" for r in rows):
        print("Refusing: an index with the same key exists with different options; fix it by hand.")
        return
    for r in rows:
        if r["action"] != "create":
            continue
        if blocked and r["name"] == "group_plateKey_unique":
            print("Skipped group_plateKey_unique: run scripts.backfill_group_car_keys --apply first.")
            continue
        create(db, r)
        print(f"Created {r['name']}")


if __name__ == "__main__":
    main()
