"""Inicio search on the grouped list, and the shortcuts the search sheet opens with."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId

from app.services import PartRequestService as svc
from app.services import search_terms as st


def _list_filters(role, text):
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[]) as find, \
            patch.object(svc.groupRepository, "ids_by_name_pattern", return_value=["g9"]) as shops:
        svc.find_grouped("g1", role, None, None, None, None, text, open_only=True)
    return find.call_args.args[0], shops


def test_search_words_go_in_and_not_a_top_level_or():
    filters, _ = _list_filters("1", "balatas jetta")
    assert "$or" not in filters
    clauses = [c for c in filters["$and"] if "$and" in c]
    assert len(clauses) == 1 and len(clauses[0]["$and"]) == 2


def test_search_of_only_symbols_adds_nothing():
    filters, shops = _list_filters("1", "(")
    assert not [c for c in filters["$and"] if "$and" in c]
    shops.assert_not_called()


def test_buyer_search_never_looks_up_shops():
    _, shops = _list_filters("1", "franco")
    shops.assert_not_called()


def test_seller_search_matches_the_buyer_shop_name():
    filters, shops = _list_filters("2", "franco")
    shops.assert_called_once_with(st.word_pattern("franco"))
    word = [c for c in filters["$and"] if "$and" in c][0]["$and"][0]["$or"]
    assert {"creatorGroup": {"$in": ["g9"]}} in word


# ---- shortcuts ---------------------------------------------------------------

import json
import pytest
from fastapi import HTTPException
from starlette.routing import Match

from app.routers.PartRequestRouter import partRequestRouter


def _row(rid, part, vehicle=None, vehicle_id=None, buyer=None, buyer_name=None, at=None):
    return {
        "_id": ObjectId(rid), "status": "Created", "vehicleId": vehicle_id,
        "vehicleInformation": vehicle, "part": {"tipoParteDescripcion": part},
        "creatorGroup": buyer, "group_info": {"name": buyer_name} if buyer_name else None,
        "_sortAt": at or datetime(2026, 12, 9, tzinfo=timezone.utc),
    }


JETTA = {"maker": "Volkswagen", "model": "Jetta", "subModel": "VA3", "year": 2019}
TSURU = {"maker": "Nissan", "model": "Tsuru", "subModel": "-", "year": 2007}
ID = ["%024x" % n for n in range(1, 40)]


def _shortcuts(role, rows, offers=()):
    with patch.object(svc.partRequestRepository, "open_shortcut_rows", return_value=rows) as find, \
            patch.object(svc.offerRepository, "find_state_offers", return_value=list(offers)):
        out = svc.search_shortcuts("g1", role)
    return out, find.call_args.args[0]


def test_buyer_groups_a_car_and_takes_its_most_urgent_state():
    rows = [_row(ID[0], "Balatas delanteras", JETTA, "v1"), _row(ID[1], "Abrazadera de barra", JETTA, "v1"),
            _row(ID[2], "Filtro", TSURU, "v2")]
    offers = [{"request_id": ID[1], "status": "Created"}]
    out, filters = _shortcuts("1", rows, offers)
    assert filters["status"] == "Created"
    assert out["shops"] == []
    jetta, tsuru = out["cars"]
    assert jetta["key"] == "v1" and jetta["vehicle_id"] == "v1"
    assert jetta["label"] == "Volkswagen Jetta VA3 2019"
    assert jetta["parts"] == ["Balatas delanteras", "Abrazadera de barra"] and jetta["count"] == 2
    assert jetta["state"] == "offers"
    assert tsuru["label"] == "Nissan Tsuru 2007" and tsuru["state"] == "waiting"


def test_seller_cars_are_per_buyer_and_exclude_their_own_store():
    rows = [_row(ID[0], "Faro", JETTA, None, "b1", "Franco 2"), _row(ID[1], "Faro", JETTA, None, "b2", "Taller Hernández")]
    out, filters = _shortcuts("2", rows)
    assert {"creatorGroup": {"$ne": "g1"}} in filters["$and"]
    assert [c["key"] for c in out["cars"]] == ["b1||Volkswagen Jetta VA3 2019", "b2||Volkswagen Jetta VA3 2019"]
    assert out["cars"][0]["buyer_name"] == "Franco 2" and out["cars"][0]["state"] == "unquoted"


def test_seller_state_priority_and_shops_by_count():
    rows = [_row(ID[0], "Faro", JETTA, "v1", "b1", "Franco 2"), _row(ID[1], "Espejo", JETTA, "v1", "b1", "Franco 2"),
            _row(ID[2], "Filtro", TSURU, "v2", "b2", "Taller Hernández")]
    offers = [{"request_id": ID[0], "status": "Created"}]
    out, _ = _shortcuts("2", rows, offers)
    assert out["cars"][0]["state"] == "unquoted"
    assert out["shops"] == [{"group_id": "b1", "name": "Franco 2", "count": 2},
                            {"group_id": "b2", "name": "Taller Hernández", "count": 1}]


def test_caps_cars_at_20_and_parts_at_3():
    rows = [_row(ID[n], "Faro", {"maker": "M", "model": str(n)}, "v%d" % n, "b%d" % (n % 10), "S%d" % (n % 10))
            for n in range(25)]
    rows += [_row(ID[30 + n], "Pieza %d" % n, JETTA, "vj", "b1", "S1") for n in range(5)]
    out, _ = _shortcuts("2", rows)
    assert len(out["cars"]) == 20
    assert len(out["shops"]) == 10
    jetta = [c for c in out["cars"] if c["vehicle_id"] == "vj"]
    assert not jetta or len(jetta[0]["parts"]) <= 3


def test_newest_at_is_utc_even_from_a_naive_datetime():
    out, _ = _shortcuts("1", [_row(ID[0], "Faro", JETTA, "v1", at=datetime(2026, 12, 10, 2, 0))])
    assert out["cars"][0]["newest_at"] == "2026-12-10T02:00:00+00:00"


def test_a_request_with_no_car_is_its_own_entry():
    out, _ = _shortcuts("1", [_row(ID[0], "Faro"), _row(ID[1], "Espejo")])
    assert [c["key"] for c in out["cars"]] == ["request:" + ID[0], "request:" + ID[1]]
    assert out["cars"][0]["label"] == "Vehículo"


def test_shortcuts_bad_role_is_a_400():
    with pytest.raises(HTTPException) as err:
        svc.search_shortcuts("g1", "x")
    assert err.value.status_code == 400


def test_shortcuts_route_wraps_body_and_precedes_id_routes():
    from app.routers.PartRequestRouter import find_search_shortcuts

    with patch.object(svc, "search_shortcuts", return_value={"cars": [], "shops": []}) as call, \
            patch("app.routers.PartRequestRouter.check_group_scope"):
        response = find_search_shortcuts(MagicMock(), group_id="g1", group_role="2")
    assert json.loads(response.body)["body"] == {"cars": [], "shops": []}
    call.assert_called_once_with("g1", "2")
    scope = {"type": "http", "method": "GET", "path": "/partRequest/grouped/shortcuts"}
    matched = [r for r in partRequestRouter.routes if r.matches(scope)[0] == Match.FULL]
    assert matched[0].endpoint.__name__ == "find_search_shortcuts"


def test_shortcut_rows_pipeline_matches_sorts_and_joins_the_buyer_name():
    from app.repositories import PartRequestRepository as repo
    from unittest.mock import MagicMock
    db = MagicMock()
    with patch.object(repo.database, "db", db):
        repo.open_shortcut_rows({"status": "Created"})
    pipeline = db["PartRequests"].aggregate.call_args.args[0]
    assert pipeline[0] == {"$match": {"status": "Created"}}
    assert {"$sort": {"_sortAt": -1, "_id": -1}} in pipeline
    assert any("$lookup" in stage for stage in pipeline)
