from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.schemas.MostradorFolio import MostradorActivityLogEntry, MostradorFolio
from app.services import MostradorFolioService as service

TSURU = {"maker": "Nissan", "model": "Tsuru", "year": "2015"}
STAMP = "stamp-1"


def _option(brand="Bosch", price=100, **extra):
    return {"brand": brand, "price": price, "source_shop_id": "shop-9", "source_shop_name": "Refacciones 9", **extra}


def _piece(piece_id, name, options=None, **extra):
    return {"piece_id": piece_id, "name": name, "options": options if options is not None else [_option()], **extra}


def _folio(**extra):
    doc = {
        "_id": "f1",
        "origin_group_id": "shop-1",
        "vehicle": TSURU,
        "customer": {},
        "updated_at": STAMP,
        "pieces": [_piece("p1", "Filtro de aceite"), _piece("p2", "Balatas traseras")],
    }
    doc.update(extra)
    return doc


@pytest.fixture
def svc(monkeypatch):
    state = {"doc": _folio()}
    repo = service.folioRepository
    monkeypatch.setattr(repo, "find_by_id", lambda fid: state["doc"])
    write = MagicMock(return_value={"_id": "f1"})
    push = MagicMock()
    sync = MagicMock()
    materialize = MagicMock()
    membership = MagicMock()
    monkeypatch.setattr(repo, "set_piece_orders", write)
    monkeypatch.setattr(repo, "push_activity_log", push)
    monkeypatch.setattr(service, "sync_assigned_folio", sync)
    monkeypatch.setattr(service, "_ensure_mostrador_orders_materialized", materialize)
    monkeypatch.setattr(service, "_hydrate", lambda doc: {"hydrated": doc["_id"]})
    monkeypatch.setattr("app.dependencies.group_auth.assert_group_membership", membership)
    return {"state": state, "write": write, "push": push, "sync": sync, "materialize": materialize, "membership": membership}


PICKS = [{"piece_id": "p1", "option_index": 0}, {"piece_id": "p2", "option_index": 0}]


def _order(**overrides):
    args = dict(attempt_id="a1", picks=PICKS, delivery={"mode": "tienda"}, customer_name=None)
    args.update(overrides)
    return service.order_pieces("f1", "uid-1", **args)


def test_orders_every_pick_in_one_write(svc):
    out = _order()
    assert out == {"hydrated": "f1"}
    svc["write"].assert_called_once()
    args, kwargs = svc["write"].call_args
    assert args[0] == "f1"
    assert set(args[1]) == {"p1", "p2"}
    assert args[1]["p1"]["delivery_mode"] == "tienda"
    assert args[1]["p1"]["shop_id"] == "shop-9"
    assert args[1]["p1"]["status"] == "ordenada"
    assert kwargs["expected_updated_at"] == STAMP
    assert kwargs["attempt_id"] == "a1"
    assert kwargs["customer"] is None
    svc["sync"].assert_called()
    svc["materialize"].assert_called_once_with("f1")
    entry = svc["push"].call_args.args[1]
    assert entry["type"] == "order_batch"
    assert entry["attempt_id"] == "a1"
    assert entry["piece_ids"] == ["p1", "p2"]
    assert entry["delivery_mode"] == "tienda"
    assert MostradorActivityLogEntry(**entry).id
    assert entry["migrated"] is True
    assert entry["message"] == "Pedido confirmado en mostrador"
    assert "at" not in entry
    assert entry["by"] == "uid-1"


def test_buyer_captured_options_are_not_materialized(svc):
    svc["state"]["doc"] = _folio(pieces=[_piece("p1", "Filtro de aceite", [_option(captured_by_buyer=True)])])
    _order(picks=[{"piece_id": "p1", "option_index": 0}])
    svc["materialize"].assert_not_called()


def test_same_attempt_twice_writes_once(svc):
    svc["state"]["doc"] = _folio(order_attempts=["a1"])
    out = _order()
    assert out == {"hydrated": "f1"}
    svc["write"].assert_not_called()
    svc["push"].assert_not_called()


def test_unpicked_unordered_piece_is_400(svc):
    with pytest.raises(HTTPException) as err:
        _order(picks=[{"piece_id": "p2", "option_index": 0}])
    assert err.value.status_code == 400
    assert err.value.detail == "Elige la marca de Filtro de aceite."
    svc["write"].assert_not_called()


