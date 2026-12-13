"""Dashboard queries: the window can use an index and the group join runs after the page is cut."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from app.repositories import PartRequestRepository as repo
from scripts.create_hot_path_indexes import INDEXES, plan_indexes

CUTOFF = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
CONVERT = {"$convert": {"input": "$createdAt", "to": "date", "onError": None, "onNull": None}}


def _keys(fn, *args, **kwargs):
    db = MagicMock()
    with patch.object(repo.database, "db", db):
        fn(*args, **kwargs)
    stages = db["PartRequests"].aggregate.call_args.args[0]
    return stages, [list(s)[0] for s in stages]


def test_limit_before_lookup_in_find_grouped():
    stages, keys = _keys(repo.find_grouped, {}, 20, 10)
    assert keys.index("$limit") < keys.index("$lookup") < keys.index("$unwind")
    assert keys.index("$sort") < keys.index("$skip") < keys.index("$limit")
    assert stages[keys.index("$sort")]["$sort"] == {"_sortAt": -1, "_id": -1}
    assert stages[keys.index("$unwind")]["$unwind"]["preserveNullAndEmptyArrays"] is True
    assert keys[-1] == "$project"


def test_limit_before_lookup_in_find_unquoted():
    stages, keys = _keys(repo.find_unquoted, {}, [], limit=5)
    assert keys.index("$limit") < keys.index("$lookup") < keys.index("$unwind")
    assert stages[keys.index("$sort")]["$sort"] == {"_sortAt": -1, "_id": -1}
    assert keys[-1] == "$project"


def test_created_since_keeps_text_dates():
    clause = repo.created_since(CUTOFF)
    assert clause == {"$and": [
        {"$or": [{"createdAt": {"$gte": CUTOFF}}, {"createdAt": {"$type": "string"}}]},
        {"$expr": {"$gte": [CONVERT, CUTOFF]}},
    ]}


EXPECTED_NAMES = {
    "PartRequests": {"creatorGroup_status_createdAt", "subscribedSellers_status_createdAt",
                     "subscribedFollowers_status_createdAt", "specific_order_uid"},
    "Offers": {"request_id_group_id", "group_id"},
    "Orders": {"group", "offer_group_id"},
    "Chats": {"requestId", "orderId"},
    "UserRoles": {"user_group_active"},
    "Users": {"uid"},
    "RequestStatusByGroup": {"request_group"},
    "Roles": {"value"},
}


def test_index_plan():
    rows = plan_indexes({}, INDEXES)
    assert {r["action"] for r in rows} == {"create"}
    by_collection = {}
    for r in rows:
        by_collection.setdefault(r["collection"], set()).add(r["name"])
    assert by_collection == EXPECTED_NAMES
    keys = {(r["collection"], r["name"]): r["spec"]["keys"] for r in rows}
    assert keys[("PartRequests", "creatorGroup_status_createdAt")] == [("creatorGroup", 1), ("status", 1), ("createdAt", -1)]
    assert keys[("Orders", "offer_group_id")] == [("offer.group_id", 1)]
    assert keys[("UserRoles", "user_group_active")] == [("user_uid", 1), ("group", 1), ("active", 1)]
    assert not any(r["spec"].get("unique") for r in rows)
