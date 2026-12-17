from datetime import datetime, timedelta, timezone

import pytest

from app.schemas.Activity import CLASSIFIER_VERSION, ActivitySettings
from app.services.activity.classifier import (
    classify_buying,
    classify_callcenter_offer,
    classify_commission,
    classify_folio_piece,
    classify_selling,
    normalize_search_text,
)

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
SETTINGS = ActivitySettings()


def _req(
    req_id="req1",
    creator="buyer1",
    sellers=None,
    followers=None,
    created_at=T0,
    updated_at=None,
    is_active=True,
    status="Created",
    part=None,
    vehicle=None,
    commissioner_group=None,
    origin="marketplace",
    mostrador_folio_id=None,
    removed=None,
    last_widened_at=None,
):
    return {
        "_id": req_id,
        "creatorGroup": creator,
        "creatorUser": "u_buyer",
        "vehicleId": "veh1",
        "specific_order_uid": "spec1",
        "subscribedSellers": sellers if sellers is not None else ["seller1"],
        "subscribedFollowers": followers or [],
        "createdAt": created_at,
        "updatedAt": updated_at or created_at,
        "isActive": is_active,
        "status": status,
        "origin": origin,
        "mostrador_folio_id": mostrador_folio_id,
        "commissioner_group": commissioner_group,
        "removed": removed,
        "last_widened_at": last_widened_at,
        "part": part
        if part is not None
        else {
            "tipoParteId": "tp1",
            "tipoParteDescripcion": "Balatas delanteras",
            "categoriaId": 3,
            "categoriaDescripcion": "Frenos",
            "amount": 2,
        },
        "vehicleInformation": vehicle
        if vehicle is not None
        else {"maker": "Chevrolet", "model": "Aveo", "year": "2019"},
    }


def _offer(
    offer_id="off1",
    request_id="req1",
    group_id="seller1",
    price=500.0,
    status="Created",
    created_at=None,
    updated_at=None,
    user_uid="u_seller",
    brand="Brembo",
    commissioner_price=None,
    discarded_by_commissioner=None,
    call_center=None,
    call_center_user=None,
    withdrawal=None,
    discard=None,
):
    doc = {
        "_id": offer_id,
        "request_id": request_id,
        "group_id": group_id,
        "user_uid": user_uid,
        "price": price,
        "brand": brand,
        "status": status,
        "createdAt": created_at or (T0 + timedelta(minutes=15)),
        "updatedAt": updated_at or (T0 + timedelta(minutes=15)),
    }
    if commissioner_price is not None:
        doc["commissioner_price"] = commissioner_price
    if discarded_by_commissioner is not None:
        doc["discarded_by_commissioner"] = discarded_by_commissioner
    if call_center is not None:
        doc["call_center_that_posted_offer"] = call_center
    if call_center_user is not None:
        doc["call_center_user_that_posted_offer"] = call_center_user
    if withdrawal is not None:
        doc["withdrawal"] = withdrawal
    if discard is not None:
        doc["discard"] = discard
    return doc


def _order(
    order_id="ord1",
    offer_doc=None,
    request_doc=None,
    status="CONFIRMED",
    created_at=None,
    updated_at=None,
    cancellation=None,
    to_be_delivered_time=None,
    status_history=None,
    ready_at=None,
    picked_up_at=None,
    delivery_failures=None,
    origin="marketplace",
    mostrador_folio_id=None,
):
    return {
        "_id": order_id,
        "offer": offer_doc or _offer(status="Selected"),
        "part_request": request_doc or _req(),
        "status": status,
        "created_at": created_at or (T0 + timedelta(minutes=45)),
        "updated_at": updated_at or (T0 + timedelta(minutes=45)),
        "cancellation": cancellation,
        "to_be_delivered_time": to_be_delivered_time,
        "status_history": status_history or [],
        "ready_at": ready_at,
        "picked_up_at": picked_up_at,
        "delivery_failures": delivery_failures or [],
        "origin": origin,
        "mostrador_folio_id": mostrador_folio_id,
    }


def _notif(offer_id="off1", notif_type="OFFER_CREATED", created_at=None, owner_group="buyer1"):
    return {
        "type": notif_type,
        "metaData": {"offerId": offer_id},
        "ownerGroup": owner_group,
        "createdAt": created_at or (T0 + timedelta(minutes=20)),
    }


# ---------------------------------------------------------------------------
# Shared normalization & metadata tests
# ---------------------------------------------------------------------------


