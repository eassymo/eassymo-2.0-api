"""linked_quotes on the origin-store view of a folio."""

import pytest

from app.services import MostradorFolioService as service

TSURU = {"maker": "Nissan", "model": "Tsuru", "year": "2015"}
VERSA = {"maker": "Nissan", "model": "Versa", "year": "2018", "engine": "1.6"}


def _folio(folio_id, vehicle, origin="shop-1", sibling_uid="sib-1", pieces=None):
    doc = {
        "_id": folio_id,
        "origin_group_id": origin,
        "vehicle": vehicle,
        "participant_shops": [],
        "pieces": pieces if pieces is not None else [],
    }
    if sibling_uid:
        doc["sibling_uid"] = sibling_uid
    return doc


@pytest.fixture
def repo(monkeypatch):
    folios = {}
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: folios.get(fid))
    monkeypatch.setattr(
        service.folioRepository,
        "find_by_sibling_uid",
        lambda uid: [f for f in folios.values() if f.get("sibling_uid") == uid],
    )
    monkeypatch.setattr(service, "_hydrate", lambda d: dict(d))
    return folios


def test_linked_quotes_lists_siblings_without_itself(repo):
    repo["f1"] = _folio("f1", TSURU)
    repo["f2"] = _folio("f2", VERSA, pieces=[{"piece_id": "p1"}])

    result = service.get_for_group("f1", "shop-1")

    assert result["linked_quotes"] == [
        {
            "folio_id": "f2",
            "vehicle_label": "Nissan Versa 2018 · 1.6L",
            "vehicle": VERSA,
            "pieces": [{"piece_id": "p1", "options": []}],
        }
    ]


def test_linked_quotes_empty_for_a_lone_quote(repo):
    repo["f1"] = _folio("f1", TSURU)

    assert service.get_for_group("f1", "shop-1")["linked_quotes"] == []


def test_linked_quotes_empty_without_sibling_uid(repo):
    repo["f1"] = _folio("f1", TSURU, sibling_uid=None)
    repo["f2"] = _folio("f2", VERSA, sibling_uid=None)

    assert service.get_for_group("f1", "shop-1")["linked_quotes"] == []


def test_linked_quotes_skips_a_sibling_from_another_store(repo):
    repo["f1"] = _folio("f1", TSURU)
    repo["f2"] = _folio("f2", VERSA, origin="shop-2")

    assert service.get_for_group("f1", "shop-1")["linked_quotes"] == []


def test_participant_branch_gets_no_linked_quotes(repo):
    repo["f1"] = _folio("f1", TSURU)
    repo["f1"]["participant_shops"] = [{"group_id": "shop-9", "eassymo": True}]
    repo["f2"] = _folio("f2", VERSA)

    assert service.get_for_group("f1", "shop-9")["linked_quotes"] == []


def test_linked_quote_pieces_keep_only_the_stores_own_options(repo):
    repo["f1"] = _folio("f1", TSURU)
    repo["f2"] = _folio(
        "f2",
        VERSA,
        pieces=[
            {
                "piece_id": "p1",
                "options": [
                    {"brand": "Mine", "source_shop_id": "shop-1"},
                    {"brand": "Rival", "source_shop_id": "shop-2"},
                ],
            }
        ],
    )

    pieces = service.get_for_group("f1", "shop-1")["linked_quotes"][0]["pieces"]

    assert [o["brand"] for o in pieces[0]["options"]] == ["Mine"]
