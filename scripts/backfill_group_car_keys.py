"""Fill plateKey / vinKey on GroupCars and settle repeated plates per shop (Garage design 6.1, 10).

Per shop, when several cars share a plateKey, the car with the newest part request keeps it; the others get
plateKey null and plateConflict true (their plate text is kept). Run this before create_group_car_indexes.py.

Usage:
  python -m scripts.backfill_group_car_keys            # dry run: reads only, prints counts
  python -m scripts.backfill_group_car_keys --apply    # writes
"""
import argparse
from collections import defaultdict
from datetime import datetime, timezone

from pymongo.errors import DuplicateKeyError

from app.services.group_car_keys import plate_key, vin_key

_MIN = datetime.min.replace(tzinfo=timezone.utc)


def _as_utc(value):
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _plate_groups(cars):
    groups = defaultdict(list)
    for car in cars:
        key = plate_key(car.get("licensePlate"))
        if key:
            groups[(str(car.get("group")), key)].append(car)
    return groups


def conflicting_car_ids(cars):
    """Ids (as text) of every car that shares its plate with another car of the same shop."""
    return [str(c["_id"]) for group in _plate_groups(cars).values() if len(group) > 1 for c in group]


def resolve_plate_conflicts(cars, newest_request_at):
    """Compute the writes that fill plateKey/vinKey and settle repeated plates.

    `newest_request_at` maps str(car id) to the time of the car's newest part request (missing = none).
    Returns (updates, conflicts): updates are {"_id", "set", "unset", "read"} ("read" is the plate and VIN the keys come from) for cars whose stored fields differ
    (a missing key counts as null), those that free a plate first; conflicts list each repeated plate.
    """
    losers = set()
    conflicts = []
    for (group, key), members in sorted(_plate_groups(cars).items()):
        if len(members) < 2:
            continue
        ranked = sorted(
            members,
            key=lambda c: (_as_utc(newest_request_at.get(str(c["_id"]))) or _MIN, c["_id"]),
            reverse=True,
        )
        keeper, others = ranked[0], ranked[1:]
        losers.update(c["_id"] for c in others)
        conflicts.append({"group": group, "plateKey": key, "keeper": keeper["_id"],
                          "others": [c["_id"] for c in others]})

    updates = []
    for car in cars:
        loser = car["_id"] in losers
        wanted = {"plateKey": None if loser else plate_key(car.get("licensePlate")),
                  "vinKey": vin_key(car.get("vin"))}
        changes = {k: v for k, v in wanted.items() if car.get(k) != v}
        unset = []
        if loser:
            if car.get("plateConflict") is not True:
                changes["plateConflict"] = True
        elif "plateConflict" in car:
            unset.append("plateConflict")
        if changes or unset:
            updates.append({"_id": car["_id"], "set": changes, "unset": unset,
                            "read": {"licensePlate": car.get("licensePlate"), "vin": car.get("vin")}})
    # Writes that null a plate go first, so a unique index (if already there) never sees two holders.
    updates.sort(key=lambda u: u["set"].get("plateKey", "x") is not None)
    return updates, conflicts


def load_newest_request_at(db, car_ids):
    """{str(car id): newest part request time} for these cars, one read-only aggregate."""
    ids = [str(i) for i in car_ids]
    if not ids:
        return {}
    rows = db["PartRequests"].aggregate([
        {"$match": {"vehicleId": {"$in": ids}}},
        {"$group": {
            "_id": "$vehicleId",
            "at": {"$max": {"$convert": {"input": "$createdAt", "to": "date", "onError": None, "onNull": None}}},
            "lastId": {"$max": "$_id"},
        }},
    ])
    out = {}
    for row in rows:
        at = row.get("at") or (row["lastId"].generation_time if row.get("lastId") else None)
        if at:
            out[str(row["_id"])] = at
    return out


def report(cars, updates, conflicts):
    keys = {"plateKey": 0, "vinKey": 0, "plateConflict": 0, "plateConflictCleared": 0}
    for u in updates:
        for name in ("plateKey", "vinKey", "plateConflict"):
            if u["set"].get(name) is not None:
                keys[name] += 1
        keys["plateConflictCleared"] += len(u["unset"])
    shops = {c["group"] for c in conflicts}
    lines = [
        f"GroupCars scanned: {len(cars)}",
        f"Cars to update: {len(updates)} (plateKey set {keys['plateKey']}, vinKey set {keys['vinKey']}, "
        f"plateConflict set {keys['plateConflict']}, plateConflict cleared {keys['plateConflictCleared']})",
        f"Repeated plates: {len(conflicts)} in {len(shops)} shops; cars losing their plateKey: "
        f"{sum(len(c['others']) for c in conflicts)}",
    ]
    for c in conflicts:
        lines.append(f"  shop={c['group']} keeper={c['keeper']} others={','.join(str(o) for o in c['others'])}")
    return "\n".join(lines)


def apply(db, updates):
    """Write each update only while the car still has the plate and VIN it was read with.

    A car edited meanwhile is skipped (a re-run picks it up). A unique-index clash on the plate key marks that car
    as a conflict (plateKey null, plateConflict true) and the run goes on. Returns the counts."""
    stats = {"applied": 0, "skipped": 0, "conflicted": 0}
    for u in updates:
        flt = {"_id": u["_id"], "licensePlate": u["read"]["licensePlate"], "vin": u["read"]["vin"]}
        op = {}
        if u["set"]:
            op["$set"] = u["set"]
        if u["unset"]:
            op["$unset"] = {k: "" for k in u["unset"]}
        try:
            result = db["GroupCars"].update_one(flt, op)
        except DuplicateKeyError:
            fallback = {"$set": {**u["set"], "plateKey": None, "plateConflict": True}}
            result = db["GroupCars"].update_one(flt, fallback)
            stats["conflicted"] += result.matched_count
            stats["skipped"] += 1 - result.matched_count
            continue
        stats["applied" if result.matched_count else "skipped"] += 1
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="report only (this is the default)")
    parser.add_argument("--apply", action="store_true", help="write changes")
    args = parser.parse_args()

    from app.config import database
    db = database.db
    cars = list(db["GroupCars"].find({}, {"group": 1, "licensePlate": 1, "vin": 1, "plateKey": 1,
                                          "vinKey": 1, "plateConflict": 1}))
    newest = load_newest_request_at(db, conflicting_car_ids(cars))
    updates, conflicts = resolve_plate_conflicts(cars, newest)
    print(report(cars, updates, conflicts))
    if args.apply and not args.dry_run:
        stats = apply(db, updates)
        print(f"Applied: {stats['applied']}; skipped (changed meanwhile, re-run to catch them): {stats['skipped']}; "
              f"marked as plate conflict after a duplicate key: {stats['conflicted']}.")
    else:
        print("Dry run: nothing written. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