def test_normalize_search_text_and_categoria_fallback():
    assert normalize_search_text("Cigüeñal Ñandú", "  Aveo  2019 ") == "ciguenal nandu aveo 2019"

    # Nested categoria.categoriaId extraction
    req_nested = _req(
        part={"tipoParteDescripcion": "Bujía", "categoria": {"categoriaId": 7, "name": "Motor"}, "amount": 4}
    )
    rec = classify_buying(req_nested, [], [], [], [], SETTINGS, T0 + timedelta(hours=1))[0]
    assert rec["part"]["categoria_id"] == 7
    assert rec["part"]["categoria_name"] == "Motor"
    assert rec["part"]["quantity"] == 4
    assert rec["classifier_version"] == CLASSIFIER_VERSION

    # Missing or <=0 categoriaId -> 0 / "Otras"
    for bad_part in [
        {"tipoParteDescripcion": "Tornillo"},
        {"tipoParteDescripcion": "Tornillo", "categoriaId": None},
        {"tipoParteDescripcion": "Tornillo", "categoriaId": 0},
        {"tipoParteDescripcion": "Tornillo", "categoriaId": -3},
    ]:
        r = classify_buying(_req(part=bad_part), [], [], [], [], SETTINGS, T0 + timedelta(hours=1))[0]
        assert r["part"]["categoria_id"] == 0
        assert r["part"]["categoria_name"] == "Otras"


# ---------------------------------------------------------------------------
# Selling classifier tests (§6.1, §6.2, SPEC §4.2)
# ---------------------------------------------------------------------------


def test_selling_skips_mostrador_requests():
    req = _req(origin="mostrador", mostrador_folio_id="fol1")
    assert classify_selling(req, [_offer()], [], [], [], [], [], SETTINGS, T0 + timedelta(hours=1)) == []


def test_selling_skips_followers_only_who_never_acted():
    req = _req(sellers=["seller1"], followers=["follower_only", "follower_who_quoted"])
    offers = [_offer(offer_id="off_f", group_id="follower_who_quoted", price=450.0)]
    recs = classify_selling(
        req,
        offers,
        [],
        [],
        [],
        [],
        [],
        SETTINGS,
        T0 + timedelta(hours=1),
        group_names={"buyer1": "Taller Central"},
    )
    by_group = {r["group_id"]: r for r in recs}
    assert set(by_group.keys()) == {"seller1", "follower_who_quoted"}
    assert "follower_only" not in by_group
    assert by_group["seller1"]["_id"] == "sell:req1:seller1"
    assert by_group["follower_who_quoted"]["_id"] == "sell:req1:follower_who_quoted"


