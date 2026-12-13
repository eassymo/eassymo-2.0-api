"""Read-only measurement of the API hot paths against the database in .env.

Prints endpoint, status, mongo commands, ms and response bytes for the endpoints the performance
plan rewrites, so the numbers can be compared before and after.

  .venv/bin/python -m scripts.measure_hot_paths [--json out.json]

Only GET requests and reads. The app lifespan is never entered, so background threads don't start.
Firebase token verification is patched so the bearer token is the uid.
"""
import argparse
import collections
import json
import time
from datetime import date, timedelta

from bson import ObjectId
from pymongo import monitoring

_IGNORED = {"ping", "hello", "isMaster", "ismaster", "endSessions", "saslStart", "saslContinue"}


class _Counter(monitoring.CommandListener):
    def __init__(self):
        self.reset()

    def reset(self):
        self.total = 0
        self.by_command = collections.Counter()

    def started(self, event):
        if event.command_name in _IGNORED:
            return
        self.total += 1
        self.by_command[f"{event.command_name}:{event.command.get(event.command_name)}"] += 1

    def succeeded(self, event):
        pass

    def failed(self, event):
        pass


_counter = _Counter()
monitoring.register(_counter)  # must happen before the Mongo client is created

import app.middleware.auth_middleware as auth_middleware  # noqa: E402
from app.config import database  # noqa: E402

auth_middleware.verify_firebase_token = lambda token: {"uid": token}

import main  # noqa: E402
from app.services import authz  # noqa: E402
from tests.asgi_client import AsgiClient  # noqa: E402


def _group_owner(db, group_id):
    group = db.groups.find_one({"_id": ObjectId(str(group_id))})
    return group["owner"] if group else None


def _busiest(db):
    real = {"$match": {"creatorGroup": {"$regex": "^[0-9a-f]{24}$"}}}  # skip non-ObjectId fixture groups
    buyer = list(db.PartRequests.aggregate([
        real, {"$group": {"_id": "$creatorGroup", "n": {"$sum": 1}}}, {"$sort": {"n": -1}}, {"$limit": 1}]))[0]["_id"]
    seller = list(db.PartRequests.aggregate([
        real, {"$unwind": "$subscribedSellers"}, {"$match": {"subscribedSellers": {"$regex": "^[0-9a-f]{24}$"}}},
        {"$group": {"_id": "$subscribedSellers", "n": {"$sum": 1}}},
        {"$sort": {"n": -1}}, {"$limit": 1}]))[0]["_id"]
    widest = list(db.PartRequests.aggregate([
        real, {"$project": {"creatorGroup": 1, "n": {"$size": {"$ifNull": ["$subscribedSellers", []]}}}},
        {"$sort": {"n": -1}}, {"$limit": 1}]))[0]
    return str(buyer), str(seller), widest


def _call(client, label, uid, group_id, url, results):
    _counter.reset()
    started = time.perf_counter()
    response = client.get(url, headers={"Authorization": f"Bearer {uid}", "groupselected": str(group_id)})
    ms = (time.perf_counter() - started) * 1000
    results.append({
        "endpoint": label, "status": response.status_code, "mongo_commands": _counter.total,
        "ms": round(ms), "bytes": len(response.text.encode()), "commands": dict(_counter.by_command.most_common(8)),
    })


def measure():
    db = database.db
    buyer_group, seller_group, widest = _busiest(db)
    buyer_uid, seller_uid = _group_owner(db, buyer_group), _group_owner(db, seller_group)
    since = (date.today() - timedelta(days=6)).isoformat()
    client = AsgiClient(main.app)
    results = []
    cases = [
        ("buyer GET /chat/unread-summary", buyer_uid, buyer_group, "/chat/unread-summary"),
        ("seller GET /chat/unread-summary", seller_uid, seller_group, "/chat/unread-summary"),
        ("buyer GET /partRequest/grouped", buyer_uid, buyer_group,
         f"/partRequest/grouped?group_id={buyer_group}&group_role=1&open_only=true&since={since}"),
        ("seller GET /partRequest/grouped", seller_uid, seller_group,
         f"/partRequest/grouped?group_id={seller_group}&group_role=2&open_only=true&since={since}"),
        ("seller GET /partRequest/grouped/counts", seller_uid, seller_group,
         f"/partRequest/grouped/counts?group_id={seller_group}&group_role=2&since={since}"),
    ]
    offers_group = str(widest["creatorGroup"])
    offers_uid = _group_owner(db, offers_group)
    cases.append((f"buyer GET /offer/offers-by-groups/{widest['_id']} ({widest['n']} stores)", offers_uid, offers_group,
                  f"/offer/offers-by-groups/{widest['_id']}"))
    for label, uid, group_id, url in cases:
        _call(client, label, uid, group_id, url, results)

    _counter.reset()
    started = time.perf_counter()
    authz.effective_grants(buyer_uid, buyer_group)
    results.append({
        "endpoint": "authz.effective_grants (buyer owner)", "status": None, "mongo_commands": _counter.total,
        "ms": round((time.perf_counter() - started) * 1000), "bytes": None,
        "commands": dict(_counter.by_command.most_common(8)),
    })
    return results


def main_cli():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", dest="json_path", help="also write the results to this file")
    args = parser.parse_args()
    results = measure()
    print(f"{'endpoint':72} {'status':>6} {'mongo':>6} {'ms':>6} {'bytes':>9}")
    for r in results:
        print(f"{r['endpoint']:72} {str(r['status']):>6} {r['mongo_commands']:>6} {r['ms']:>6} {str(r['bytes']):>9}")
    if args.json_path:
        with open(args.json_path, "w") as handle:
            json.dump({"measured_on": date.today().isoformat(), "results": results}, handle, indent=2)


if __name__ == "__main__":
    main_cli()
