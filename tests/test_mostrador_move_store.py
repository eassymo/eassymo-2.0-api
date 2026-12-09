"""Move a quote to another store, the targets list and the store switch on open."""

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.schemas.MostradorFolio import MostradorActivityLogEntry
from app.services import MostradorFolioService as service

SHOP_1 = "64b000000000000000000001"
SHOP_2 = "64b000000000000000000002"
SHOP_3 = "64b000000000000000000003"


def _folio(**extra):
    return {
        "_id": "f1",
        "origin_group_id": SHOP_1,
        "status": "draft",
        "pieces": [{"piece_id": "p1"}],
        **extra,
    }


@pytest.fixture
def env(monkeypatch):
    state = {"folio": _folio(), "role_members": set(), "can": {(SHOP_1, "pos.create"), (SHOP_2, "pos.create"),
                                         (SHOP_1, "pos.view"), (SHOP_2, "pos.view")}}
    groups = [
        {"_id": SHOP_1, "name": "Centro", "type": "shop"},
        {"_id": SHOP_2, "name": "Norte", "type": "shop", "users": ["u1"]},
        {"_id": SHOP_3, "name": "Sur", "type": "shop"},
    ]
    monkeypatch.setattr(service.folioRepository, "find_by_id", lambda fid: state["folio"] if fid == "f1" else None)
    edit = MagicMock()
    move = MagicMock(return_value={"_id": "f1"})
    monkeypatch.setattr(service.folioRepository, "move_origin_store", move)
    push = MagicMock()
    membership = MagicMock()
    monkeypatch.setattr(service.folioRepository, "edit", edit)
    monkeypatch.setattr(service.folioRepository, "push_activity_log", push)
    monkeypatch.setattr("app.dependencies.group_auth.assert_group_membership", membership)
    monkeypatch.setattr("app.repositories.GroupRepository.find_by_user", lambda uid: iter(groups))
    monkeypatch.setattr(
        "app.repositories.GroupRepository.find_by_id",
        lambda gid, projection=None: next((g for g in groups if str(g["_id"]) == str(gid)), None),
    )
    monkeypatch.setattr("app.services.authz.can", lambda uid, gid, key, request=None: (str(gid), key) in state["can"])
    # Membership as the rest of the API judges it: the group's users, or a role the test lists.
    monkeypatch.setattr(
        "app.dependencies.group_auth.user_belongs_to_group",
        lambda uid, gid: uid in (next((g for g in groups if str(g["_id"]) == str(gid)), {}).get("users") or [])
        or (uid, str(gid)) in state["role_members"],
    )
    monkeypatch.setattr(service, "get", lambda fid: {"_id": fid, "hydrated": True})
    return {"state": state, "groups": groups, "edit": edit, "move": move, "push": push, "membership": membership}


def _refusal(**kwargs):
    with pytest.raises(HTTPException) as caught:
        service.move_to_store("f1", SHOP_2, "u1")
    return caught.value


def test_move_targets_are_creatable_stores_minus_the_current_one(env):
    assert service.move_targets("f1", "u1") == [{"group_id": SHOP_2, "name": "Norte"}]


def test_move_targets_404_for_a_missing_folio(env):
    with pytest.raises(HTTPException) as caught:
        service.move_targets("nope", "u1")
    assert caught.value.status_code == 404


def test_move_writes_origin_group_and_one_activity_entry(env):
    result = service.move_to_store("f1", SHOP_2, "u1")

    assert result == {"_id": "f1", "hydrated": True}
    env["membership"].assert_called_with("u1", SHOP_1)
    env["edit"].assert_not_called()
    (folio_id,), kwargs = env["move"].call_args
    assert folio_id == "f1"
    assert kwargs["from_group_id"] == SHOP_1
    assert kwargs["to_group_id"] == SHOP_2
    assert kwargs["to_group_name"] == "Norte"
    assert "now" in kwargs
    env["push"].assert_called_once()
    (pushed_id, entry, _updated), _ = env["push"].call_args
    assert pushed_id == "f1"
    assert entry["type"] == "moved_store"
    assert (entry["from"], entry["to"], entry["by"]) == (SHOP_1, SHOP_2, "u1")
    assert "at" not in entry
    assert MostradorActivityLogEntry(**entry).id
    assert entry["migrated"] is True
    assert entry["message"] == "Cotización movida a Norte"


@pytest.mark.parametrize("extra", [{"status": "shared"}, {"customer_ready": True}])
def test_move_refused_once_sent(env, extra):
    env["state"]["folio"] = _folio(**extra)
    err = _refusal()
    assert err.status_code == 409
    assert err.detail == "Ya se la enviaste a tu cliente; no se puede mover."
    env["edit"].assert_not_called()


def test_move_refused_with_ordered_pieces(env):
    env["state"]["folio"] = _folio(pieces=[{"piece_id": "p1", "order": {"id": "o1"}}])
    err = _refusal()
    assert err.status_code == 409
    assert err.detail == "Ya tiene piezas ordenadas; no se puede mover."
    env["edit"].assert_not_called()


def test_move_refused_when_assigned_to_a_buyer(env, monkeypatch):
    # An assigned folio already reads as sent, so isolate the assignment lock.
    monkeypatch.setattr(service, "customer_can_view", lambda doc: False)
    env["state"]["folio"] = _folio(customer={"group_id": "buyer-1"})
    err = _refusal()
    assert err.status_code == 409
    assert err.detail == "Este borrador ya está asignado a un negocio"
    env["edit"].assert_not_called()