@pytest.mark.parametrize(
    "case_name,sellers,offers,archived,statuses,orders,notifs,invites,req_kw,now_dt,expected_by_group",
    [
        (
            "won_and_losing_outcomes",
            ["s1", "s2", "s3", "s4", "s5"],
            [
                _offer("o1", group_id="s1", price=500.0, status="Selected", created_at=T0 + timedelta(minutes=10)),
                _offer("o2", group_id="s2", price=600.0, status="Created", created_at=T0 + timedelta(minutes=12)),
                _offer("o3", group_id="s3", price=450.0, status="Created", created_at=T0 + timedelta(minutes=14)),
                _offer("o4", group_id="s4", price=400.0, status="Created", created_at=T0 + timedelta(minutes=50)),
            ],
            [],
            [],
            [
                _order(
                    offer_doc=_offer("o1", group_id="s1", price=500.0, status="Selected"),
                    created_at=T0 + timedelta(minutes=40),
                )
            ],
            [
                _notif("o1", created_at=T0 + timedelta(minutes=10)),
                _notif("o2", created_at=T0 + timedelta(minutes=12)),
                _notif("o3", created_at=T0 + timedelta(minutes=14)),
                _notif("o4", created_at=T0 + timedelta(minutes=50)),
            ],
            [],
            {},
            T0 + timedelta(hours=2),
            {
                "s1": {"outcome": "won", "amount": 1000.0, "has_price": True},
                "s2": {"outcome": "lost_price", "winning_unit_price": 500.0},
                "s3": {"outcome": "lost_other", "winning_unit_price": 500.0},
                "s4": {"outcome": "lost_late"},
                "s5": {"outcome": "no_quote", "has_price": False},
            },
        ),
        (
            "cancellations_and_legacy_null_cancellation",
            ["s1", "s2", "s3"],
            [
                _offer("o1", group_id="s1", price=500.0, status="No_Inventory"),
                _offer("o2", group_id="s2", price=520.0, status="Selected"),
                _offer("o3", group_id="s3", price=540.0, status="Selected"),
            ],
            [],
            [],
            [
                _order(
                    "ord1",
                    offer_doc=_offer("o1", group_id="s1", price=500.0),
                    status="CANCELED",
                    cancellation={"by": "seller", "at": T0 + timedelta(hours=1)},
                ),
                _order(
                    "ord2",
                    offer_doc=_offer("o2", group_id="s2", price=520.0),
                    status="CANCELED",
                    cancellation={"by": "buyer", "at": T0 + timedelta(hours=1)},
                ),
                _order(
                    "ord3",
                    offer_doc=_offer("o3", group_id="s3", price=540.0),
                    status="CANCELED",
                    cancellation=None,
                ),
            ],
            [],
            [],
            {},
            T0 + timedelta(hours=2),
            {
                "s1": {"outcome": "canceled_by_you"},
                "s2": {"outcome": "canceled_by_buyer"},
                "s3": {"outcome": "canceled_by_buyer"},
            },
        ),
        (
            "cannot_supply_withdrawn_discard_part_removed_and_drafts",
            ["s1", "s2", "s3", "s4", "s5"],
            [
                _offer("o5", group_id="s5", price=900.0, status="Pending_Changes"),
            ],
            [
                _offer(
                    "o2",
                    group_id="s2",
                    price=500.0,
                    status="Created",
                    withdrawal={"by": "u", "at": T0 + timedelta(minutes=20), "previous_status": "Created"},
                ),
                _offer(
                    "o3",
                    group_id="s3",
                    price=550.0,
                    status="Created",
                    discard={"by": "u_buyer", "at": T0 + timedelta(minutes=30), "reason": "part_removed", "previous_status": "Created"},
                ),
                _offer(
                    "o4",
                    group_id="s4",
                    price=600.0,
                    status="Pending_Changes",
                    discard={"by": "u_buyer", "at": T0 + timedelta(minutes=30), "reason": "part_removed", "previous_status": "Pending_Changes"},
                ),
            ],
            [{"group_id": "s1", "status": "No_Inventory", "updatedAt": T0 + timedelta(minutes=10)}],
            [],
            [],
            [],
            {"is_active": False, "removed": {"by": "u_buyer", "at": T0 + timedelta(minutes=30)}},
            T0 + timedelta(hours=1),
            {
                "s1": {"outcome": "cannot_supply"},
                "s2": {"outcome": "withdrawn"},
                # Archived by buyer part_removed with Created -> buyer_no_order (NEVER withdrawn)
                "s3": {"outcome": "buyer_no_order", "has_price": True},
                # Archived Pending_Changes draft -> unsent -> no_quote & has_price=False
                "s4": {"outcome": "no_quote", "has_price": False},
                # Live Pending_Changes draft on closed request -> no_quote & has_price=False
                "s5": {"outcome": "no_quote", "has_price": False},
            },
        ),
        (
            "seven_day_expiry_open_and_unpriced_sent",
            ["s1", "s2", "s3"],
            [
                _offer("o1", group_id="s1", price=500.0, status="Created"),
                _offer("o2", group_id="s2", price=None, status="Created"),
            ],
            [],
            [],
            [],
            [],
            [],
            {},
            T0 + timedelta(days=7, minutes=1),
            {
                "s1": {"outcome": "buyer_no_order"},
                "s2": {"outcome": "buyer_no_order", "has_price": False},
                "s3": {"outcome": "no_quote"},
            },
        ),
    ],
)
def test_selling_outcome_matrix(
    case_name,
    sellers,
    offers,
    archived,
    statuses,
    orders,
    notifs,
    invites,
    req_kw,
    now_dt,
    expected_by_group,
):
    req = _req(sellers=sellers, **req_kw)
    recs = classify_selling(req, offers, archived, statuses, orders, notifs, invites, SETTINGS, now_dt)
    by_g = {r["group_id"]: r for r in recs}
    for gid, assertions in expected_by_group.items():
        for k, v in assertions.items():
            assert by_g[gid][k] == v, f"{case_name} [{gid}] field {k}: {by_g[gid][k]} != {v}"


def test_selling_open_draft_sent_at_widen_and_quotes_count_rules():
    req = _req(
        sellers=["s1", "s2", "s3", "s4"],
        commissioner_group=None,
        last_widened_at=T0 + timedelta(minutes=30),
    )
    offers = [
        # s1: two offers, cheapest 400; notification proves sent_at = T0 + 25m
        _offer("o1a", group_id="s1", price=500.0, status="Created", created_at=T0 + timedelta(minutes=5)),
        _offer("o1b", group_id="s1", price=400.0, status="Created", created_at=T0 + timedelta(minutes=25)),
        # s2: Pending_Approval callcenter offer -> sent, NOT buyer-visible for quotes_count
        _offer("o2", group_id="s2", price=350.0, status="Pending_Approval", call_center="cc1", created_at=T0 + timedelta(minutes=20)),
        # s3: Pending_Changes draft -> open & has_price=False, NOT counted in quotes_count
        _offer("o3", group_id="s3", price=300.0, status="Pending_Changes", created_at=T0 + timedelta(minutes=10)),
        # s4: unpriced Created offer -> has_price=False, NOT counted in quotes_count
        _offer("o4", group_id="s4", price=None, status="Created", created_at=T0 + timedelta(minutes=15)),
        # s5: buyer-visible Created offer
        _offer("o5", group_id="s5", price=600.0, status="Created", created_at=T0 + timedelta(minutes=45)),
    ]
    notifs = [
        _notif("o1a", "OFFER_CREATED", created_at=T0 + timedelta(minutes=25)),
        _notif("o2", "OFFER_APPROVAL_REQUEST", created_at=T0 + timedelta(minutes=22)),
    ]
    invites = [
        {
            "parent_request_id": "spec1",
            "invited_group": "s5",
            "status": "ACCEPTED",
            "accepted_at": T0 + timedelta(minutes=35),
        }
    ]
    recs = classify_selling(req, offers, [], [], [], notifs, invites, SETTINGS, T0 + timedelta(hours=2))
    by_g = {r["group_id"]: r for r in recs}

    # Distinct buyer-visible priced stores: s1 (400) and s5 (600) => quotes_count = 2
    assert by_g["s1"]["quotes_count"] == 2
    assert by_g["s1"]["your_unit_price"] == 400.0
    assert by_g["s1"]["your_rank"] == 1
    assert by_g["s1"]["price_index"] == round(400.0 / 500.0, 4)
    assert by_g["s1"]["sent_at"] == T0 + timedelta(minutes=25)
    assert by_g["s1"]["sent_at_estimated"] is False
    assert by_g["s1"]["response_minutes"] == 25.0

    # s5 arrived via accepted invite at T0+35m, quoted at T0+45m (fallback -> estimated=True) -> 10.0m
    assert by_g["s5"]["sent_at_estimated"] is True
    assert by_g["s5"]["response_minutes"] == 10.0
    assert by_g["s5"]["your_rank"] == 2

    # s3 draft & s4 unpriced -> has_price=False, outcome="open"
    assert by_g["s3"]["outcome"] == "open"
    assert by_g["s3"]["has_price"] is False
    assert by_g["s3"]["your_unit_price"] is None
    assert by_g["s4"]["outcome"] == "open"
    assert by_g["s4"]["has_price"] is False