def test_discarded_and_ordered_pieces_need_no_pick(svc):
    svc["state"]["doc"] = _folio(
        pieces=[
            _piece("p1", "Filtro de aceite"),
            _piece("p2", "Balatas traseras", [], status="agotada"),
            _piece("p3", "Bujías", status="no_manejo"),
            _piece("p4", "Amortiguador", order={"option_index": 0}),
        ]
    )
    _order(picks=[{"piece_id": "p1", "option_index": 0}])
    assert set(svc["write"].call_args.args[1]) == {"p1"}


def test_pick_on_piece_ordered_meanwhile_is_409(svc):
    svc["state"]["doc"] = _folio(
        pieces=[_piece("p1", "Filtro de aceite"), _piece("p2", "Balatas traseras", order={"option_index": 0})]
    )
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 409
    assert err.value.detail == "Balatas traseras ya se ordenó. Revisa el pedido."
    svc["write"].assert_not_called()


def test_a_canceled_piece_can_be_ordered_again(svc):
    svc["state"]["doc"] = _folio(
        pieces=[
            _piece("p1", "Filtro de aceite", order={"option_index": 0, "status": "cancelada", "order_doc_id": "o1"}),
            _piece("p2", "Balatas traseras"),
        ]
    )
    _order()
    written = svc["write"].call_args.args[1]
    assert set(written) == {"p1", "p2"}
    assert written["p1"]["status"] == "ordenada" and written["p1"]["order_doc_id"] is None
    svc["materialize"].assert_called_once_with("f1")


def test_a_canceled_piece_still_needs_a_pick_to_be_ordered_again(svc):
    svc["state"]["doc"] = _folio(
        pieces=[_piece("p1", "Filtro de aceite", order={"option_index": 0, "status": "cancelada"})]
    )
    with pytest.raises(HTTPException) as err:
        _order(picks=[{"piece_id": "p9", "option_index": 0}])
    assert err.value.status_code == 400


def test_option_not_ready_is_400(svc):
    svc["state"]["doc"] = _folio(
        pieces=[_piece("p1", "Filtro de aceite", [_option(brand="")]), _piece("p2", "Balatas traseras")]
    )
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 400
    assert err.value.detail == "Esa opción no tiene marca y precio."


def test_unknown_piece_or_option_index_is_400(svc):
    with pytest.raises(HTTPException) as err:
        _order(picks=PICKS + [{"piece_id": "zz", "option_index": 0}])
    assert err.value.status_code == 400
    with pytest.raises(HTTPException) as err:
        _order(picks=[{"piece_id": "p1", "option_index": 0}, {"piece_id": "p2", "option_index": 5}])
    assert err.value.status_code == 400
    svc["write"].assert_not_called()


def test_missing_car_identity_is_409(svc):
    svc["state"]["doc"] = _folio(vehicle={"maker": "Nissan", "model": "Tsuru"})
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 409
    assert err.value.detail == "Para ordenar, falta el año del auto."
    svc["write"].assert_not_called()


def test_domicilio_needs_address_and_contact(svc):
    with pytest.raises(HTTPException) as err:
        _order(delivery={"mode": "domicilio"})
    assert err.value.status_code == 400
    assert err.value.detail == "delivery_address is required for domicilio"
    with pytest.raises(HTTPException) as err:
        _order(delivery={"mode": "domicilio", "address": {"address": "Calle 1"}})
    assert err.value.detail == "delivery_contact is required for domicilio"
    svc["write"].assert_not_called()


def test_domicilio_and_pickup_details_land_on_every_order(svc):
    _order(
        delivery={
            "mode": "domicilio",
            "address": {"address": "Calle 1"},
            "contact": {"name": "Ana", "phone": "5512345678"},
        }
    )
    order = svc["write"].call_args.args[1]["p1"]
    assert order["delivery_mode"] == "domicilio"
    assert order["delivery_address"]["address"] == "Calle 1"
    assert order["delivery_contact"]["name"] == "Ana"
    _order(delivery={"mode": "pickup", "pickup_at": "2026-12-07T10:00:00Z"})
    assert svc["write"].call_args.args[1]["p1"]["pickup_at"].hour == 10


def test_assigned_folio_keeps_its_lock(svc, monkeypatch):
    def locked(doc):
        raise HTTPException(status_code=403, detail="locked")

    monkeypatch.setattr(service, "_require_seller_folio_editable", locked)
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 403
    svc["write"].assert_not_called()


def test_membership_failure_writes_nothing(svc):
    svc["membership"].side_effect = HTTPException(status_code=403, detail="no")
    svc["state"]["doc"] = _folio(order_attempts=["a1"])
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 403
    svc["membership"].assert_called_once_with("uid-1", "shop-1")
    svc["write"].assert_not_called()


