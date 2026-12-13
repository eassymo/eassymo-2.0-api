"""Frozen pre-change copies of functions the performance plan rewrote.

They are test and parity oracles (tests/ and scripts/check_perf_parity.py compare new output against them).
Never import this module from app/. Do not edit a copy to make a difference go away.
"""
from app.repositories import GroupRepository as groupRepository
from app.repositories import OfferRepository as offerRepository
from app.repositories import PartRequestRepository as partRequestRepository
from app.repositories import RequestStatusByGroupRepository as requestStatusByGroupRepository
from app.schemas.Groups import GroupSchema
from app.schemas.Offer import OfferStatus
from app.schemas.PartRequest import PartRequest
from app.services import OfferService as _offer_service


def _find_existing_order_for_selection(request_id):
    # Resolved at call time so a test patching OfferService's helper patches the legacy copy too.
    return _offer_service._find_existing_order_for_selection(request_id)


def _status_value(status):
    return _offer_service._status_value(status)


def find_request_offers_by_groups_legacy(request_id: str):
    part_request_data = partRequestRepository.find_one_by_id(request_id)
    part_request = PartRequest(**part_request_data)
    # Selected sellers plus the buyer's followers, each store once.
    store_ids = dict.fromkeys([*(part_request.subscribedSellers or []), *(part_request.subscribedFollowers or [])])

    seller_dict = list(map(lambda seller_id: {
        "seller_id": seller_id,
        "has_offered": False,
        "no_stock": False,
        "rejected": False,
        "offer_summary": None,
    }, store_ids))

    active_order = _find_existing_order_for_selection(request_id)
    ordered_group = str((active_order or {}).get("offer", {}).get("group_id") or "")

    for seller in seller_dict:
        offers = list(offerRepository.find_by_request_id_and_group(
            request_id, [seller["seller_id"]]))

        # Offers the store withdrew (No_Inventory, e.g. it canceled the order) or that were rejected don't count.
        live = [o for o in offers if _status_value(o.get("status")) != "No_Inventory"]
        if live:
            seller["has_offered"] = True
            best = min(live, key=lambda o: o.get("price") if o.get("price") is not None else float("inf"))
            created = best.get("createdAt")
            seller["offer_summary"] = {
                "offer_id": str(best["_id"]) if best.get("_id") is not None else None,
                "price": best.get("price"),
                "created_at": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else ""),
                "ordered": bool(active_order) and str(seller["seller_id"]) == ordered_group,
                "order_id": str(active_order["_id"]) if active_order and str(seller["seller_id"]) == ordered_group else None,
            }
        elif offers:
            seller["no_stock"] = True  # every offer this store made was withdrawn (it canceled)

        request_status = requestStatusByGroupRepository.find_by_group_and_request_id(
            seller["seller_id"], request_id)

        if request_status is not None:
            if request_status.status == OfferStatus.no_inventory:
                seller["no_stock"] = True
            elif request_status.status == OfferStatus.rejected:
                seller["rejected"] = True

    have_offered = []
    have_not_offered = []
    no_stock = []
    rejected = []

    for seller in seller_dict:
        group_data = groupRepository.find_by_id(seller["seller_id"])
        if group_data is None:
            continue

        group_json = GroupSchema(**group_data).toJson()

        if seller["has_offered"]:
            have_offered.append({**group_json, "offer_summary": seller["offer_summary"]})
        elif not seller["no_stock"] and not seller["rejected"]:
            have_not_offered.append(group_json)

        if seller["no_stock"]:
            no_stock.append(group_json)
        if seller["rejected"]:
            rejected.append(group_json)

    return {
        "have_offered": have_offered,
        "have_not_offered": have_not_offered,
        "no_stock": no_stock,
        "rejected": rejected,
    }