def test_selling_commissioner_price_uses_seller_quote_not_commissioner_markup():
    req = _req(sellers=["s1", "s2"], commissioner_group="com1")
    o1 = _offer("o1", group_id="s1", price=1320.0, commissioner_price=1560.0, status="Selected")
    o2 = _offer("o2", group_id="s2", price=1400.0, status="Rejected")
    ord_doc = _order(offer_doc=o1, request_doc=req, created_at=T0 + timedelta(minutes=40))
    recs = classify_selling(req, [o1, o2], [], [], [ord_doc], [], [], SETTINGS, T0 + timedelta(hours=1))
    by_g = {r["group_id"]: r for r in recs}

    assert by_g["s1"]["outcome"] == "won"
    assert by_g["s1"]["your_unit_price"] == 1320.0  # seller's price, NOT 1560
    assert by_g["s1"]["amount"] == 2640.0  # 1320 * 2
    assert by_g["s1"]["decided_by"] == "commissioner"

    assert by_g["s2"]["outcome"] == "lost_price"
    assert by_g["s2"]["winning_unit_price"] == 1320.0
    assert by_g["s2"]["decided_by"] == "commissioner"


# ---------------------------------------------------------------------------
# Mostrador classifier tests (§6.1, §6.2, SPEC §3.1, §4.2)
# ---------------------------------------------------------------------------


def _folio(
    folio_id="fol1",
    origin_group_id="origin1",
    status="shared",
    customer_ready=False,
    created_at=T0,
):
    return {
        "_id": folio_id,
        "folio_code": "F-0042",
        "origin_group_id": origin_group_id,
        "creator_user": "u_pos",
        "status": status,
        "customer_ready": customer_ready,
        "vehicle": {"maker": "Nissan", "model": "Versa", "year": "2020", "group_vehicle_id": "gv1"},
        "customer": {"type": "guest", "name": "Taller López"},
        "created_at": created_at,
        "updated_at": created_at,
    }


def _piece(piece_id="p1", status="cotizada", options=None, order_embed=None, qty=2):
    return {
        "piece_id": piece_id,
        "tipoParteId": "tp9",
        "tipoParteDescripcion": "Amortiguador",
        "categoriaId": 5,
        "categoriaDescripcion": "Suspensión",
        "qty": qty,
        "status": status,
        "options": options if options is not None else [{"brand": "Monroe", "price": 750.0, "ready": True}],
        "order": order_embed,
    }


def test_mostrador_origin_won_and_participant_fulfilled_by_other_even_with_stale_embed():
    fol = _folio()
    # Even though embed says status="cancelada", live Order exists!
    piece = _piece(
        options=[{"brand": "Monroe", "price": 750.0, "ready": True, "source_shop_id": "partner_shop"}],
        order_embed={"option_index": 0, "order_doc_id": "ord_pos1", "status": "cancelada"},
    )
    live_order = _order(
        order_id="ord_pos1",
        offer_doc=_offer("o_pos", group_id="partner_shop", price=750.0, status="Selected")
        | {"mostrador_piece_id": "p1"},
        status="IN_PERSON_COMPLETED",
        origin="mostrador",
        mostrador_folio_id="fol1",
    )
    recs = classify_folio_piece(
        fol,
        piece,
        [live_order],
        SETTINGS,
        T0 + timedelta(hours=2),
        group_names={"origin1": "Refaccionaria Origen"},
    )
    by_g = {r["group_id"]: r for r in recs}
    assert set(by_g.keys()) == {"partner_shop", "origin1"}

    assert by_g["partner_shop"]["_id"] == "pos:fol1:p1:partner_shop"
    assert by_g["partner_shop"]["outcome"] == "won"
    assert by_g["partner_shop"]["amount"] == 1500.0
    assert by_g["partner_shop"]["counterpart_group_id"] == "origin1"
    assert by_g["partner_shop"]["counterpart_name"] == "Refaccionaria Origen"

    assert by_g["origin1"]["_id"] == "pos:fol1:p1"
    assert by_g["origin1"]["outcome"] == "fulfilled_by_other"
    assert by_g["origin1"]["amount"] is None
    assert by_g["origin1"]["has_price"] is False