def test_move_refused_when_target_not_allowed(env):
    with pytest.raises(HTTPException) as caught:
        service.move_to_store("f1", SHOP_3, "u1")
    assert caught.value.status_code == 403
    env["edit"].assert_not_called()


def test_move_refused_for_a_non_member_of_the_current_store(env):
    env["membership"].side_effect = HTTPException(status_code=403, detail="no")
    err = _refusal()
    assert err.status_code == 403
    env["edit"].assert_not_called()


def test_move_404_for_a_missing_folio(env):
    with pytest.raises(HTTPException) as caught:
        service.move_to_store("nope", SHOP_2, "u1")
    assert caught.value.status_code == 404


def test_store_switch_returns_the_group_for_a_member(env):
    env["state"]["folio"] = _folio(origin_group_id=SHOP_2)
    env["groups"][1]["users"] = ["u1"]
    assert service.store_switch_target("f1", "u1") == {"_id": SHOP_2, "name": "Norte", "type": "shop"}


def test_store_switch_none_when_not_in_group_users(env):
    env["state"]["folio"] = _folio(origin_group_id=SHOP_2)
    env["groups"][1]["users"] = ["someone-else"]
    assert service.store_switch_target("f1", "u1") is None


def test_store_switch_none_without_view_grant(env):
    env["state"]["folio"] = _folio(origin_group_id=SHOP_2)
    env["groups"][1]["users"] = ["u1"]
    env["state"]["can"].discard((SHOP_2, "pos.view"))
    assert service.store_switch_target("f1", "u1") is None


def test_store_switch_404_for_a_missing_folio(env):
    with pytest.raises(HTTPException) as caught:
        service.store_switch_target("nope", "u1")
    assert caught.value.status_code == 404


def test_move_lost_race_gives_409_and_no_activity_entry(env):
    env["move"].return_value = None
    err = _refusal()
    assert err.status_code == 409
    assert err.detail == "La cotización cambió. Vuelve a intentarlo."
    env["push"].assert_not_called()


def test_move_target_refusal_copy(env):
    with pytest.raises(HTTPException) as caught:
        service.move_to_store("f1", SHOP_3, "u1")
    assert caught.value.detail == "No puedes mover la cotización a esa tienda."


def test_repository_move_origin_store_query(monkeypatch):
    from bson import ObjectId
    from app.repositories import MostradorFolioRepository as repo

    col = MagicMock()
    monkeypatch.setattr(repo, "_col", lambda: col)
    repo.move_origin_store(
        "0123456789abcdef01234567",
        from_group_id=SHOP_1,
        to_group_id=SHOP_2,
        to_group_name="Norte",
        now="NOW",
    )
    args, kwargs = col.find_one_and_update.call_args
    assert args[0] == {
        "_id": ObjectId("0123456789abcdef01234567"),
        "origin_group_id": SHOP_1,
        "status": "draft",
        # A live order that lands after the service's check keeps the quote where it is; a canceled one does not.
        "pieces": {"$not": {"$elemMatch": {"order": {"$ne": None}, "order.status": {"$ne": "cancelada"}}}},
        "part_request_ids.0": {"$exists": False},
    }
    assert args[1] == {
        "$set": {
            "origin_group_id": SHOP_2,
            "updated_at": "NOW",
            "pieces.$[].options.$[o].source_shop_id": SHOP_2,
            "pieces.$[].options.$[o].source_shop_name": "Norte",
        }
    }
    assert kwargs["array_filters"] == [{"o.source_shop_id": SHOP_1}]


def test_move_needs_pos_create_at_the_current_store_too(env):
    env["state"]["can"].discard((SHOP_1, "pos.create"))
    err = _refusal()
    assert err.status_code == 403
    assert err.detail == "No puedes mover esta cotización."
    env["move"].assert_not_called()


def test_move_targets_check_membership_of_the_current_store_first(env, monkeypatch):
    env["membership"].side_effect = HTTPException(status_code=403, detail="no")
    find_by_user = MagicMock()
    monkeypatch.setattr("app.repositories.GroupRepository.find_by_user", find_by_user)
    with pytest.raises(HTTPException) as caught:
        service.move_targets("f1", "stranger")
    assert caught.value.status_code == 403
    env["membership"].assert_called_once_with("stranger", SHOP_1)
    find_by_user.assert_not_called()


def test_move_refused_when_part_requests_are_out_to_the_network(env):
    env["state"]["folio"] = _folio(part_request_ids=["pr1"])
    err = _refusal()
    assert err.status_code == 409
    assert err.detail == "Ya pediste precios a otras tiendas; no se puede mover."
    env["move"].assert_not_called()


def test_move_allowed_with_an_empty_part_request_list(env):
    env["state"]["folio"] = _folio(part_request_ids=[])
    service.move_to_store("f1", SHOP_2, "u1")
    env["move"].assert_called_once()


def test_store_switch_accepts_a_member_through_a_role(env):
    env["state"]["folio"] = _folio(origin_group_id=SHOP_2)
    env["groups"][1]["users"] = []
    env["state"]["role_members"].add(("u1", SHOP_2))
    assert service.store_switch_target("f1", "u1") == {"_id": SHOP_2, "name": "Norte", "type": "shop"}
