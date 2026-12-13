"""The hot-path index script reuses the Garage plan and writes nothing unless --apply is given."""
from unittest.mock import MagicMock, patch

from scripts import create_group_car_indexes as garage
from scripts import create_hot_path_indexes as hot


def test_reuses_the_garage_planner():
    assert hot.plan_indexes is garage.plan_indexes


def test_existing_index_by_key_is_skipped():
    existing = {"Users": [{"name": "mine", "key": {"uid": 1}}]}
    plan = {(r["collection"], r["name"]): r["action"] for r in hot.plan_indexes(existing, hot.INDEXES)}
    assert plan[("Users", "uid")] == "exists"
    assert plan[("Roles", "value")] == "create"


def test_default_run_creates_nothing():
    db = MagicMock()
    db.list_collection_names.return_value = []
    with patch("app.config.database.db", db):
        hot.main([])
    for call in db.mock_calls:
        assert "create_index" not in str(call)


def test_apply_creates_the_missing_indexes():
    db = MagicMock()
    db.list_collection_names.return_value = []
    with patch("app.config.database.db", db):
        hot.main(["--apply"])
    # a MagicMock hands every collection the same child, so count all calls on it
    created = [c.kwargs["name"] for c in db["Users"].create_index.call_args_list]
    assert created == [spec["name"] for spec in hot.INDEXES]