def test_mostrador_origin_won_cancellations_cannot_supply_unpriced_and_7d():
    fol = _folio()
    # 1. Origin won
    p1 = _piece("p1", order_embed={"option_index": 0, "order_doc_id": "ord1"})
    o1 = _order(
        "ord1",
        offer_doc=_offer("oo1", group_id="origin1", price=400.0) | {"mostrador_piece_id": "p1"},
        status="IN_PERSON_PENDING",
        origin="mostrador",
        mostrador_folio_id="fol1",
    )
    r1 = classify_folio_piece(fol, p1, [o1], SETTINGS, T0 + timedelta(hours=1))
    assert len(r1) == 1 and r1[0]["outcome"] == "won" and r1[0]["_id"] == "pos:fol1:p1"

    # 2. Canceled with cancellation=None on origin -> canceled_by_you; on participant -> canceled_by_buyer
    o2 = _order(
        "ord2",
        offer_doc=_offer("oo2", group_id="origin1", price=400.0) | {"mostrador_piece_id": "p2"},
        status="IN_PERSON_CANCELED",
        cancellation=None,
        origin="mostrador",
        mostrador_folio_id="fol1",
    )
    r2 = classify_folio_piece(fol, _piece("p2"), [o2], SETTINGS, T0 + timedelta(hours=1))
    assert r2[0]["outcome"] == "canceled_by_you"

    o3 = _order(
        "ord3",
        offer_doc=_offer("oo3", group_id="partner2", price=400.0) | {"mostrador_piece_id": "p3"},
        status="IN_PERSON_CANCELED",
        cancellation=None,
        origin="mostrador",
        mostrador_folio_id="fol1",
    )
    r3 = classify_folio_piece(fol, _piece("p3"), [o3], SETTINGS, T0 + timedelta(hours=1))
    assert r3[0]["_id"] == "pos:fol1:p3:partner2"
    assert r3[0]["outcome"] == "canceled_by_buyer"

    # 3. agotada / no_manejo -> cannot_supply
    r4 = classify_folio_piece(fol, _piece("p4", status="agotada", options=[]), [], SETTINGS, T0 + timedelta(hours=1))
    assert r4[0]["outcome"] == "cannot_supply"

    # 4. Unpriced / not ready -> has_price=False, open before 7d, buyer_no_order after 7d on shared folio
    p5 = _piece("p5", status="pendiente", options=[{"brand": "Genérica", "price": None, "ready": False}])
    r5_open = classify_folio_piece(fol, p5, [], SETTINGS, T0 + timedelta(days=2))
    assert r5_open[0]["outcome"] == "open" and r5_open[0]["has_price"] is False
    r5_7d = classify_folio_piece(fol, p5, [], SETTINGS, T0 + timedelta(days=7, minutes=1))
    assert r5_7d[0]["outcome"] == "buyer_no_order" and r5_7d[0]["has_price"] is False


# ---------------------------------------------------------------------------
# Buying classifier tests (§6.3, §6.4, SPEC §3.2, §4.2)
# ---------------------------------------------------------------------------


def test_buying_bought_savings_reordered_commissioner_and_delivery():
    req = _req()
    offers = [
        _offer("o1", group_id="s1", price=500.0, status="Selected", created_at=T0 + timedelta(minutes=10)),
        _offer("o2", group_id="s2", price=700.0, status="Created", created_at=T0 + timedelta(minutes=20)),
        _offer("o3", group_id="s3", price=900.0, status="Created", created_at=T0 + timedelta(minutes=30)),
    ]
    canceled_old = _order(
        "ord_old",
        offer_doc=_offer("o_old", group_id="s9", price=400.0),
        status="CANCELED",
        cancellation={"by": "seller", "at": T0 + timedelta(minutes=35)},
        created_at=T0 + timedelta(minutes=25),
    )
    final_order = _order(
        "ord_final",
        offer_doc=_offer("o1", group_id="s1", price=500.0, status="Selected"),
        request_doc=req,
        status="RECIEVED",
        created_at=T0 + timedelta(minutes=45),
        to_be_delivered_time=T0 + timedelta(hours=3),
        status_history=[{"status": "RECIEVED", "timestamp": T0 + timedelta(hours=3, minutes=18)}],
        delivery_failures=[{"reason": "store_closed", "at": T0 + timedelta(hours=2)}],
    )
    notifs = [_notif("o1", created_at=T0 + timedelta(minutes=10))]
    recs = classify_buying(
        req,
        offers,
        [],
        [canceled_old, final_order],
        notifs,
        SETTINGS,
        T0 + timedelta(hours=4),
        group_names={"s1": "Refa Uno"},
    )
    assert len(recs) == 1
    r = recs[0]
    assert r["_id"] == "buy:req1"
    assert r["outcome"] == "bought"
    assert r["order_id"] == "ord_final"
    assert r["your_unit_price"] == 500.0
    assert r["amount"] == 1000.0
    # mean of others = (700 + 900)/2 = 800; saved = (800 - 500) * 2 = 600
    assert r["saved_amount"] == 600.0
    assert r["your_rank"] == 1
    assert r["first_offer_minutes"] == 10.0
    assert r["delivery"]["late_minutes"] == 18.0
    assert r["delivery"]["failures"] == 1
    assert r["delivery"]["last_failure_reason"] == "store_closed"

    # Commissioner request uses commissioner_price and redacts saved_amount
    req_com = _req(commissioner_group="com1")
    ord_com = _order(
        offer_doc=_offer("o1", group_id="s1", price=1320.0, commissioner_price=1560.0),
        request_doc=req_com,
    )
    r_com = classify_buying(req_com, offers, [], [ord_com], notifs, SETTINGS, T0 + timedelta(hours=2))[0]
    assert r_com["your_unit_price"] == 1560.0
    assert r_com["amount"] == 3120.0
    assert r_com["saved_amount"] is None