def test_missing_folio_is_404(svc):
    svc["state"]["doc"] = None
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 404


def test_changed_folio_is_409(svc):
    svc["write"].return_value = None
    with pytest.raises(HTTPException) as err:
        _order()
    assert err.value.status_code == 409
    assert err.value.detail == "La cotización cambió. Vuelve a intentarlo."
    svc["push"].assert_not_called()


def test_lost_race_with_same_attempt_returns_the_folio(svc, monkeypatch):
    docs = [_folio(), _folio(order_attempts=["a1"])]
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: docs.pop(0))
    svc["write"].return_value = None
    assert _order() == {"hydrated": "f1"}
    svc["push"].assert_not_called()


def test_name_written_only_when_folio_has_none(svc):
    _order(customer_name="  Ana   López ")
    assert svc["write"].call_args.kwargs["customer"] == {"name": "Ana López"}
    svc["state"]["doc"] = _folio(customer={"name": "Luis"})
    _order(customer_name="Ana")
    assert svc["write"].call_args.kwargs["customer"] is None
    svc["state"]["doc"] = _folio()
    _order(customer_name="   ")
    assert svc["write"].call_args.kwargs["customer"] is None


def test_name_with_null_stored_customer_writes_whole_customer(svc):
    svc["state"]["doc"] = _folio(customer=None)
    _order(customer_name="Don Pepe")
    assert svc["write"].call_args.kwargs["customer"] == {"name": "Don Pepe"}


def test_name_keeps_the_rest_of_the_stored_customer(svc):
    svc["state"]["doc"] = _folio(customer={"phone": "5512345678"})
    _order(customer_name="Don Pepe")
    assert svc["write"].call_args.kwargs["customer"] == {"phone": "5512345678", "name": "Don Pepe"}


def test_repository_sets_whole_customer_not_a_dotted_name(monkeypatch):
    from app.repositories import MostradorFolioRepository as repo

    col = MagicMock()
    monkeypatch.setattr(repo, "_col", lambda: col)
    repo.set_piece_orders(
        "0123456789abcdef01234567",
        {"p1": {"option_index": 0}},
        expected_updated_at=STAMP,
        attempt_id="a1",
        customer={"name": "Don Pepe"},
        now="now",
    )
    update = col.find_one_and_update.call_args.args[1]
    assert update["$set"]["customer"] == {"name": "Don Pepe"}
    assert "customer.name" not in update["$set"]
    repo.set_piece_orders(
        "0123456789abcdef01234567", {"p1": {}}, expected_updated_at=STAMP, attempt_id="a2", customer=None, now="now"
    )
    assert "customer" not in col.find_one_and_update.call_args.args[1]["$set"]


@pytest.mark.parametrize("attempt_id", ["", "   ", None])
def test_empty_attempt_id_is_400(svc, attempt_id):
    with pytest.raises(HTTPException) as err:
        _order(attempt_id=attempt_id)
    assert err.value.status_code == 400
    svc["write"].assert_not_called()


def test_empty_picks_is_400(svc):
    with pytest.raises(HTTPException) as err:
        _order(picks=[])
    assert err.value.status_code == 400


def test_pushed_audit_entry_keeps_the_folio_hydratable(svc):
    _order()
    entry = svc["push"].call_args.args[1]
    doc = _folio(activity_log=[entry], updated_at=entry["created_at"])
    doc["folio_id"] = doc.pop("_id")
    folio = MostradorFolio(**doc)
    assert folio.activity_log[0].migrated is True


def test_guest_migration_skips_a_migrated_audit_entry(svc):
    _order()
    entry = svc["push"].call_args.args[1]
    svc["state"]["doc"] = _folio(activity_log=[entry])
    mark = MagicMock()
    service.folioRepository.mark_activity_entries_migrated = mark
    assert service._migrate_guest_notifications("f1", "uid-1", "g1") == []
    mark.assert_not_called()


def test_audit_extras_cannot_override_entry_keys(svc):
    with pytest.raises(ValueError):
        service._append_activity_log("f1", "x", "m", notify_guest=False, id="evil")
    svc["push"].assert_not_called()


def test_a_customer_name_over_80_characters_is_refused_without_writing(svc):
    with pytest.raises(HTTPException) as err:
        _order(customer_name="x" * 81)
    assert err.value.status_code == 400
    assert err.value.detail == "El nombre es demasiado largo"
    svc["write"].assert_not_called()


def test_a_customer_name_of_80_characters_is_stored(svc):
    _order(customer_name="x" * 80)
    assert svc["write"].call_args.kwargs["customer"] == {"name": "x" * 80}
