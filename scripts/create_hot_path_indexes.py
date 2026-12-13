"""Create the indexes the hot read paths (dashboard, chat unread, offers, authz) filter on.

All are non-unique. MongoDB 4.2+ builds every index without blocking reads or writes, so no `background` flag is needed.
Reuses the planner of scripts.create_group_car_indexes: an index whose key already exists is skipped, whatever its name.

Usage:
  python -m scripts.create_hot_path_indexes            # dry run: reads only, prints the plan
  python -m scripts.create_hot_path_indexes --apply    # creates the missing indexes
"""
import argparse
from typing import Optional

from pymongo import ASCENDING, DESCENDING

from scripts.create_group_car_indexes import create, plan_indexes


def _index(collection, name, *keys):
    return {"collection": collection, "name": name, "keys": list(keys)}


INDEXES = [
    _index("PartRequests", "creatorGroup_status_createdAt", ("creatorGroup", ASCENDING), ("status", ASCENDING), ("createdAt", DESCENDING)),
    _index("PartRequests", "subscribedSellers_status_createdAt", ("subscribedSellers", ASCENDING), ("status", ASCENDING), ("createdAt", DESCENDING)),
    _index("PartRequests", "subscribedFollowers_status_createdAt", ("subscribedFollowers", ASCENDING), ("status", ASCENDING), ("createdAt", DESCENDING)),
    _index("PartRequests", "specific_order_uid", ("specific_order_uid", ASCENDING)),
    _index("Offers", "request_id_group_id", ("request_id", ASCENDING), ("group_id", ASCENDING)),
    _index("Offers", "group_id", ("group_id", ASCENDING)),
    _index("Orders", "group", ("group", ASCENDING)),
    _index("Orders", "offer_group_id", ("offer.group_id", ASCENDING)),
    _index("Chats", "requestId", ("requestId", ASCENDING)),
    _index("Chats", "orderId", ("orderId", ASCENDING)),
    _index("UserRoles", "user_group_active", ("user_uid", ASCENDING), ("group", ASCENDING), ("active", ASCENDING)),
    _index("Users", "uid", ("uid", ASCENDING)),
    _index("RequestStatusByGroup", "request_group", ("request_id", ASCENDING), ("group_id", ASCENDING)),
    _index("Roles", "value", ("value", ASCENDING)),
]


def existing_indexes(db):
    names = set(db.list_collection_names())
    return {c: (list(db[c].list_indexes()) if c in names else []) for c in {s["collection"] for s in INDEXES}}


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="create the missing indexes (default: dry run)")
    args = parser.parse_args(argv)

    from app.config import database
    db = database.db
    rows = plan_indexes(existing_indexes(db), INDEXES)
    for r in rows:
        print(f"{r['collection']:22s} {r['name']:40s} {r['action']}")

    if not args.apply:
        print("Dry run: nothing written. Re-run with --apply to create the indexes.")
        return 0
    if any(r["action"] == "mismatch" for r in rows):
        print("Refusing: an index with the same key exists with different options; fix it by hand.")
        return 1
    for r in rows:
        if r["action"] == "create":
            create(db, r)
            print(f"Created {r['name']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