@pytest.mark.parametrize(
    "case_name,req_kw,offers,orders,now_dt,expected",
    [
        (
            "canceled_by_you",
            {},
            [],
            [_order(status="CANCELED", cancellation={"by": "buyer", "at": T0 + timedelta(hours=1)})],
            T0 + timedelta(hours=2),
            {"outcome": "canceled_by_you"},
        ),
        (
            "canceled_by_store_and_legacy_null",
            {},
            [],
            [_order(status="CANCELED", cancellation=None)],
            T0 + timedelta(hours=2),
            {"outcome": "canceled_by_store"},
        ),
        (
            "no_offers_48h",
            {},
            [],
            [],
            T0 + timedelta(hours=48, minutes=1),
            {"outcome": "no_offers"},
        ),
        (
            "not_ordered_7d",
            {},
            [_offer()],
            [],
            T0 + timedelta(days=7, minutes=1),
            {"outcome": "not_ordered"},
        ),
        (
            "removed_part",
            {"is_active": False, "removed": {"by": "u_buyer", "at": T0 + timedelta(minutes=20)}},
            [_offer()],
            [],
            T0 + timedelta(hours=1),
            {"outcome": "removed", "removed": True, "amount": None, "saved_amount": None, "has_price": False},
        ),
        (
            "open_before_48h",
            {},
            [],
            [],
            T0 + timedelta(hours=12),
            {"outcome": "open"},
        ),
        (
            "mostrador_assigned_buy_record",
            {"origin": "mostrador", "mostrador_folio_id": "fol1"},
            [_offer()],
            [],
            T0 + timedelta(hours=1),
            {"outcome": "open", "source": "mostrador", "folio_id": "fol1"},
        ),
    ],
)
def test_buying_outcome_matrix(case_name, req_kw, offers, orders, now_dt, expected):
    rec = classify_buying(_req(**req_kw), offers, [], orders, [], SETTINGS, now_dt)[0]
    for k, v in expected.items():
        assert rec[k] == v, f"{case_name} field {k}: {rec[k]} != {v}"


def test_buying_pickup_uses_ready_at_and_date_only_promise():
    req = _req()
    req["fulfillment_type"] = "pickup"
    ord_pickup = _order(
        request_doc=req,
        status="RECIEVED",
        to_be_delivered_time="2026-12-01",
        ready_at=datetime(2026, 12, 1, 23, 0, 0, tzinfo=timezone.utc),
        status_history=[{"status": "RECIEVED", "timestamp": datetime(2026, 12, 2, 14, 0, 0, tzinfo=timezone.utc)}],
    )
    rec = classify_buying(req, [], [], [ord_pickup], [], SETTINGS, T0 + timedelta(days=2))[0]
    assert rec["delivery"]["late_minutes"] == 0.0  # marked ready before 23:59:59Z


# ---------------------------------------------------------------------------
# Commissioner classifier tests (§6.3b)
# ---------------------------------------------------------------------------


