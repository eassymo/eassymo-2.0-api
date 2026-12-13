"""Inicio's day window: `since` keeps requests from that Mexico day on, capped at 30 days back."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.services import PartRequestService as svc

NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)  # 12:00 in Mexico City
CONVERT = {"$convert": {"input": "$createdAt", "to": "date", "onError": None, "onNull": None}}


def _since_clause(filters):
    return [c for c in filters["$and"] if any("$expr" in part for part in c.get("$and", []))]


def _window(cutoff):
    """created_since's shape: an index-friendly first clause, then the exact date test."""
    return {"$and": [
        {"$or": [{"createdAt": {"$gte": cutoff}}, {"createdAt": {"$type": "string"}}]},
        {"$expr": {"$gte": [CONVERT, cutoff]}},
    ]}


def _cutoff(clause):
    return clause["$and"][1]["$expr"]["$gte"][1]


def test_since_keeps_requests_from_that_mexico_day_on():
    clause = svc.since_match("2026-12-04", NOW)
    assert clause == _window(datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc))


def test_since_is_clamped_to_30_days():
    clause = svc.since_match("2026-09-01", NOW)
    assert _cutoff(clause) == datetime(2026, 11, 11, 6, 0, tzinfo=timezone.utc)


def test_since_uses_the_mexico_day_late_at_night():
    late = datetime(2026, 12, 10, 5, 30, tzinfo=timezone.utc)  # 23:30 on the 9th in Mexico
    clause = svc.since_match("2026-09-01", late)
    assert _cutoff(clause) == datetime(2026, 11, 10, 6, 0, tzinfo=timezone.utc)


def test_since_missing_adds_nothing():
    assert svc.since_match(None, NOW) is None
    assert svc.since_match("", NOW) is None


def test_since_invalid_is_a_400():
    with pytest.raises(HTTPException) as err:
        svc.since_match("10/12/2026", NOW)
    assert err.value.status_code == 400


def test_list_applies_since():
    with patch.object(svc, "_now", return_value=NOW), \
            patch.object(svc.partRequestRepository, "find_grouped", return_value=[]) as find:
        svc.find_grouped("g1", "1", None, None, None, None, None, open_only=True, since="2026-12-04")
    assert _since_clause(find.call_args.args[0]) == [svc.since_match("2026-12-04", NOW)]


def test_list_without_since_is_unchanged():
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[]) as find:
        svc.find_grouped("g1", "1", None, None, None, None, None, open_only=True)
    assert _since_clause(find.call_args.args[0]) == []


def test_state_filter_reads_only_the_window():
    with patch.object(svc, "_now", return_value=NOW), \
            patch.object(svc.partRequestRepository, "find_open_for_states", return_value=[]) as open_docs, \
            patch.object(svc.offerRepository, "find_state_offers", return_value=[]):
        svc.find_grouped("g1", "2", None, None, None, None, None, 1, 10, "unquoted", since="2026-12-04")
    assert len(_since_clause(open_docs.call_args.args[0])) == 1


def test_counts_take_since():
    with patch.object(svc, "_now", return_value=NOW), \
            patch.object(svc.partRequestRepository, "find_open_for_states", return_value=[]) as open_docs, \
            patch.object(svc.offerRepository, "find_state_offers", return_value=[]):
        svc.count_grouped_states("g1", "1", since="2026-12-04")
    assert _since_clause(open_docs.call_args.args[0]) == [svc.since_match("2026-12-04", NOW)]


def test_routes_pass_since():
    from app.routers.PartRequestRouter import find_grouped, find_grouped_counts

    with patch.object(svc, "find_grouped", return_value={"data": []}) as grouped, \
            patch("app.routers.PartRequestRouter.check_group_scope"):
        find_grouped(MagicMock(), "g1", "2", None, None, None, None, None, 1, 10, None, True, "2026-12-04")
    assert grouped.call_args.kwargs.get("since") == "2026-12-04"
    with patch.object(svc, "count_grouped_states", return_value={}) as counts, \
            patch("app.routers.PartRequestRouter.check_group_scope"):
        find_grouped_counts(MagicMock(), group_id="g1", group_role="1", since="2026-12-04")
    counts.assert_called_once_with("g1", "1", since="2026-12-04")
