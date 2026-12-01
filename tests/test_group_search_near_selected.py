"""Client autocomplete: group search sorted by distance from the seller's selected store."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import GroupService as svc

ME = "64b0000000000000000000ff"
HERE = {"type": "Point", "coordinates": [-97.12, 18.83]}


def _request():
    return SimpleNamespace(state=SimpleNamespace(_state={"user": {"uid": "u1"}, "groupSelected": ME}))


def _cursor(docs):
    cursor = MagicMock()
    cursor.sort.return_value.limit.return_value = docs
    cursor.__iter__.return_value = iter(docs)
    return cursor


def _patches(selected, near_docs, plain_docs):
    return (
        patch("app.services.GroupService.groupRepository.find_by_id", return_value=selected),
        patch("app.services.GroupService.groupRepository.geo_near", return_value=near_docs),
        patch("app.services.GroupService.groupRepository.find", return_value=_cursor(plain_docs)),
        patch("app.services.GroupService.partRequestInviteRepository.find", return_value=[]),
    )


def test_near_search_sorts_by_distance_and_reports_km():
    near = [
        {"_id": "64b000000000000000000001", "name": "Franco 4", "distance_meters": 130.4},
        {"_id": "64b000000000000000000002", "name": "Franco 3", "distance_meters": 4801.0},
    ]
    p1, p2, p3, p4 = _patches({"_id": ME, "location": HERE}, near, [])
    with p1, p2 as geo, p3, p4:
        result = svc.find(_request(), {"search_argument": "fran", "near_selected": True, "limit": 4})

    assert [g.name for g in result] == ["Franco 4", "Franco 3"]
    assert [g.distance_km for g in result] == [0.13, 4.8]
    near_arg, query, limit = geo.call_args.args
    assert near_arg == HERE
    assert limit == 4
    assert {"_id": {"$ne": svc._object_id_or_raw(ME)}} in query["$and"]


def test_near_search_appends_unlocated_matches_by_name_after_located_ones():
    near = [{"_id": "64b000000000000000000001", "name": "Franco 4", "distance_meters": 100}]
    plain = [{"_id": "64b000000000000000000003", "name": "Franco sin mapa"}]
    p1, p2, p3, p4 = _patches({"_id": ME, "location": HERE}, near, plain)
    with p1, p2, p3 as plain_find, p4:
        result = svc.find(_request(), {"search_argument": "fran", "near_selected": True, "limit": 4})

    assert [g.name for g in result] == ["Franco 4", "Franco sin mapa"]
    assert result[1].distance_km is None
    query = plain_find.call_args.args[0]
    assert {"location.coordinates": {"$exists": False}} in query["$and"]
    plain_find.return_value.sort.return_value.limit.assert_called_with(3)


def test_near_search_without_seller_location_falls_back_to_name_order():
    plain = [{"_id": "64b000000000000000000003", "name": "Franco"}]
    p1, p2, p3, p4 = _patches({"_id": ME}, [], plain)
    with p1, p2 as geo, p3 as plain_find, p4:
        result = svc.find(_request(), {"search_argument": "fran", "near_selected": True, "limit": 4})

    geo.assert_not_called()
    assert [g.name for g in result] == ["Franco"]
    assert result[0].distance_km is None
    query = plain_find.call_args.args[0]
    assert {"_id": {"$ne": svc._object_id_or_raw(ME)}} in query["$and"]
    plain_find.return_value.sort.return_value.limit.assert_called_with(4)


def test_plain_search_has_no_distance():
    plain = [{"_id": "64b000000000000000000003", "name": "Franco"}]
    p1, p2, p3, p4 = _patches({"_id": ME, "location": HERE}, [], plain)
    with p1 as by_id, p2 as geo, p3, p4:
        result = svc.find(_request(), {"search_argument": "fran"})

    by_id.assert_not_called()
    geo.assert_not_called()
    assert result[0].distance_km is None
    assert "distance_km" in result[0].toJson()


def test_limit_is_capped_at_the_search_limit():
    assert svc._near_limit(None) == svc.GROUP_SEARCH_RESULT_LIMIT
    assert svc._near_limit(500) == svc.GROUP_SEARCH_RESULT_LIMIT
    assert svc._near_limit(0) == 1
    assert svc._near_limit(4) == 4


def test_near_search_skips_the_per_group_invite_lookups():
    near = [{"_id": "64b000000000000000000001", "name": "Franco 4", "distance_meters": 100}]
    p1, p2, p3, p4 = _patches({"_id": ME, "location": HERE}, near, [])
    with p1, p2, p3, p4 as invites:
        svc.find(_request(), {"search_argument": "fran", "near_selected": True, "limit": 4})

    invites.assert_not_called()