def test_commission_outcomes_and_math():
    assert classify_commission(_req(commissioner_group=None), [], [], [], [], SETTINGS, T0) is None

    req = _req(commissioner_group="com1")
    o_win = _offer("o1", group_id="sup1", price=1320.0, commissioner_price=1560.0, status="Selected")
    ord_closed = _order(
        offer_doc=o_win,
        request_doc=req,
        created_at=T0 + timedelta(minutes=50),
    )
    notifs = [
        _notif("o1", "OFFER_CREATED", created_at=T0 + timedelta(minutes=20), owner_group="com1"),
    ]
    rec_closed = classify_commission(
        req,
        [o_win],
        [],
        [ord_closed],
        notifs,
        SETTINGS,
        T0 + timedelta(hours=1),
        group_names={"buyer1": "Taller Norte", "sup1": "Refa Sur"},
    )
    assert rec_closed["_id"] == "com:req1"
    assert rec_closed["outcome"] == "closed"
    assert rec_closed["taller_paid"] == 3120.0
    assert rec_closed["supplier_cost"] == 2640.0
    assert rec_closed["commission_amount"] == 480.0
    assert rec_closed["commission_pct"] == 18.2
    assert rec_closed["wait_minutes"] == 30.0
    assert rec_closed["wait_estimated"] is False
    assert rec_closed["counterpart_name"] == "Taller Norte"
    assert rec_closed["supplier_name"] == "Refa Sur"
    assert rec_closed["quotes_count"] == 1
    assert rec_closed["your_rank"] == 1
    assert rec_closed["other_prices"] == []
    assert rec_closed["price_index"] is None

    # Closed with competing sibling quotes: computes quotes_count, your_rank, other_prices, price_index
    o_sib_low = _offer("o_sib_low", group_id="sup2", price=1100.0, status="Rejected")
    o_sib_high = _offer("o_sib_high", group_id="sup3", price=1500.0, status="Rejected")
    o_sup1_alt = _offer("o_sup1_alt", group_id="sup1", price=1000.0, status="Rejected")
    rec_comp = classify_commission(
        req,
        [o_win, o_sib_low, o_sib_high, o_sup1_alt],
        [],
        [ord_closed],
        notifs,
        SETTINGS,
        T0 + timedelta(hours=1),
    )
    assert rec_comp["quotes_count"] == 3
    assert rec_comp["other_prices"] == [1100.0, 1500.0]
    assert rec_comp["other_offers_count"] == 2
    assert rec_comp["your_rank"] == 2
    # Store prices = [1100.0, 1320.0, 1500.0] -> median = 1320.0
    assert rec_comp["price_index"] == 1.0

    # Canceled with competing quotes also sets quotes_count, your_rank, other_prices, price_index
    ord_canc = _order(offer_doc=o_win, status="CANCELED", cancellation=None)
    rec_canc = classify_commission(req, [o_win, o_sib_low, o_sib_high], [], [ord_canc], [], SETTINGS, T0 + timedelta(hours=2))
    assert rec_canc["outcome"] == "canceled"
    assert rec_canc["quotes_count"] == 3
    assert rec_canc["other_prices"] == [1100.0, 1500.0]
    assert rec_canc["your_rank"] == 2
    assert rec_canc["price_index"] == 1.0

    # lost_waiting_price
    o_pa = _offer("o_pa", status="Pending_Approval", updated_at=T0 + timedelta(minutes=25))
    rec_lwp = classify_commission(
        req,
        [o_pa],
        [],
        [],
        [_notif("o_pa", "OFFER_CREATED", created_at=T0 + timedelta(minutes=15), owner_group="com1")],
        SETTINGS,
        T0 + timedelta(days=7, minutes=1),
    )
    assert rec_lwp["outcome"] == "lost_waiting_price"
    assert rec_lwp["wait_minutes"] == round((timedelta(days=7) - timedelta(minutes=15)).total_seconds() / 60.0, 1)

    # discarded (all validated offers discarded_by_commissioner)
    o_disc = _offer("o_d", status="Rejected", discarded_by_commissioner=True)
    assert classify_commission(req, [o_disc], [], [], [], SETTINGS, T0 + timedelta(hours=2))["outcome"] == "discarded"

    # not_validated (stayed in Workshop_Approval_Pending)
    o_wap = _offer("o_w", status="Workshop_Approval_Pending")
    assert classify_commission(req, [o_wap], [], [], [], SETTINGS, T0 + timedelta(days=7, minutes=1))["outcome"] == "not_validated"

    # no_offers (48h)
    assert classify_commission(req, [], [], [], [], SETTINGS, T0 + timedelta(hours=48, minutes=1))["outcome"] == "no_offers"

    # open
    assert classify_commission(req, [], [], [], [], SETTINGS, T0 + timedelta(hours=1))["outcome"] == "open"


# ---------------------------------------------------------------------------
# Callcenter classifier tests (§6.3c & privacy)
# ---------------------------------------------------------------------------


def test_callcenter_outcomes_and_buyer_anonymity():
    req = _req(creator="secret_buyer_gid", sellers=["store1"])
    cc_meta = {"_id": "cc1", "name": "Call Center Pro"}

    # Draft Pending_Changes returns None
    draft = _offer("o_draft", status="Pending_Changes", call_center=cc_meta, call_center_user="agent1")
    assert classify_callcenter_offer(draft, req, [], [], SETTINGS, T0 + timedelta(hours=1)) is None

    # sold + strict buyer anonymity
    o_sold = _offer(
        "o_sold",
        group_id="store1",
        price=450.0,
        status="Selected",
        created_at=T0 + timedelta(minutes=10),
        call_center=cc_meta,
        call_center_user="agent1",
    )
    ord_sold = _order("ord_cc1", offer_doc=o_sold, request_doc=req, created_at=T0 + timedelta(minutes=30))
    notifs = [
        _notif("o_sold", "OFFER_APPROVAL_REQUEST", created_at=T0 + timedelta(minutes=10), owner_group="store1"),
        _notif("o_sold", "CALLCENTER_OFFER_APPROVAL_APPROVED", created_at=T0 + timedelta(minutes=18), owner_group="cc1"),
    ]
    rec_sold = classify_callcenter_offer(
        o_sold,
        req,
        [ord_sold],
        notifs,
        SETTINGS,
        T0 + timedelta(hours=1),
        group_names={"secret_buyer_gid": "Nombre Secreto Taller", "store1": "Refa Store One"},
        actor_names={"agent1": "Ana Agente"},
    )
    assert rec_sold["_id"] == "cc:o_sold"
    assert rec_sold["outcome"] == "sold"
    assert rec_sold["amount"] == 900.0
    assert rec_sold["approval_wait_minutes"] == 8.0
    assert rec_sold["approval_wait_estimated"] is False
    assert rec_sold["counterpart_group_id"] is None
    assert rec_sold["counterpart_name"] == ""
    assert "secreto" not in rec_sold["search_text"]
    assert "secret_buyer_gid" not in rec_sold["search_text"]
    assert "refa store one" in rec_sold["search_text"]
    assert "ana agente" in rec_sold["search_text"]

    # approved_not_sold (other store won)
    o_app = _offer("o_app", group_id="store1", status="Created", call_center=cc_meta, call_center_user="agent1")
    ord_other = _order("ord_other", offer_doc=_offer("o_other", group_id="store2"), created_at=T0 + timedelta(minutes=40))
    rec_ans = classify_callcenter_offer(o_app, req, [ord_other], notifs, SETTINGS, T0 + timedelta(hours=1))
    assert rec_ans["outcome"] == "approved_not_sold"

    # expired_waiting_approval (still Pending_Approval when other store ordered)
    o_pa = _offer(
        "o_pa",
        group_id="store1",
        status="Pending_Approval",
        created_at=T0 + timedelta(minutes=10),
        call_center=cc_meta,
        call_center_user="agent1",
    )
    rec_exp = classify_callcenter_offer(
        o_pa,
        req,
        [ord_other],
        [_notif("o_pa", "OFFER_APPROVAL_REQUEST", created_at=T0 + timedelta(minutes=12), owner_group="store1")],
        SETTINGS,
        T0 + timedelta(hours=1),
    )
    assert rec_exp["outcome"] == "expired_waiting_approval"
    assert rec_exp["approval_wait_minutes"] == 28.0

    # discarded_by_store
    o_rej = _offer("o_rej", group_id="store1", status="Rejected", call_center=cc_meta, call_center_user="agent1")
    assert classify_callcenter_offer(o_rej, req, [], [], SETTINGS, T0 + timedelta(hours=1))["outcome"] == "discarded_by_store"

    # canceled
    ord_canc = _order("ord_c", offer_doc=o_sold, status="CANCELED", cancellation=None)
    assert classify_callcenter_offer(o_sold, req, [ord_canc], [], SETTINGS, T0 + timedelta(hours=1))["outcome"] == "canceled"

    # withdrawn
    o_w = _offer(
        "o_w",
        group_id="store1",
        status="Created",
        call_center=cc_meta,
        call_center_user="agent1",
        withdrawal={"by": "agent1", "at": T0 + timedelta(minutes=25), "previous_status": "Created"},
    )
    assert classify_callcenter_offer(o_w, req, [], [], SETTINGS, T0 + timedelta(hours=1), is_archived=True)["outcome"] == "withdrawn"

    # pending_approval (open request)
    assert classify_callcenter_offer(o_pa, req, [], [], SETTINGS, T0 + timedelta(hours=1))["outcome"] == "pending_approval"

    # open (approved, request still open)
    assert classify_callcenter_offer(o_app, req, [], [], SETTINGS, T0 + timedelta(hours=1))["outcome"] == "open"


def test_boolean_removed_field_does_not_crash_buying_or_selling():
    req_buy = _req(req_id="req_bool_removed_buy", creator="buyer1", removed=True)
    buy_recs = classify_buying(req_buy, [], [], [], [], SETTINGS, T0 + timedelta(days=1))
    assert len(buy_recs) == 1
    assert buy_recs[0]["outcome"] == "removed"
    assert buy_recs[0]["removed"] is True

    req_sell = _req(req_id="req_bool_removed_sell", creator="buyer1", sellers=["s1"], removed=True)
    off = _offer("o_bool_rem", request_id="req_bool_removed_sell", group_id="s1", status="Created", price=250.0)
    sell_recs = classify_selling(req_sell, [off], [], [], [], [], [], SETTINGS, T0 + timedelta(days=1))
    assert len(sell_recs) == 1
    assert sell_recs[0]["outcome"] == "buyer_no_order"

