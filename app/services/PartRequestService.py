from app.repositories import PartRequestRepository as partRequestRepository
from app.schemas.PartRequest import (
    PartRequest,
    PartRequestEdit,
    PartRequestStatus,
    PartRequestGroupedByDate,
    FulfillmentType,
    validate_delivery_fulfillment,
)
from app.schemas.Offer import OfferStatus
from app.repositories import GroupCarRepository as groupCarRepository
from app.repositories import GroupRepository as groupRepository
from app.repositories import OfferRepository as offerRepository
from app.repositories import OfferArchiveRepository as offerArchiveRepository
from app.services import PartRemovalService as partRemovalService
from app.services import authz
from app.services.PartRemovalService import REASON as PART_REMOVED_REASON
from app.utils.datetime_utils import serialize_datetime
from app.repositories import RequestStatusByGroupRepository as requestStatusByGroupRepository
from app.repositories import ChatRepository as chatRepository
from app.repositories import GroupConfigRepository as groupConfigRepository
from app.repositories import ListsRepository as listRepository
from app.repositories import CallCenterConnectionRepository as callCenterConnectionRepository
from app.repositories import CallCenterRequestStatusRepository as callCenterRequestStatusRepository
from app.repositories import CommissionerInviteRepository as commissionerInviteRepository
from app.services.CallCenterService import (
    _build_offer_summary as _build_cc_offer_summary,
    _extract_offer_cc_id,
)
from app.schemas.Groups import GroupType, GroupSchema
from app.schemas.Offer import Offer
from fastapi import HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from uuid import uuid4
from bson import ObjectId
from typing import List, Any, Dict, Optional
from datetime import datetime, timedelta, timezone
from dateutil import parser as date_parser
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from app.services import GroupService as groupService
from app.utils.notification_routes import seller_offer_creator_path
from app.factories.NotificationsCreator import (
    create_part_changed_notification,
)
from app.utils.display_text import vehicle_label
from app.utils.notifications import send_notifications_batch
from app.services import ListsService as listService
from app.services import ArmadoraCompatibilityService
from app.services import SistemasCompatibilityService
from app.services import SellerReachService as sellerReachService
from app.services import GroupConfigService

import logging
import math
import unicodedata
import pymongo

from app.services import RouteService
from app.services import search_terms
from app.services import dashboard_states
from app.services.dashboard_states import (
    count_offers_for_dashboard as __count_offers_for_grouped_dashboard,
    offer_posted_via_call_center as _offer_posted_via_call_center,
    offer_status_value as _offer_status_value,
    part_request_has_commissioner as _part_request_has_commissioner,
)

logger = logging.getLogger(__name__)


def _empty_commissioner_connections() -> Dict[str, Any]:
    """Shape expected by _commissioner_reach after __find_commissioner_group_connections; never return a bare []."""
    return {
        "commissioner_groups_from_lists": [],
    }


def _default_fulfillment_type_on_dict(doc: Dict[str, Any]) -> Dict[str, Any]:
    if not doc.get("fulfillment_type"):
        return {**doc, "fulfillment_type": FulfillmentType.delivery.value}
    return doc


def _normalize_subscribed_seller_ids(raw: Optional[List[Any]]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for item in raw or []:
        if item is None:
            continue
        if isinstance(item, str):
            sid = item.strip()
        elif isinstance(item, ObjectId):
            sid = str(item).strip()
        elif isinstance(item, dict):
            oid = item.get("$oid") or item.get("_id")
            if isinstance(oid, dict) and "$oid" in oid:
                sid = str(oid["$oid"]).strip()
            else:
                sid = str(oid or item.get("groupId") or item.get("id") or "").strip()
        else:
            sid = str(getattr(item, "_id", None) or getattr(item, "id", None) or item).strip()
        if sid and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


def expand_subscribed_sellers_with_accepted_comisionados(
    subscribed_sellers: Optional[List[Any]],
    creator_group_id: Optional[str] = None,
) -> List[str]:
    """One hop: add invited_group_id for ACCEPTED invites of every commissioner in subscribed_sellers."""
    normalized = _normalize_subscribed_seller_ids(subscribed_sellers)
    if not normalized:
        return []
    docs = list(
        groupRepository.find_many_by_string_ids(
            normalized, {"is_commissioner": 1}
        )
    )
    commissioner_ids: List[str] = []
    for doc in docs:
        if doc.get("is_commissioner") is True:
            commissioner_ids.append(str(doc["_id"]))
    invited = commissionerInviteRepository.find_accepted_invited_group_ids_for_commissioners(
        commissioner_ids
    )
    creator = str(creator_group_id).strip() if creator_group_id else ""
    merged: List[str] = []
    merged_set: set[str] = set()
    for gid in normalized:
        if creator and gid == creator:
            continue
        if gid not in merged_set:
            merged_set.add(gid)
            merged.append(gid)
    for gid in invited:
        if creator and gid == creator:
            continue
        if gid not in merged_set:
            merged_set.add(gid)
            merged.append(gid)
    return merged


# Fields of a garage car that sellers may see in a marketplace request. Everything else
# (plate, service order, note, photos, hidden/audit fields, keys) stays on the shop's own screens.
MARKETPLACE_VEHICLE_FIELDS = (
    "_id", "maker", "model", "year", "subModel", "engine", "vin", "group", "user", "createdAt")


def _marketplace_vehicle_snapshot(vehicle: Optional[dict]) -> Optional[dict]:
    """Car snapshot for a marketplace request: sellers see the VIN, never plate or service order."""
    if not vehicle:
        return vehicle
    return {k: vehicle[k] for k in MARKETPLACE_VEHICLE_FIELDS if k in vehicle}


def _vehicle_maker_from_information(vehicle_information: Any) -> Optional[str]:
    if vehicle_information is None:
        return None
    if isinstance(vehicle_information, dict):
        maker = vehicle_information.get("maker")
    else:
        maker = getattr(vehicle_information, "maker", None)
    if maker is None:
        return None
    maker_str = str(maker).strip()
    return maker_str or None


def _now() -> datetime:
    return datetime.now(ZoneInfo('UTC'))


def _commissioner_reach(creator_group: str, commissioner_group: Optional[str]) -> List[str]:
    """Stores near the buyer from the commissioner's lists, added to every part's sellers."""
    if commissioner_group is None:
        return []
    creator = str(creator_group).strip() if creator_group else ""
    connections = __find_commissioner_group_connections(
        creator_group_id=creator_group,
        commissioner_group_id=commissioner_group
    )
    return [
        group.id
        for group in connections["commissioner_groups_from_lists"]
        if not (creator and str(group.id).strip() == creator)
    ]


def _part_audiences(
    creator_group: str,
    vehicle_maker: Optional[str],
    part_list: List[Any],
    base_sellers_for,
    subscribed_followers: Optional[List[str]],
    commissioner_store_ids: List[str],
) -> List[dict]:
    """Per part: base sellers + commissioner stores, accepted-comisionado expansion, then compatibility.

    Store configs are read once over the union of every part's sellers, not once per part.
    """
    expanded_by_base: Dict[tuple, List[str]] = {}
    expanded_per_part: List[List[str]] = []
    for index in range(len(part_list)):
        base = list(base_sellers_for(index) or [])
        key = tuple(base)
        if key not in expanded_by_base:
            sellers = list(base)
            for store_id in commissioner_store_ids:
                if store_id not in sellers:
                    sellers.append(store_id)
            expanded_by_base[key] = expand_subscribed_sellers_with_accepted_comisionados(sellers, creator_group)
        expanded_per_part.append(expanded_by_base[key])

    union = __dedupe_group_ids([gid for sellers in expanded_per_part for gid in sellers])
    configs = groupConfigRepository.find_by_group_ids(union)

    parts: List[dict] = []
    for index, car_part in enumerate(part_list):
        subscribed, non_compatible = __resolve_subscribed_and_non_compatible(
            expanded_per_part[index],
            vehicle_maker,
            car_part,
            configs,
        )
        parts.append({
            "index": index,
            "subscribed": subscribed,
            "non_compatible": non_compatible,
            "audience": sellerReachService.audience(subscribed, subscribed_followers),
        })
    return parts


def compute_part_audiences(
    creator_group: str,
    vehicle_id: str,
    part_list: List[Any],
    subscribed_sellers: List[str],
    subscribed_followers: List[str],
    commissioner_group: Optional[str],
) -> List[dict]:
    """The sellers each part would reach, exactly as insert() resolves them. Reads only."""
    vehicle_maker = _vehicle_maker_from_information(groupCarRepository.find_by_id(vehicle_id))
    commissioner_store_ids = _commissioner_reach(creator_group, commissioner_group)
    return _part_audiences(
        creator_group, vehicle_maker, part_list or [], lambda _index: subscribed_sellers,
        subscribed_followers, commissioner_store_ids,
    )


def _validate_reach_plan(part_request: PartRequest) -> None:
    plan = part_request.reach_plan
    if plan is None:
        return
    selected = set(part_request.subscribedSellers or [])
    outside = [seller for seller in plan.capped_sellers if seller not in selected]
    if outside:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"reach_plan.capped_sellers must be among subscribedSellers: {outside}",
        )
    part_count = len(part_request.partList or [])
    if any(index < 0 or index >= part_count for index in plan.wide_part_indexes):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="reach_plan.wide_part_indexes out of range",
        )


def _roll_back_insert(creator_group: str, reserved: List[tuple], inserted_ids: List[Any]) -> None:
    """Undo a batch that failed before anyone was notified: drop inserted docs, give slots back."""
    try:
        partRequestRepository.delete_by_ids(inserted_ids)
    except Exception as error:
        print(f"Seller reach: failed to roll back part requests {inserted_ids}: {error}")
    try:
        chatRepository.delete_by_request_ids([str(request_id) for request_id in inserted_ids])
    except Exception as error:
        print(f"Seller reach: failed to roll back chats {inserted_ids}: {error}")
    for day, request_id in reserved:
        try:
            sellerReachService.release(creator_group, day, request_id)
        except Exception as error:
            print(f"Seller reach: failed to release slot {request_id} ({day}): {error}")


def insert(part_request: PartRequest, user_token: str = None):
    reserved: List[tuple] = []  # (day, request_id) of slots this call reserved
    inserted_ids = []
    committed = False
    try:
        try:
            validate_delivery_fulfillment(
                part_request.fulfillment_type,
                part_request.delivery_address,
                part_request.delivery_contact,
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        _validate_reach_plan(part_request)

        # Store setting: an old client may still send followers; new requests honor the setting.
        if not GroupConfigService.include_followers(part_request.creatorGroup):
            part_request.subscribedFollowers = []

        if part_request.parent_request_uid != None and len(part_request.parent_request_uid) > 0:
            parent_request_uid = part_request.parent_request_uid
        else:
            parent_request_uid = str(uuid4())
        part_req = part_request.dict()
        # Do not persist empty client id; Mongo assigns _id (empty id breaks commissioner/offer matching).
        part_req.pop("id", None)
        part_req.pop("_id", None)
        part_req["fulfillment_type"] = part_request.fulfillment_type.value
        vehicle_information = groupCarRepository.find_by_id(
            part_req["vehicleId"])

        vehicle_information = _marketplace_vehicle_snapshot(vehicle_information)

        creator_group_data = groupRepository.find_by_id(
            part_request.creatorGroup)

        if creator_group_data != None:
            part_request.group_info = GroupSchema(**creator_group_data)

        commissioner_store_ids = _commissioner_reach(
            part_request.creatorGroup, part_request.commissioner_group)

        plan = part_request.reach_plan
        wide_indexes = set(plan.wide_part_indexes) if plan is not None else set()
        selected_sellers = list(part_request.subscribedSellers or [])

        def base_sellers_for(index: int) -> List[str]:
            if plan is not None and index not in wide_indexes:
                return plan.capped_sellers
            return selected_sellers

        part_list = list(part_request.partList or [])
        parts = _part_audiences(
            part_request.creatorGroup,
            _vehicle_maker_from_information(vehicle_information),
            part_list,
            base_sellers_for,
            part_request.subscribedFollowers,
            commissioner_store_ids,
        )

        # Decide every part before inserting any; parts the buyer chose as wide take slots first.
        request_ids = [ObjectId() for _ in parts]
        decisions: List[Optional[dict]] = [None] * len(parts)
        now = _now()
        limits = sellerReachService.limits_for(part_request.creatorGroup)
        for index in sorted(range(len(parts)), key=lambda i: i not in wide_indexes):
            decision = sellerReachService.decide(
                part_request.creatorGroup, str(request_ids[index]), parts[index]["audience"], 0, None, now,
                limits=limits)
            decisions[index] = decision
            if decision["tier"] == "wide":
                reserved.append((decision["day"], str(request_ids[index])))

        docs: List[dict] = []
        for index, car_part in enumerate(part_list):
            part_request_payload = {
                **part_req,
                "_id": request_ids[index],
                "part": car_part,
                "vehicleInformation": vehicle_information,
                "parent_request_uid": parent_request_uid,
                "status": part_request.status.value,
                "specific_order_uid": part_request.specific_order_uid,
                "subscribedSellers": parts[index]["subscribed"],
                "nonCompatibleSellers": parts[index]["non_compatible"],
                "reach": decisions[index],
                "createdAt": _now()
            }
            del part_request_payload["partList"]
            docs.append(part_request_payload)
        # Ordered batch: the pre-generated ids are the inserted ids, so rollback deletes them all.
        inserted_ids.extend(request_ids)
        partRequestRepository.insert_many(docs)
        chatRepository.insert_missing_for_requests(
            [(str(request_id), part_request.creatorGroup) for request_id in request_ids])
        committed = True

        found_part_requests = list(partRequestRepository.find(
            {"_id": {"$in": inserted_ids}}, {}))

        found_part_requests = [__format_part_request(
            part_request) for part_request in found_part_requests]

        from app.services import notification_fanout

        creator_name = part_request.group_info.name if part_request.group_info else ""
        notification_fanout.fanout_part_request_created(
            part_requests=found_part_requests,
            creator_group_name=creator_name,
            subscribed_sellers=list(part_request.subscribedSellers or []),
            subscribed_followers=list(part_request.subscribedFollowers or []),
            commissioner_group=part_request.commissioner_group,
        )

        return found_part_requests
    except Exception as e:
        if not committed:
            _roll_back_insert(part_request.creatorGroup, reserved, inserted_ids)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(
            status_code=500, detail=f'Error while inserting part request {e}')


def __find_commissioner_group_connections(creator_group_id: str, commissioner_group_id: str) -> Dict[str, Any]:
    # TODO: Encontrar a los grupos del comisionado que esten cercanos a el grupo que esta creando la solicitud
    try:
        creator_group_data = groupRepository.find_by_id(creator_group_id)
        if creator_group_data != None:
            creator_group = GroupSchema(**creator_group_data)

            if creator_group.location is None:
                return _empty_commissioner_connections()

            commissioner_group_lists = list(
                listRepository.find_all_groups_in_user_lists(None, commissioner_group_id))

            all_group_ids = []
            for list_data in commissioner_group_lists:
                if 'all_groups' in list_data:
                    all_group_ids.extend(list_data['all_groups'])

            unique_group_ids = list(set(all_group_ids))

            if not unique_group_ids:
                return _empty_commissioner_connections()

            nearby_groups = list(groupRepository.find_within_radius(
                group_ids=unique_group_ids,
                center_location=creator_group.location.dict(),
                radius_meters=500
            ))

            commissioner_groups_from_lists: List[GroupSchema] = []
            for group_data in nearby_groups:
                commissioner_groups_from_lists.append(
                    GroupSchema(**group_data))

            return {
                "commissioner_groups_from_lists": commissioner_groups_from_lists,
            }
        else:
            return _empty_commissioner_connections()

    except HTTPException as e:
        raise e


def __dedupe_group_ids(group_ids: List[str]) -> List[str]:
    unique: List[str] = []
    seen: set[str] = set()
    for group_id in group_ids or []:
        normalized = str(group_id).strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique


def __resolve_subscribed_and_non_compatible(
    candidate_seller_ids: List[str],
    vehicle_maker: Optional[str],
    car_part: Any,
    configs: Optional[Dict[str, dict]] = None,
) -> tuple[List[str], List[Dict[str, str]]]:
    candidates = __dedupe_group_ids(candidate_seller_ids)

    armadora_eval = ArmadoraCompatibilityService.evaluate_bulk(
        candidates, vehicle_maker, configs=configs
    )
    armadora_excluded = {
        item["group_id"]: item["reason"]
        for item in armadora_eval.get("excluded", [])
        if item.get("group_id")
    }

    sistemas_eval = SistemasCompatibilityService.evaluate_bulk_for_car_part(
        armadora_eval.get("compatible", []), car_part, configs=configs
    )
    sistemas_excluded = {
        item["group_id"]: item["reason"]
        for item in sistemas_eval.get("excluded", [])
        if item.get("group_id")
    }

    non_compatible: List[Dict[str, str]] = []
    for group_id in candidates:
        if group_id in armadora_excluded:
            non_compatible.append(
                {"group_id": group_id, "reason": armadora_excluded[group_id]}
            )
        elif group_id in sistemas_excluded:
            non_compatible.append(
                {"group_id": group_id, "reason": sistemas_excluded[group_id]}
            )

    return sistemas_eval.get("compatible", []), non_compatible


def __format_part_request(part_request):
    part_request = PartRequest(**part_request)
    return part_request.toJson()


def find(user_uid: str | None, group_id: str | None, specific_order_uid: str | None, status: str | None):
    try:
        clean_user_uid = user_uid.strip() if isinstance(user_uid, str) and user_uid.strip() else None
        clean_group_id = group_id.strip() if isinstance(group_id, str) and group_id.strip() else None
        clean_specific_uid = specific_order_uid.strip() if isinstance(specific_order_uid, str) and specific_order_uid.strip() else None
        clean_status = status.strip() if isinstance(status, str) and status.strip() else None

        filters: Dict[str, Any] = {}

        if clean_user_uid and clean_group_id:
            filters = {
                "$or": [
                    {"creatorUser": clean_user_uid},
                    {"subscribedSellers": clean_group_id},
                    {"subscribedFollowers": clean_group_id},
                ]
            }

        if clean_specific_uid:
            filters = {**filters, "specific_order_uid": clean_specific_uid}

        if not filters:
            raise HTTPException(
                status_code=400,
                detail="At least specific_order_uid or both user_uid and group_id are required",
            )

        if clean_status:
            filters = {**filters, "status": clean_status}

        found_requests = partRequestRepository.find(filters, {})

        found_requests_list = list(found_requests)
        return format_part_requests(found_requests_list)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while fetching part requests: {e}')


def find_by_id(id, request: Request | None = None):
    try:
        found_request = list(partRequestRepository.find_by_id(id))
        if found_request is not None and len(found_request) > 0:
            found_request = found_request[0]

        if found_request is not None:
            offers_for_request = list(offerRepository.find(
                {'request_id': str(found_request["_id"])}))
            found_request = {
                **found_request,
                "_id": str(found_request["_id"]),
                "show_ranking": len(offers_for_request) > 1,
                "createdAt": str(found_request["createdAt"]),
                "updatedAt": str(found_request["updatedAt"]),
                "vehicleInformation": {
                    **found_request["vehicleInformation"],
                    "_id": str(found_request["_id"]),
                    "createdAt": str(found_request["createdAt"])
                },
                "group_info": {
                    **found_request["group_info"],
                    "_id": str(found_request["_id"])
                },
            }
            found_request = _default_fulfillment_type_on_dict(found_request)

            found_request["partList"] = __find_sister_part_list(found_request["specific_order_uid"]) \
                if found_request.get("specific_order_uid") else __alone_part_list(found_request)

            creator_group_id = found_request.get("creatorGroup")
            logged_in_user, store, is_buyer = _viewer(request, creator_group_id)
            cc_linked_stores = (
                _cc_linked_stores_for_viewer(store)
                if (store and not is_buyer)
                else None
            )
            enriched = False
            if creator_group_id and (is_buyer or store):
                if cc_linked_stores is not None:
                    enriched_requests = __attach_offers_to_part_requests(
                        [found_request],
                        creator_group_id,
                        logged_in_user,
                        [],
                        None,
                        offer_owner_group=None,
                        callcenter_id=store,
                        is_buyer_view=False,
                    )
                else:
                    # The buyer's store gets every offer; another store only its own (and what it lost to a removal).
                    enriched_requests = __attach_offers_to_part_requests(
                        [found_request],
                        creator_group_id,
                        logged_in_user,
                        [],
                        None,
                        None if is_buyer else store,
                        is_buyer_view=is_buyer,
                    )
                if enriched_requests:
                    found_request = enriched_requests[0]
                    enriched = True

            # Snapshot unstripped access lists before __store_view filters them down for the response payload,
            # so router-level read authz can still authorize subscribed sellers and linked call centers.
            req_state = getattr(request, "state", None)
            if req_state is not None:
                req_state._part_request_authz = {
                    "subscribedSellers": list(found_request.get("subscribedSellers") or []),
                    "subscribedFollowers": list(found_request.get("subscribedFollowers") or []),
                }

            # Only the buyer's store reads who changed or removed a part, and other stores' offers and entries.
            if is_buyer:
                comm_gid = str(found_request.get("commissioner_group") or "").strip()
                if comm_gid and ObjectId.is_valid(comm_gid) and not found_request.get("commissioner_group_name"):
                    comm_doc = groupRepository.find_by_id(comm_gid)
                    if comm_doc and comm_doc.get("name"):
                        found_request["commissioner_group_name"] = comm_doc.get("name")
            else:
                if not enriched:
                    found_request = {**__unenriched_part(found_request), "offers": []}
                if cc_linked_stores is not None:
                    _attach_cc_subscribed_groups([found_request], store, cc_linked_stores)
                found_request = __store_view(found_request, store)
                found_request["partList"] = [
                    {k: v for k, v in __store_view(part, store).items() if k != "offers"}
                    for part in found_request.get("partList") or []
                ]

        return found_request
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while inserting group vehicle {e}')


def _cc_linked_stores_for_viewer(store_id: Optional[str]) -> Optional[List[str]]:
    """Return deduplicated connected store IDs if `store_id` is a call-center group, else None."""
    clean_id = str(store_id or "").strip()
    if not clean_id or not ObjectId.is_valid(clean_id):
        return None
    try:
        docs = list(groupRepository.find_many_by_string_ids([clean_id], {"is_callcenter": 1}))
    except KeyError:
        return None
    group_doc = docs[0] if docs else None
    if not isinstance(group_doc, dict) or group_doc.get("is_callcenter") is not True:
        return None
    connections = callCenterConnectionRepository.find_many({"callcenter_id": clean_id}) or []
    linked: List[str] = []
    seen: set[str] = set()
    for conn in connections:
        gid = conn.get("group_id") if isinstance(conn, dict) else getattr(conn, "group_id", None)
        gid_str = str(gid).strip() if gid is not None else ""
        if gid_str and gid_str not in seen:
            seen.add(gid_str)
            linked.append(gid_str)
    return linked


def _attach_cc_subscribed_groups(
    parts: List[dict],
    cc_id: str,
    linked_store_ids: List[str],
) -> None:
    """Attach `subscribed_groups` (linked stores only) to each part before __store_view strips subscribedSellers."""
    if not parts:
        return
    linked_set = set(linked_store_ids)
    part_ids: List[str] = []
    sellers_by_part: Dict[str, List[str]] = {}
    needed_group_ids: List[str] = []
    seen_groups: set[str] = set()

    for part in parts:
        pid = str(part.get("_id") or "")
        if not pid:
            part["subscribed_groups"] = []
            continue
        part_ids.append(pid)
        raw_sellers = _normalize_subscribed_seller_ids(part.get("subscribedSellers"))
        part_linked = [sid for sid in raw_sellers if sid in linked_set]
        sellers_by_part[pid] = part_linked
        for sid in part_linked:
            if sid not in seen_groups:
                seen_groups.add(sid)
                needed_group_ids.append(sid)

    if not part_ids or not needed_group_ids:
        for part in parts:
            part["subscribed_groups"] = []
        return

    groups_by_id: Dict[str, Dict[str, Any]] = {}
    for doc in groupRepository.find_many_by_string_ids(needed_group_ids, {"name": 1, "owner": 1}):
        groups_by_id[str(doc["_id"])] = doc

    cc_offers = list(
        offerRepository.find(
            {
                "request_id": {"$in": part_ids},
                "group_id": {"$in": needed_group_ids},
                "call_center_that_posted_offer._id": str(cc_id),
            },
            {
                "group_id": 1,
                "request_id": 1,
                "status": 1,
                "brand": 1,
                "price": 1,
                "createdAt": 1,
                "updatedAt": 1,
                "call_center_that_posted_offer": 1,
            },
        )
    )
    offers_by_key: Dict[tuple, List[Dict[str, Any]]] = {}
    for offer in cc_offers:
        if _extract_offer_cc_id(offer) != str(cc_id):
            continue
        req_k = str(offer.get("request_id") or "")
        grp_k = str(offer.get("group_id") or "")
        if req_k and grp_k:
            offers_by_key.setdefault((req_k, grp_k), []).append(offer)

    cc_statuses = callCenterRequestStatusRepository.find_many(
        {
            "callcenter_id": str(cc_id),
            "request_id": {"$in": part_ids},
        }
    ) or []
    status_by_key: Dict[tuple, Dict[str, Any]] = {}
    for sdoc in cc_statuses:
        req_k = str(sdoc.get("request_id") or "")
        grp_k = str(sdoc.get("group_id") or "")
        if req_k and grp_k:
            status_by_key[(req_k, grp_k)] = sdoc

    for part in parts:
        pid = str(part.get("_id") or "")
        entries: List[Dict[str, Any]] = []
        for gid in sellers_by_part.get(pid, []):
            gdoc = groups_by_id.get(gid)
            if not gdoc:
                continue
            group_offers = offers_by_key.get((pid, gid), [])
            summary = _build_cc_offer_summary(group_offers)
            sdoc = status_by_key.get((pid, gid))
            entries.append(
                {
                    "group_id": gid,
                    "owner": gdoc.get("owner"),
                    "group_name": gdoc.get("name") or "Unknown",
                    "offers_count": summary["count"],
                    "offer_summary": summary,
                    "callcenter_status": sdoc.get("status") if sdoc else None,
                    "callcenter_status_id": (
                        str(sdoc.get("_id")) if sdoc and sdoc.get("_id") else None
                    ),
                }
            )
        part["subscribed_groups"] = entries


def _viewer(request: Request | None, creator_group_id) -> tuple:
    """(uid, store, is_buyer) for a read: `store` is the selected store (GroupSelected) when the caller belongs to it,
    else None; `is_buyer` when that store is the request's creator group. No caller or no store: (uid, None, False)."""
    if request is None:
        return None, None, False
    uid = (request.state._state.get("user") or {}).get("uid")
    try:
        selected = authz.selected_group(request)
    except HTTPException:
        selected = None
    store = selected if uid and selected and _user_in_group(uid, selected) else None
    return uid, store, bool(store and creator_group_id and store == str(creator_group_id))


def __alone_part_list(part_request: dict) -> List[dict]:
    """The part list of a part with no order uid: just the part, never the shared "" bucket of every buyer's parts
    without one. Same rule as the sister query: an open part that wasn't removed."""
    if part_request.get("status") != PartRequestStatus.CREATED.value or part_request.get("removed"):
        return []
    return [_default_fulfillment_type_on_dict({"_id": str(part_request["_id"]), "part": part_request.get("part")})]


def __find_sister_part_list(specific_order_uid: str):
    try:
        sister_requests = list(
            partRequestRepository.find_sister_part_requests(specific_order_uid, status=PartRequestStatus.CREATED.value))

        formatted_sister_requests = []

        for sister_part in sister_requests:
            formatted_sister_requests.append(
                _default_fulfillment_type_on_dict({
                    **sister_part,
                    "_id": str(sister_part["_id"]),
                })
            )

        return formatted_sister_requests
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while inserting group vehicle {e}')


def format_part_requests(part_requests):
    formatted_requests = []
    for part_request in part_requests:
        formatted_requests.append(
            _default_fulfillment_type_on_dict({
                **part_request,
                "vehicleInformation": {
                    **part_request["vehicleInformation"],
                    "_id": str(part_request["vehicleInformation"]["_id"])
                },
                "_id": str(part_request["_id"])
            })
        )
    return formatted_requests


def find_grouped(
        group_id: str,
        group_role: str,
        creator_group: str,
        vehicle_model: str,
        vehicle_id: str,
        created_at: str,
        search_argument: str,
        page: int = 1,
        limit: int = 10,
        state: Optional[str] = None,
        open_only: bool = False,
        since: Optional[str] = None,
):
    window = since_match(since, _now())
    try:
        filters = __format_grouped_filters(
            group_id,
            group_role,
            creator_group,
            vehicle_model,
            vehicle_id,
            created_at,
            search_argument,
        )
        if window:
            filters["$and"].append(window)

        role = int(group_role)

        # Sellers only ever see open requests. Buyers do on Inicio (open_only, or a state filter); Transacciones and the
        # vehicle monitor read this same route and keep the ordered ones.
        valid_state = state in dashboard_states.states_for_role(role)
        if role == GroupType.CAR_SHOP.value or open_only or valid_state:
            filters["status"] = PartRequestStatus.CREATED.value

        skip = (page - 1) * limit

        query_filters = filters
        total_count = None
        if valid_state:
            if role == GroupType.CAR_SHOP.value:
                filters["$and"].append({"creatorGroup": {"$ne": group_id}})
            states = __dashboard_states_by_request_id(filters, group_id, role)
            matching_ids = [ObjectId(rid) for rid, value in states.items() if value == state]
            total_count = len(matching_ids)
            query_filters = {"$and": [filters, {"_id": {"$in": matching_ids}}]}

        if total_count == 0:
            part_requests = []
        else:
            part_requests = list(
                partRequestRepository.find_grouped(query_filters, skip, limit))

        if len(part_requests) == 0:
            return {
                "data": part_requests,
                "pagination": {
                    "total": 0,
                    "page": page,
                    "limit": limit,
                    "total_pages": 0
                }
            }

        grouped_by_created_date = {}

        part_requests = [PartRequest(**part_request)
                         for part_request in part_requests]

        found_offers = __find_offers_for_requests(
            part_requests, group_id if role == GroupType.CAR_SHOP.value else None)

        __format_offers_with_found_requests(
            requests=part_requests, offers=found_offers, group_id=group_id)

        for part_request in part_requests:

            date_string = __mexico_day(part_request.createdAt)

            if grouped_by_created_date.get(date_string) == None:
                grouped_by_created_date[date_string] = [part_request]
            else:
                grouped_by_created_date[date_string].append(part_request)

        grouped_part_requests: List[PartRequestGroupedByDate] = []

        for date_key in grouped_by_created_date:
            grouped_part_requests.append(PartRequestGroupedByDate(
                date=date_key,
                part_requests=grouped_by_created_date[date_key]
            ))

        if total_count is None:
            total_count = partRequestRepository.count_grouped(filters)

        return {
            "data": [grouped_part_request.toJson() for grouped_part_request in grouped_part_requests],
            "pagination": {
                "total": total_count,
                "page": page,
                "limit": limit,
                "total_pages": -(-total_count // limit)
            }
        }
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error finding grouped requests {e}')


_DASHBOARD_TZ = ZoneInfo("America/Mexico_City")

# Inicio never reaches further back than this many Mexico days, today included.
INICIO_MAX_DAYS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


def since_match(since: Optional[str], now: datetime) -> Optional[dict]:
    """Inicio's window: requests from the start of Mexico day `since` (YYYY-MM-DD), never more than 30 days back."""
    if not since:
        return None
    try:
        day = datetime.strptime(since, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="since must be YYYY-MM-DD")
    floor = now.astimezone(_DASHBOARD_TZ).date() - timedelta(days=INICIO_MAX_DAYS - 1)
    start = datetime.combine(max(day, floor), datetime.min.time(), tzinfo=_DASHBOARD_TZ)
    return partRequestRepository.created_since(start.astimezone(timezone.utc))


def __mexico_day(created_at: datetime) -> str:
    """Day bucket in Mexico time; values stored without a zone are UTC."""
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=ZoneInfo("UTC"))
    return created_at.astimezone(_DASHBOARD_TZ).strftime('%Y-%m-%d')


def __dashboard_states_by_request_id(filters, group_id: str, role: int) -> Dict[str, Optional[str]]:
    """{request id: Inicio state} for every open request the filters match (bounded by the open backlog)."""
    return __states_for_docs(list(partRequestRepository.find_open_for_states(filters)), group_id, role)


def __states_for_docs(docs, group_id: str, role: int) -> Dict[str, Optional[str]]:
    ids = [str(doc["_id"]) for doc in docs]
    offers_by_request: Dict[str, list] = {}
    for offer in offerRepository.find_state_offers(
            ids, group_id if role == GroupType.CAR_SHOP.value else None):
        offers_by_request.setdefault(str(offer.get("request_id")), []).append(offer)
    return {
        str(doc["_id"]): dashboard_states.dashboard_state(doc, offers_by_request.get(str(doc["_id"]), []), role)
        for doc in docs
    }


def count_grouped_states(group_id: str, group_role: str, since: Optional[str] = None) -> Dict[str, int]:
    """Chip counts for Inicio: same open requests as the list for that role, within its day window, no search."""
    window = since_match(since, _now())
    try:
        role = int(group_role)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="group_role must be 1 or 2")
    names = dashboard_states.states_for_role(role)
    if not names:
        raise HTTPException(status_code=400, detail="group_role must be 1 or 2")
    filters = __format_grouped_filters(group_id, str(role), None, None, None, None, None)
    filters["status"] = PartRequestStatus.CREATED.value
    if role == GroupType.CAR_SHOP.value:
        filters["$and"].append({"creatorGroup": {"$ne": group_id}})
    if window:
        filters["$and"].append(window)
    counts = {name: 0 for name in names}
    for value in __dashboard_states_by_request_id(filters, group_id, role).values():
        if value in counts:
            counts[value] += 1
    return counts


# Inicio search shortcuts: how many of each, and which car state wins when a car's parts differ.
SHORTCUT_CARS = 20
SHORTCUT_PARTS = 3
# Every buyer shop is returned (the sheet shows 8 until a search narrows them); this only bounds a huge backlog.
SHORTCUT_SHOPS = 200
UNKNOWN_VEHICLE = "Vehículo"
_STATE_RANK = {"unquoted": 0, "approval": 1, "unsent": 2, "sent": 3, "offers": 0, "waiting": 1}


def _shortcut_vehicle_label(vehicle: Optional[dict]) -> str:
    """Same rule as the client's vehicleLabel: make, model, version (not "-"), year."""
    if not vehicle:
        return UNKNOWN_VEHICLE
    sub_model = vehicle.get("subModel") if vehicle.get("subModel") not in (None, "", "-") else ""
    parts = [vehicle.get("maker"), vehicle.get("model"), sub_model, vehicle.get("year")]
    return " ".join(str(p) for p in parts if p) or UNKNOWN_VEHICLE


def _utc_iso(value) -> Optional[str]:
    """Mongo hands back naive UTC datetimes: say so, or a phone reads the time as its own."""
    if not isinstance(value, datetime):
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def _more_urgent(current: Optional[str], candidate: Optional[str]) -> Optional[str]:
    if candidate is None:
        return current
    if current is None or _STATE_RANK.get(candidate, 9) < _STATE_RANK.get(current, 9):
        return candidate
    return current


def search_shortcuts(group_id: str, group_role: str) -> Dict[str, list]:
    """What Inicio's search sheet opens with: the cars with open requests (newest first, every open request, no day
    window) and, for a seller, the buyer shops those requests come from. Same visibility as the list and its counts."""
    try:
        role = int(group_role)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="group_role must be 1 or 2")
    if not dashboard_states.states_for_role(role):
        raise HTTPException(status_code=400, detail="group_role must be 1 or 2")
    seller = role == GroupType.CAR_SHOP.value
    filters = __format_grouped_filters(group_id, str(role), None, None, None, None, None)
    filters["status"] = PartRequestStatus.CREATED.value
    if seller:
        filters["$and"].append({"creatorGroup": {"$ne": group_id}})

    rows = partRequestRepository.open_shortcut_rows(filters)
    states = __states_for_docs(rows, group_id, role)

    cars: Dict[str, dict] = {}
    shops: Dict[str, dict] = {}
    for row in rows:
        rid = str(row["_id"])
        label = _shortcut_vehicle_label(row.get("vehicleInformation"))
        vehicle_id = str(row["vehicleId"]) if row.get("vehicleId") else None
        car_key = vehicle_id or (label if label != UNKNOWN_VEHICLE else f"request:{rid}")
        buyer_id = str(row["creatorGroup"]) if row.get("creatorGroup") else None
        buyer_name = (row.get("group_info") or {}).get("name") or None
        key = f"{buyer_id or ''}||{car_key}" if seller else car_key
        car = cars.get(key)
        if car is None:
            sort_at = row.get("_sortAt")
            car = cars[key] = {
                "key": key, "vehicle_id": vehicle_id, "label": label, "parts": [], "count": 0,
                "buyer_id": buyer_id if seller else None, "buyer_name": buyer_name if seller else None,
                "newest_at": _utc_iso(sort_at), "state": None,
            }
        car["count"] += 1
        part = ((row.get("part") or {}).get("tipoParteDescripcion") or "").strip()
        if part and part not in car["parts"] and len(car["parts"]) < SHORTCUT_PARTS:
            car["parts"].append(part)
        car["state"] = _more_urgent(car["state"], states.get(rid))
        if seller and buyer_id:
            shop = shops.setdefault(buyer_id, {"group_id": buyer_id, "name": buyer_name or "Taller", "count": 0})
            shop["count"] += 1

    shop_list = sorted(shops.values(), key=lambda s: (-s["count"], s["name"].lower()))
    return {"cars": list(cars.values())[:SHORTCUT_CARS], "shops": shop_list[:SHORTCUT_SHOPS]}


def find_unquoted_for_seller(group_id: str, limit: int = 200):
    """
    Every open request the seller can see (same rules as find_grouped for role 2) that the
    seller's group hasn't answered with any offer, "sin stock" included. Newest first, capped
    at `limit`; `total` counts them all so the dashboard headline is the real number.
    """
    filters = __format_grouped_filters(group_id, str(GroupType.CAR_SHOP.value), None, None, None, None, None)
    filters["status"] = PartRequestStatus.CREATED.value
    filters["$and"].append({"creatorGroup": {"$ne": group_id}})

    # Check offers only against the open requests this seller can see, so the exclusion list stays
    # as small as the open backlog instead of every request the store ever answered.
    open_ids = [str(oid) for oid in partRequestRepository.find_open_ids(filters)]
    excluded = []
    for rid in offerRepository.distinct_request_ids_for_group(group_id, open_ids):
        if rid and ObjectId.is_valid(str(rid)):
            excluded.append(ObjectId(str(rid)))

    docs = partRequestRepository.find_unquoted(filters, excluded, limit=limit)
    items = [PartRequest(**doc).toJson() for doc in docs]
    return {"items": items, "total": partRequestRepository.count_unquoted(filters, excluded)}


class LocationMissing(HTTPException):
    """A store has no usable pin, so there is no route to draw."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(status_code=422, detail=code)


def _group_point(group_id: str, code: str) -> Dict[str, float]:
    group = groupRepository.find_by_id(group_id, {"location": 1}) or {}
    coords = (group.get("location") or {}).get("coordinates") or []
    if len(coords) != 2 or not all(isinstance(c, (int, float)) and math.isfinite(c) for c in coords):
        raise LocationMissing(code)
    lng, lat = coords
    if (lng == 0 and lat == 0) or abs(lat) > 90 or abs(lng) > 180:
        raise LocationMissing(code)
    return {"lat": lat, "lng": lng}


def get_buyer_route(part_request_id: str, seller_group_id: str) -> Dict[str, Any]:
    """Driving route from the seller's store to the request's buyer. Both points come from the
    database, never from the caller. A request the seller can't see answers 404 with no
    location data (closed requests still count as visible)."""
    if not ObjectId.is_valid(part_request_id):
        raise HTTPException(status_code=404, detail="Request not found")
    filters = __format_grouped_filters(seller_group_id, str(GroupType.CAR_SHOP.value), None, None, None, None, None)
    filters["$and"].append({"_id": ObjectId(part_request_id)})
    if not partRequestRepository.find_open_ids(filters):
        raise HTTPException(status_code=404, detail="Request not found")
    request_doc = partRequestRepository.find_one_by_id(part_request_id) or {}
    buyer_group_id = str(request_doc.get("creatorGroup") or "")
    if not ObjectId.is_valid(buyer_group_id):
        raise LocationMissing("buyer_location_missing")
    origin = _group_point(seller_group_id, "seller_location_missing")
    destination = _group_point(buyer_group_id, "buyer_location_missing")
    return RouteService.get_pair_route(origin, destination)


def find_distinct_vehicle_ids_in_requests(
    group_id: Optional[str],
    group_role: Optional[str],
):
    """
    Same filter pipeline as find_grouped (group_id, group_role, optional filters),
    returns sorted distinct vehicleId strings from matching PartRequests.
    """
    filters = __format_grouped_filters(
        group_id,
        group_role
    )

    if group_role is not None and len(str(group_role)) > 0:
        role = int(group_role)
        if role == 2:
            filters["status"] = PartRequestStatus.CREATED.value
    raw_ids = partRequestRepository.distinct_vehicle_ids_grouped(filters)
    seen = set()
    out: List[str] = []
    for vid in raw_ids:
        if vid is None:
            continue
        s = str(vid).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    out.sort()
    return out


def __find_offers_for_requests(requests: List[PartRequest], group_id: str) -> List[Offer]:
    request_ids = [request.id for request in requests]

    offers_found = list(
        offerRepository.find_by_request_ids(request_ids, group_id))

    offers_found = [Offer(**offer) for offer in offers_found]

    return offers_found


def __format_offers_with_found_requests(requests: List[PartRequest], offers: List[Offer], group_id: str):
    for request in requests:
        matching_for_request = [
            offer for offer in offers
            if offer.request_id == request.id
        ]
        request.offers_amount = __count_offers_for_grouped_dashboard(
            matching_for_request, request)

        offers_found = __filter_part_offer_by_request_id(
            offers, request, group_id)
        if len(offers_found) > 0:
            request.offers = offers_found
        else:
            request.offers = []


def __filter_part_offer_by_request_id(offers: List[Offer], request: PartRequest, group_id: str):

    creator_group = request.creatorGroup

    matching_offers = [
        offer for offer in offers
        if offer.request_id == request.id
    ]

    if len(matching_offers) > 0:
        gv = _normalize_group_id_for_offer_filter(group_id)
        cv = _normalize_group_id_for_offer_filter(creator_group)
        if gv == cv:
            has_commissioner = _part_request_has_commissioner(request)
            filtered: List[Offer] = []
            for offer in matching_offers:
                sv = _offer_status_value(offer)
                if sv in (OfferStatus.pending_changes.value, OfferStatus.no_inventory.value):
                    continue
                if sv == OfferStatus.pending_approval.value and not has_commissioner:
                    continue
                if has_commissioner:
                    comm_val = getattr(offer, "commissioner_price", None)
                    redacted_price = comm_val if sv == OfferStatus.selected.value else None
                    redacted_comm = comm_val if sv == OfferStatus.selected.value else None
                    if hasattr(offer, "model_copy"):
                        offer = offer.model_copy(
                            update={"price": redacted_price, "commissioner_price": redacted_comm}
                        )
                    else:
                        import copy

                        offer = copy.copy(offer)
                        offer.price = redacted_price
                        offer.commissioner_price = redacted_comm
                filtered.append(offer)
            matching_offers = filtered

    return matching_offers


def _normalize_group_id_for_offer_filter(raw) -> str:
    if raw is None:
        return ""
    return str(raw).strip()


def __format_grouped_filters(
    group_id: str,
    group_role: str,
    creatorGroup: str | None,
    vehicle_model: str | None,
    vehicle_id: str | None,
    created_at: str | None,
    search_argument: str | None,
):

    current_group_role = None

    if group_role != None and len(group_role) > 0:
        current_group_role = int(group_role)

    filters = {
        "$and": [

        ]
    }
    if group_id is not None:
        if current_group_role == GroupType.CAR_SHOP.value:
            filters["$and"].append({
                "$or": [
                    {"subscribedSellers": group_id},
                    {"subscribedFollowers": group_id},
                ]
            })
        if current_group_role == GroupType.PARTS_STORE.value:
            filters["$and"].append({"creatorGroup": group_id})

    if creatorGroup is not None:
        categories_array = creatorGroup.split(',')
        filters["$and"].append(
            {
                "creatorGroup": {"$in": categories_array}
            }
        )

    if vehicle_model is not None:
        vehicle_models_array = vehicle_model.split(',')
        for model in vehicle_models_array:
            model.strip()
        filters["$and"].append(
            {
                "vehicleInformation.model": {"$in": vehicle_models_array}
            }
        )

    if vehicle_id is not None:
        filters["$and"].append(
            {
                "vehicleId": vehicle_id
            }
        )

    if created_at != None:
        created_at_array = created_at.split(',')

        created_at_dates = list(map(lambda created: datetime.strptime(
            created, "%Y-%m-%d %H:%M:%S.%f"), created_at_array))
        filters["$and"].append(
            {
                "createdAt": {"$in": created_at_dates}
            }
        )

    if search_argument:
        # Sellers also find a request by its buyer's shop name; a buyer's requests are all their own.
        shops = groupRepository.ids_by_name_pattern if current_group_role == GroupType.CAR_SHOP.value else None
        clause = search_terms.match_clause(search_argument, shop_ids_for=shops)
        if clause:
            filters["$and"].append(clause)

    return filters


def search(
    search_argument: str,
    category: str,
    sub_category: str,
    part_type: str,
    group_id: Optional[str] = None,
):
    try:
        filters = __format_search_arguments(
            search_argument, category, sub_category, part_type, group_id=group_id)
        reduced_part_requests = list(
            partRequestRepository.search_reduced(filters))
        __format_reduced_requests(reduced_part_requests)
        return reduced_part_requests
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error finding reduced requests {e}')


def _group_scope_clause(group_id: str) -> Dict[str, Any]:
    gid = str(group_id).strip()
    return {
        "$or": [
            {"creatorGroup": gid},
            {"commissioner_group": gid},
            {"subscribedSellers": gid},
            {"subscribedFollowers": gid},
        ]
    }


def __format_search_arguments(
    search_argument: str,
    category: str,
    sub_category: str,
    part_type: str,
    group_id: Optional[str] = None,
):
    import re

    term = re.escape(search_argument or "")
    and_clauses: List[Dict[str, Any]] = [
        {
            "$or": [
                {
                    "part.tipoParteDescripcion": {
                        "$regex": term,
                        "$options": "i"
                    }
                },
                {
                    "vehicleInformation.maker": {
                        "$regex": term,
                        "$options": "i"
                    }
                },
                {
                    "vehicleInformation.model": {
                        "$regex": term,
                        "$options": "i"
                    }
                },
                {
                    "vehicleInformation.subModel": {
                        "$regex": term,
                        "$options": "i"
                    }
                },
            ]
        }
    ]

    if group_id and str(group_id).strip():
        and_clauses.append(_group_scope_clause(group_id))

    if category != None:
        categories_array = category.split(',')
        and_clauses.append(
            {
                "part.categoria.categoriaDescripcion": {"$in": categories_array}
            }
        )

    if sub_category != None:
        sub_categories_array = [c.strip() for c in sub_category.split(',')]
        and_clauses.append(
            {
                "part.subCategoria.subCategoriaDescripcion": {"$in": sub_categories_array}
            }
        )

    if part_type != None:
        part_types_array = part_type.split(',')
        and_clauses.append(
            {
                "part.tipoParteDescripcion": {"$in": part_types_array}
            }
        )
    return {"$and": and_clauses}


def __format_reduced_requests(part_requests):
    for i, part_request in enumerate(part_requests):
        part_request = _default_fulfillment_type_on_dict(part_request)
        part_request["_id"] = str(part_request["_id"])
        part_request["vehicleInformation"]["_id"] = str(
            part_request["vehicleInformation"]["_id"])
        part_request["createdAt"] = str(part_request["createdAt"])
        part_requests[i] = part_request


def build_filter(prop_name: str, group_id: Optional[str] = None):
    try:
        if not prop_name or not str(prop_name).strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="prop_name es requerido.")
        if group_id and str(group_id).strip():
            from app.config import database
            filter_options = list(
                database.db["PartRequests"].distinct(prop_name, _group_scope_clause(group_id))
            )
        else:
            filter_options = list(
                partRequestRepository.build_filter(propName=prop_name))

        if (len(filter_options) == 0):
            return []

        filter_options = list(map(lambda filter_option: {
                              "label": filter_option, "value": filter_option}, filter_options))

        if (prop_name == "creatorGroup"):
            group_ids = list(
                map(lambda group_id: ObjectId(group_id["value"]), filter_options))
            filter_options = __find_groups_and_format(group_ids)

        if (prop_name == "createdAt"):
            filter_options = list(map(lambda filter_option: {
                "label": filter_option["value"].strftime('%d-%m-%Y'), "value": str(filter_option["value"])}, filter_options))

        return filter_options
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error building filter options {e}')


def __find_groups_and_format(group_ids: List[ObjectId]):
    found_groups = list(groupRepository.find_by_id_list(group_ids))
    return list(map(lambda group: {"label": group["name"], "value": str(group["_id"])}, found_groups))


def __sibling_group_match_filter(group_key: str) -> Dict[str, Any]:
    """
    Marketplace batches group by parent_request_uid; POS/mostrador folio pieces
  group by specific_order_uid (parent_request_uid is often empty).
    """
    return {
        "$or": [
            {"parent_request_uid": group_key},
            {"specific_order_uid": group_key},
        ]
    }


def find_sibling_requests_with_offers(
    request: Request,
    parent_request_uid: str,
    offer_owner_group: str,
    status: Optional[str],
    filters_dict: List[Dict[str, Any]]
):
    from app.config import database

    # Build aggregation pipeline to handle createdAt as both Date and String
    # Step 1: Match sibling batch (marketplace parent_request_uid or POS specific_order_uid)
    match_stage: Dict[str, Any] = __sibling_group_match_filter(parent_request_uid)
    if status != None:
        match_stage["status"] = status

    # Step 2: Convert createdAt to Date for consistent comparison
    pipeline_first = [
        {"$match": match_stage},
        {
            "$addFields": {
                "createdAtDate": {
                    "$cond": {
                        "if": {"$eq": [{"$type": "$createdAt"}, "string"]},
                        "then": {"$dateFromString": {"dateString": "$createdAt"}},
                        "else": "$createdAt"
                    }
                }
            }
        },
        {"$sort": {"createdAtDate": -1}},
        {"$limit": 1}
    ]

    # Get the newest request to calculate time window
    newest_requests = list(database.db["PartRequests"].aggregate(pipeline_first))
    
    if len(newest_requests) == 0:
        return []

    newest_part_request = PartRequest(**newest_requests[0])
    
    # Parse the createdAtDate from aggregation result
    created_at = newest_requests[0].get("createdAtDate")
    if isinstance(created_at, str):
        created_at = date_parser.parse(created_at)
    
    # Normalize to absolute days (start and end of day)
    newest_date_start = created_at.replace(hour=0, minute=0, second=0, microsecond=0)
    newest_date_end = newest_date_start.replace(hour=23, minute=59, second=59, microsecond=999999)
    three_days_before = newest_date_start - timedelta(days=3)

    # Build aggregation pipeline for time window query
    pipeline_time_window = [
        {"$match": match_stage},
        {
            "$addFields": {
                "createdAtDate": {
                    "$cond": {
                        "if": {"$eq": [{"$type": "$createdAt"}, "string"]},
                        "then": {"$dateFromString": {"dateString": "$createdAt"}},
                        "else": "$createdAt"
                    }
                }
            }
        },
        {
            "$match": {
                "createdAtDate": {
                    "$gte": three_days_before,
                    "$lte": newest_date_end
                }
            }
        },
        {"$sort": {"createdAtDate": -1}}
    ]

    sibling_part_requests = list[Any](database.db["PartRequests"].aggregate(pipeline_time_window))

    return __attach_offers_for_viewer(
        request, sibling_part_requests, newest_part_request.creatorGroup, filters_dict, status, offer_owner_group)


def find_vehicle_requests_with_offers(
    request: Request,
    vehicle_id: str,
    creator_group_id: str,
    offer_owner_group: Optional[str],
    status: Optional[str],
    filters_dict: List[Dict[str, Any]],
    limit: int = 50,
):
    from app.config import database

    match_stage = {"vehicleId": vehicle_id, "creatorGroup": creator_group_id}
    if status is not None:
        match_stage["status"] = status

    vehicle_part_requests = list(
        database.db["PartRequests"]
        .find(match_stage)
        .sort("createdAt", pymongo.DESCENDING)
        .limit(limit)
    )

    return __attach_offers_for_viewer(
        request, vehicle_part_requests, creator_group_id, filters_dict, status, offer_owner_group)


def __attach_offers_for_viewer(
    request: Request,
    part_request_data_list: List[Any],
    creator_group_id: str,
    filters_dict: List[Dict[str, Any]],
    status: Optional[str],
    offer_owner_group: Optional[str],
) -> List[dict]:
    """A request's list as the caller may read it, by the same rule as find_by_id. The buyer's store gets the buyer
    view (`offer_owner_group` as asked). Another store the caller belongs to gets only its own offers and entries,
    whatever `offer_owner_group` it asks for. A caller with no store of its own gets the parts without offers or
    entries."""
    logged_in_user, store, is_buyer = _viewer(request, creator_group_id)
    if is_buyer:
        effective_owner_group = (
            None
            if offer_owner_group and str(offer_owner_group).strip() == str(creator_group_id).strip()
            else offer_owner_group
        )
        return __attach_offers_to_part_requests(
            part_request_data_list, creator_group_id, logged_in_user, filters_dict, status,
            offer_owner_group=effective_owner_group, skip_removed=True, is_buyer_view=True)
    if store:
        cc_linked_stores = _cc_linked_stores_for_viewer(store)
        if cc_linked_stores is not None:
            clean_owner_group = str(offer_owner_group).strip() if offer_owner_group else None
            if clean_owner_group and clean_owner_group != str(store):
                if clean_owner_group not in set(cc_linked_stores):
                    raise HTTPException(
                        status_code=403,
                        detail="Tu call center no está vinculado con esta tienda.",
                    )
                target_store_id = clean_owner_group
            else:
                target_store_id = None
            enriched_parts = __attach_offers_to_part_requests(
                part_request_data_list,
                creator_group_id,
                logged_in_user,
                filters_dict,
                status,
                offer_owner_group=target_store_id,
                skip_removed=True,
                callcenter_id=store,
                is_buyer_view=False,
            )
            _attach_cc_subscribed_groups(enriched_parts, store, cc_linked_stores)
            return [__store_view(part, store) for part in enriched_parts]
        return [__store_view(part, store) for part in __attach_offers_to_part_requests(
            part_request_data_list, creator_group_id, logged_in_user, filters_dict, status,
            offer_owner_group=store, skip_removed=True, is_buyer_view=False)]
    return [__store_view({**__unenriched_part(part), "offers": []}, None)
            for part in part_request_data_list if not part.get("removed")]


def __attach_offers_to_part_requests(
    part_request_data_list: List[Any],
    creator_group_id: str,
    logged_in_user: str,
    filters_dict: List[Dict[str, Any]],
    status: Optional[str] = None,
    offer_owner_group: Optional[str] = None,
    skip_removed: bool = False,
    callcenter_id: Optional[str] = None,
    is_buyer_view: Optional[bool] = None,
) -> List[dict]:
    """skip_removed: the buyer's lists leave out parts they removed; a single-part read (find_by_id) keeps them."""
    buyer_view = (
        (not offer_owner_group and not callcenter_id)
        if is_buyer_view is None
        else bool(is_buyer_view)
    )
    part_requests_with_offers = []
    follower_group_ids = set(
        listService.get_followers_not_in_my_lists(logged_in_user, creator_group_id)
    )

    for part_request_data in part_request_data_list:
        removed = part_request_data.get("removed")
        discarded_offers = None
        if removed and callcenter_id:
            if skip_removed:
                continue
        elif removed and not offer_owner_group and skip_removed:
            continue  # the buyer removed it: gone from their own lists
        elif removed and offer_owner_group:
            # A store sees a part the buyer removed only if it had quoted it, with what it lost.
            discarded_offers = __discarded_offers(str(part_request_data.get("_id")), offer_owner_group)
            if not discarded_offers:
                continue

        # A store or call center never gets the buyer's uid: it reads when and what, not who.
        part_request_dict = __serialized_part(
            part_request_data,
            hide_who=bool(offer_owner_group or callcenter_id),
        )
        if discarded_offers is not None:
            part_request_dict["discarded_offers"] = discarded_offers

        offer_filters: Dict[str, Any] = {
            "request_id": part_request_dict.get("_id"),
        }

        if status is not None:
            offer_filters["status"] = status
        elif not offer_owner_group and not callcenter_id:
            # The buyer can't pick an offer the store withdrew (No_Inventory) or an unsent draft (Pending_Changes);
            # unapproved call-center Pending_Approval also stays hidden unless commissioner_group owns the flow.
            hidden_from_buyer = [OfferStatus.no_inventory.value, OfferStatus.pending_changes.value]
            if not _part_request_has_commissioner(part_request_data):
                hidden_from_buyer.append(OfferStatus.pending_approval.value)
            offer_filters["status"] = {"$nin": hidden_from_buyer}

        # A seller asking for their own quoting screen gets only their group's offers, never another seller's.
        if offer_owner_group:
            offer_filters["group_id"] = str(offer_owner_group)

        # A call center gets strictly its own posted offers, never seller-direct or rival call centers' offers.
        if callcenter_id:
            offer_filters["call_center_that_posted_offer._id"] = str(callcenter_id)

        if filters_dict and len(filters_dict) > 0:
            custom_filters = __build_filters_for_sibling_requests(
                filters_dict,
                creator_group_id,
                logged_in_user,
            )
            if offer_owner_group and "group_id" in custom_filters:
                # A store filter only narrows a store's own offers; it never names other stores in.
                allowed = {str(group_id) for group_id in custom_filters.pop("group_id").get("$in", [])}
                if str(offer_owner_group) not in allowed:
                    offer_filters["group_id"] = {"$in": []}
            offer_filters.update(custom_filters)
            if callcenter_id:
                offer_filters["call_center_that_posted_offer._id"] = str(callcenter_id)

        part_request_offers = list[Any](offerRepository.find(offer_filters))

        has_commissioner_part = _part_request_has_commissioner(part_request_data)
        if callcenter_id:
            part_request_offers = [
                o
                for o in part_request_offers
                if _extract_offer_cc_id(o) == str(callcenter_id)
                and (not offer_owner_group or str(o.get("group_id")) == str(offer_owner_group))
            ]
        elif buyer_view:
            filtered_buyer_offers = []
            for o in part_request_offers:
                o_status = _offer_status_value(o)
                is_cc_offer = _offer_posted_via_call_center(o)
                if is_cc_offer and o_status == OfferStatus.rejected.value:
                    continue
                if is_cc_offer and not has_commissioner_part and o_status == OfferStatus.pending_approval.value:
                    continue
                filtered_buyer_offers.append(o)
            part_request_offers = filtered_buyer_offers

        offers = []
        # One read for every store that quoted this part.
        offer_group_ids = list(dict.fromkeys(str(o.get("group_id")) for o in part_request_offers))
        for offer_group_id in offer_group_ids:
            ObjectId(offer_group_id)  # a malformed id raises InvalidId, as the per-offer find_by_id did
        group_docs = {str(doc["_id"]): doc for doc in groupRepository.find_many_by_string_ids(offer_group_ids)} \
            if offer_group_ids else {}
        for offer_data in part_request_offers:
            offer_json = Offer(**offer_data).toJson()
            if not offer_owner_group and not callcenter_id and has_commissioner_part:
                if str(offer_json.get("status")) == OfferStatus.selected.value:
                    offer_json["price"] = offer_json.get("commissioner_price")
                else:
                    offer_json["price"] = None
                    offer_json["commissioner_price"] = None
            if buyer_view:
                offer_json.pop("call_center_that_posted_offer", None)
                offer_json.pop("call_center_user_that_posted_offer", None)
            group_info = group_docs.get(str(offer_json["group_id"]))
            group = GroupSchema(**group_info)
            offer_json["group_info"] = group.toJson()

            offer_json["createdByFollower"] = str(offer_json.get("group_id")) in follower_group_ids
            offer_json["before_change"] = bool(offer_data.get("before_change"))

            offer_json["creatorIsFavoriteAtSomeList"] = __check_if_group_is_favorite(
                group, creator_group_id, logged_in_user)
            offer_json["creatorIsInSomeList"] = (
                not offer_json["creatorIsFavoriteAtSomeList"]
                and __check_if_group_is_in_non_favorite_list(
                    group, creator_group_id, logged_in_user)
            )
            offers.append(offer_json)

        part_request_dict["offers"] = offers
        part_requests_with_offers.append(part_request_dict)

    return part_requests_with_offers


def __with_serialized_at(record: Optional[dict], hide_who: bool = False) -> Optional[dict]:
    """A stored {"at": datetime, ...} record (last_change, removed) as JSON, without `by` when hide_who; None when the
    part has none."""
    if not record:
        return None
    at = record.get("at")
    serialized = {**record, "at": serialize_datetime(at) if isinstance(at, datetime) else at}
    if hide_who:
        serialized.pop("by", None)
    return serialized


def __serialized_part(part_request_data: dict, hide_who: bool) -> dict:
    """A stored part as JSON (dates as text), with its last_change and removed records; `by` left out when hide_who."""
    part_request_dict = PartRequest(**part_request_data).toJson()
    part_request_dict["last_change"] = __with_serialized_at(part_request_data.get("last_change"), hide_who)
    part_request_dict["removed"] = __with_serialized_at(part_request_data.get("removed"), hide_who)
    return part_request_dict


def __unenriched_part(part_request_data: dict) -> dict:
    """A part read without offers, as JSON. A legacy doc the schema can't read still answers: its stored fields as
    JSON, minus the removal claim."""
    try:
        return __serialized_part(part_request_data, hide_who=True)
    except ValidationError:
        logger.warning("Part request %s doesn't fit the schema; answering its stored fields",
                       part_request_data.get("_id"))
        raw = {k: v for k, v in part_request_data.items() if k not in ("removing", "reach_plan")}
        return jsonable_encoder(raw, custom_encoder={datetime: serialize_datetime, ObjectId: str})


def _own_entries(entries: Optional[list], store: Optional[str]) -> Optional[list]:
    """A stored list of per-store entries (group ids, or {"group_id", ...}) keeping only `store`'s: [] without a store.
    None (not stored) stays None: part-request-chat reads "no followers stored" differently from "none"."""
    if entries is None:
        return None

    def group_of(entry):
        return entry.get("group_id") if isinstance(entry, dict) else getattr(entry, "group_id", entry)

    return [entry for entry in entries if store is not None and str(group_of(entry)) == store]


def __store_view(part: dict, store: Optional[str]) -> dict:
    """What a caller outside the buyer's store reads of a part: no `by`, and of the per-store entries only those of
    `store` (its selected store, which it belongs to), so "am I subscribed / capped / was it my cancel" still works.
    No store: none of them."""
    part = __without_who(part)

    def mine(group_id) -> bool:
        return store is not None and str(group_id) == store

    for key in ("subscribedSellers", "subscribedFollowers", "capped_sellers", "nonCompatibleSellers", "commissioner_added_sellers"):
        if key in part:
            part[key] = _own_entries(part[key], store)
    if isinstance(part.get("reach_plan"), dict) and "capped_sellers" in part["reach_plan"]:
        part["reach_plan"] = {**part["reach_plan"],
                              "capped_sellers": _own_entries(part["reach_plan"]["capped_sellers"], store)}
    if "last_cancellation" in part:
        cancellation = part.get("last_cancellation")
        part["last_cancellation"] = cancellation \
            if isinstance(cancellation, dict) and mine(cancellation.get("store_group_id")) else None
    return part


def __without_who(part: dict) -> dict:
    """The part without the buyer's uid in its records (last_change, removed, removing, change_log)."""
    part = dict(part)
    for key in ("last_change", "removed", "removing"):
        if part.get(key):
            part[key] = __with_serialized_at(part[key], hide_who=True)
    if part.get("change_log"):
        part["change_log"] = [__with_serialized_at(entry, hide_who=True) for entry in part["change_log"]]
    return part


def __discarded_offers(part_request_id: str, group_id: str) -> List[dict]:
    """This store's offers archived when the buyer removed the part, as [{"price", "count"}] by price."""
    counts: Dict[Optional[float], int] = {}
    for offer in offerArchiveRepository.find(
            {"request_id": part_request_id, "discard.reason": PART_REMOVED_REASON, "group_id": group_id}):
        price = offer.get("price")
        price = float(price) if price is not None else None
        counts[price] = counts.get(price, 0) + 1
    return [{"price": price, "count": count} for price, count in counts.items()]


def __build_filters_for_sibling_requests(
    filters_dict: List[Dict[str, Any]], 
    creator_group_id: str, 
    logged_in_user: str
) -> Dict[str, Any]:

    # Collect all group IDs from all applicable filters
    all_group_ids = []

    for filter_item in filters_dict:
        filter_type = filter_item.get("type")
        filter_values = filter_item.get("values", [])
        
        if filter_type == "followers_custom":
            all_group_ids.extend(filter_values)

        elif filter_type == "connected_custom":
            all_group_ids.extend(filter_values)

        elif filter_type == "favorites":
            if filter_values and filter_values[0] == "true":
                all_group_ids.extend(
                    listService.get_groups_in_user_lists(
                        logged_in_user,
                        creator_group_id,
                        favorites_only=True,
                    )
                )

        elif filter_type == "connected":
            if filter_values and filter_values[0] == "true":
                all_group_ids.extend(
                    listService.get_groups_in_user_lists(
                        logged_in_user,
                        creator_group_id,
                        favorites_only=False,
                    )
                )

        elif filter_type == "followers":
            if filter_values and filter_values[0] == "true":
                all_group_ids.extend(
                    listService.get_followers_not_in_my_lists(
                        logged_in_user,
                        creator_group_id,
                    )
                )
    
    # Remove duplicates in case same group appears in multiple filter types
    unique_group_ids = list(set(str(group_id) for group_id in all_group_ids if group_id))

    scoped_filter_types = {
        "favorites",
        "connected",
        "followers",
        "followers_custom",
        "connected_custom",
    }
    has_scoped_filter = any(
        filter_item.get("type") in scoped_filter_types for filter_item in filters_dict
    )

    # If we have group IDs to filter by, return the MongoDB $in filter
    if len(unique_group_ids) > 0:
        return {
            "group_id": {"$in": unique_group_ids}
        }

    if has_scoped_filter:
        return {
            "group_id": {"$in": []}
        }

    # No applicable filters, return empty dict (no additional filtering)
    return {}


def __check_if_group_is_favorite(
    group: GroupSchema,
    creator_group_id: str,
    logged_in_user: str,
) -> bool:
    favorite_lists = list(listRepository.find({
        "is_favorite": True,
        "groups": group.id,
        "group_id": creator_group_id,
        "user_uid": logged_in_user,
    }))

    return len(favorite_lists) > 0


def __check_if_group_is_in_non_favorite_list(
    group: GroupSchema,
    creator_group_id: str,
    logged_in_user: str,
) -> bool:
    non_favorite_lists = list(listRepository.find({
        "is_favorite": False,
        "groups": group.id,
        "group_id": creator_group_id,
        "user_uid": logged_in_user,
    }))

    return len(non_favorite_lists) > 0


# The fields a buyer can change on a sent part, in the order they are recorded and said.
CHANGE_FIELDS = ("amount", "unitOfMeasure", "position", "comments")

EDIT_GONE = "Esta pieza ya no existe."
EDIT_NOT_CREATOR = "Solo quien creó la solicitud puede cambiar piezas."
EDIT_ORDERED = "Ya pediste esta pieza. Para cambiarla, cancela el pedido primero."
# The sheet's defaults are not changes: these all mean "no position" / the default unit. Positions are compared
# against this set without accents, like the client's `isNotApplicable`.
_NO_POSITION = {"", "no aplica", "selecciona posicion"}
_DEFAULT_UNIT = {"", "pieza"}


def _without_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


def _comparable(field: str, value: Any) -> Any:
    if field == "amount":
        if value is None:
            return 1  # a part saved without an amount is one piece
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    text = str(value if value is not None else "").strip()
    if field == "comments":
        return text
    folded = text.casefold()
    if field == "position":
        return "" if _without_accents(folded) in _NO_POSITION else folded
    return "" if folded in _DEFAULT_UNIT else folded


def _edited_part(before_part: dict, edit: PartRequestEdit) -> dict:
    """The part as the edit leaves it: comment and amount are always written; a None position or unit keeps its value."""
    part = {**(before_part or {}), "comments": edit.comment, "amount": edit.amount}
    if edit.position is not None:
        part["position"] = edit.position
    if edit.unitOfMeasure is not None:
        part["unitOfMeasure"] = edit.unitOfMeasure
    return part


def changed_fields(before_part: dict, edit: PartRequestEdit) -> List[dict]:
    """What the edit changes on the part, as {"field", "before", "after"}; [] when nothing changes.
    Notes are trimmed ("" equals None), amounts are ints, and the sheet's defaults (no position, "Pieza") are not
    changes. The client's `partChanges` mirrors these rules."""
    before_part = before_part or {}
    after_part = _edited_part(before_part, edit)
    return [
        {"field": field, "before": before_part.get(field), "after": after_part.get(field)}
        for field in CHANGE_FIELDS
        if _comparable(field, before_part.get(field)) != _comparable(field, after_part.get(field))
    ]


def _flag_and_notify_change(part_request: dict, change: dict) -> None:
    """The part is already saved; flag the offers made before the change and tell, once per user, only the stores
    that quoted it. A failure here is logged and never fails the edit."""
    request_id = str(part_request.get("_id"))
    try:
        group_ids = list(dict.fromkeys(
            str(offer["group_id"]) for offer in offerRepository.find(
                offerRepository.live_offers_filter(request_id), {"group_id": 1})
            if offer.get("group_id")))
        if not group_ids:
            return
        offerRepository.flag_before_change(request_id, change["at"])
    except Exception:
        logger.exception("Could not flag the offers of changed part %s", request_id)
        return
    try:
        store_name = (groupRepository.find_by_id(str(part_request.get("creatorGroup") or "")) or {}).get("name") \
            or "Comprador"
        part_name = (part_request.get("part") or {}).get("tipoParteDescripcion") or "pieza"
        navigate_to_url = seller_offer_creator_path(request_id)
        fields = [item["field"] for item in change["fields"]]
        vehicle = vehicle_label(part_request.get("vehicleInformation"))
        send_notifications_batch([
            create_part_changed_notification(
                store_name=store_name,
                part_name=part_name,
                owner=str(user_id),
                owner_group=str(group.get("_id") or ""),
                navigate_to_url=navigate_to_url,
                meta_data={"requestId": request_id},
                fields=fields,
                vehicle=vehicle,
            )
            for group in groupService.find_users_by_groups_ids_v2(group_ids)
            for user_id in group.get("users") or []
        ])
    except Exception:
        logger.exception("Could not notify stores about changed part %s", request_id)


def _user_in_group(uid: Optional[str], group_id: Optional[str]) -> bool:
    return authz.is_member(uid, group_id)


def _checked_edits(part_request_data: List[PartRequestEdit], by: Optional[str], group_id: Optional[str]) -> List[tuple]:
    """Every item checked before anything is written: (edit, stored doc) for each part to save. The part must exist,
    belong to the store the caller acts for (and the caller to it), and not change once ordered. A part the buyer
    removed is left out: an edit (a stale list, a retry) never rewrites it or reaches stores."""
    checked = []
    for part_request_edit in part_request_data:
        if not part_request_edit.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Each edit item must include id")
        found = list(partRequestRepository.find_by_id(part_request_edit.id)) \
            if ObjectId.is_valid(part_request_edit.id) else []
        if not found:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=EDIT_GONE)
        doc = found[0]
        if not group_id or str(doc.get("creatorGroup") or "") != group_id or not _user_in_group(by, group_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=EDIT_NOT_CREATOR)
        if doc.get("removed"):
            continue
        if changed_fields(PartRequest(**doc).part, part_request_edit) \
                and partRemovalService.has_live_order(part_request_edit.id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=EDIT_ORDERED)
        checked.append((part_request_edit, doc))
    return checked


def edit_part_request(part_request_data: List[PartRequestEdit], by: Optional[str], group_id: Optional[str]):
    """`by` is the caller and `group_id` the store they act for (where the grant was checked)."""
    reserved: List[tuple] = []  # (group, day, request_id) of slots this call reserved
    try:
        edited_ids = []
        now = _now()
        planned: List[dict] = []
        checked = _checked_edits(part_request_data, by, group_id)
        # Phase 1: decide every doc's reach; nothing is written yet.
        for part_request_edit, stored_doc in checked:
            current_part_request = PartRequest(**stored_doc)
            merged = current_part_request.model_copy(deep=True)

            if part_request_edit.fulfillment_type is not None:
                merged.fulfillment_type = part_request_edit.fulfillment_type
            if part_request_edit.delivery_address is not None:
                merged.delivery_address = part_request_edit.delivery_address
            if part_request_edit.delivery_contact is not None:
                merged.delivery_contact = part_request_edit.delivery_contact

            if merged.fulfillment_type == FulfillmentType.pickup:
                merged.delivery_address = None
                merged.delivery_contact = None

            try:
                validate_delivery_fulfillment(
                    merged.fulfillment_type,
                    merged.delivery_address,
                    merged.delivery_contact,
                )
            except ValueError as e:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

            subs = list(current_part_request.subscribedSellers or [])
            previous_subs = set(subs)
            if part_request_edit.subscribedSellers is not None:
                subs = list(set(subs + part_request_edit.subscribedSellers))

            subs = expand_subscribed_sellers_with_accepted_comisionados(
                subs,
                merged.creatorGroup,
            )

            new_seller_group_ids = sorted(set(subs) - previous_subs)

            vehicle_maker = _vehicle_maker_from_information(
                current_part_request.vehicleInformation
            )
            subs, non_compatible_sellers = (
                __resolve_subscribed_and_non_compatible(
                    subs,
                    vehicle_maker,
                    current_part_request.part,
                )
            )

            reach_doc = current_part_request.reach
            if merged.origin == "mostrador":
                decision = None
            else:
                followers = current_part_request.subscribedFollowers
                new_audience = sellerReachService.audience(subs, followers)
                # Stored subs are already post-expansion, so they are a comparable baseline when sellers
                # change; with no seller change nothing was added by the buyer, so there is no growth.
                previous_audience = (
                    new_audience if part_request_edit.subscribedSellers is None
                    else sellerReachService.audience(list(previous_subs), followers)
                )
                current_tier = (reach_doc or {}).get("tier")
                if reach_doc is None:
                    limits = sellerReachService.limits_for(merged.creatorGroup)
                    if previous_audience >= limits.wide_threshold:
                        current_tier = "wide"  # legacy doc already wide: never limited
                decision = sellerReachService.decide(
                    merged.creatorGroup,
                    part_request_edit.id,
                    new_audience,
                    previous_audience,
                    current_tier,
                    now,
                )
                if decision["tier"] == "wide" and current_tier != "wide":
                    reserved.append((merged.creatorGroup, decision["day"], part_request_edit.id))

            fields = changed_fields(current_part_request.part, part_request_edit)
            part_request_json = {
                "part": _edited_part(current_part_request.part, part_request_edit),
                "subscribedSellers": subs,
                "nonCompatibleSellers": non_compatible_sellers,
                "fulfillment_type": merged.fulfillment_type.value,
                "delivery_address": merged.delivery_address.model_dump()
                if merged.delivery_address is not None else None,
                "delivery_contact": merged.delivery_contact.model_dump()
                if merged.delivery_contact is not None else None,
                "updatedAt": datetime.now(ZoneInfo('UTC')),
            }
            if decision is not None:
                part_request_json["reach"] = decision
            if new_seller_group_ids:
                # The monitor's 30-minute wait before widening again restarts from here.
                part_request_json["last_widened_at"] = now
            change = {"at": now, "by": by, "fields": fields} if fields else None
            if change:
                part_request_json["last_change"] = change

            planned.append({
                "edit": part_request_edit,
                "json": part_request_json,
                "merged": merged,
                "new_seller_group_ids": new_seller_group_ids,
                "change": change,
            })

        # Phase 2: every doc passed; write. A doc's slot is kept once its write succeeds.
        for item in planned:
            part_request_edit = item["edit"]
            merged = item["merged"]
            new_seller_group_ids = item["new_seller_group_ids"]
            change = item["change"]
            edited_part_request = partRequestRepository.edit_part_request(
                part_request_edit.id, item["json"], **({"push": {"change_log": change}} if change else {}))
            edited_ids.append(str(edited_part_request["_id"]))
            written_reach = item["json"].get("reach") or {}
            slot = (merged.creatorGroup, written_reach.get("day"), part_request_edit.id)
            if slot in reserved:
                reserved.remove(slot)

            if change:
                # Before the new-seller fanout, which is not wrapped: its failure must not skip the flags.
                _flag_and_notify_change(edited_part_request, change)

            if new_seller_group_ids:
                from app.services import notification_fanout

                creator_group_doc = groupRepository.find_by_id(merged.creatorGroup)
                creator_name = (creator_group_doc or {}).get("name") or ""
                formatted = __format_part_request(edited_part_request)
                notification_fanout.fanout_part_request_to_new_sellers(
                    part_request=formatted,
                    creator_group_name=creator_name,
                    new_seller_group_ids=new_seller_group_ids,
                )

        return edited_ids
    except Exception as e:
        for group_id, day, request_id in reserved:
            try:
                sellerReachService.release(group_id, day, request_id)
            except Exception as release_error:
                print(f"Seller reach: failed to release slot {request_id} ({day}): {release_error}")
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(
            status_code=500, detail=f'Error while editing part request {e}')


def join_seller_to_part_request(parent_request_id: str | None, new_seller_group_id: str | None):
    reserved: List[tuple] = []  # (group, day, request_id) of slots this call reserved
    try:
        if parent_request_id is None or new_seller_group_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="The request is missing information")

        # A part the buyer removed takes no new sellers (nor a reach slot).
        part_requests_documents = list(partRequestRepository.find(
            {"specific_order_uid": parent_request_id, "removed": {"$exists": False}}, None))

        part_requests: List[PartRequest] = []
        if len(part_requests_documents) > 0:
            for part_request_data in part_requests_documents:
                part_requests.append(PartRequest(**part_request_data))
        else:
            raise HTTPException(status_code=status.HTTP_204_NO_CONTENT,
                                detail="The requested part request is not found")

        for part_request in part_requests:
            if part_request.status != PartRequestStatus.CREATED:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                    detail="The part request status does not allow this operation")
            if str(new_seller_group_id).strip() == str(part_request.creatorGroup or "").strip():
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                    detail="No puedes unirte como proveedor a tu propia solicitud.")

        pending = [p for p in part_requests if new_seller_group_id not in (p.subscribedSellers or [])]
        if not pending:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="The current seller already belongs to the request")

        now = _now()
        planned: List[tuple] = []  # (part_request, decision)
        full_ids: List[str] = []
        # Phase 1: decide every part the seller is not in yet; a refusal only skips that part.
        for part_request in pending:
            subs = list(part_request.subscribedSellers or [])
            followers = part_request.subscribedFollowers
            expanded_join = expand_subscribed_sellers_with_accepted_comisionados(
                [new_seller_group_id],
                creator_group_id=part_request.creatorGroup,
            )
            candidate_sellers = list(dict.fromkeys([*subs, *expanded_join]))
            decision = None
            if part_request.origin != "mostrador":
                previous_audience = sellerReachService.audience(subs, followers)
                current_tier = (part_request.reach or {}).get("tier")
                if part_request.reach is None:
                    limits = sellerReachService.limits_for(part_request.creatorGroup)
                    if previous_audience >= limits.wide_threshold:
                        current_tier = "wide"  # legacy doc already wide: never limited
                try:
                    decision = sellerReachService.decide(
                        part_request.creatorGroup,
                        part_request.id,
                        sellerReachService.audience(candidate_sellers, followers),
                        previous_audience,
                        current_tier,
                        now,
                    )
                except sellerReachService.SellerReachError:
                    full_ids.append(part_request.id)
                    sellerReachService.repo.write_event(
                        "join_skipped", part_request.creatorGroup, request_id=part_request.id,
                        day=sellerReachService.local_day(now), seller_group_id=new_seller_group_id)
                    continue
                if decision["tier"] == "wide" and current_tier != "wide":
                    reserved.append((part_request.creatorGroup, decision["day"], part_request.id))
            planned.append((part_request, decision, candidate_sellers))

        if not planned:
            raise sellerReachService.SellerReachError(
                "request_full",
                "Esta solicitud ya está llena.",
                {"full_ids": full_ids, "renews_at": sellerReachService.renews_at(now).isoformat()},
            )

        # Phase 2: write. A slot leaves `reserved` only once its doc is written.
        edited_part_request_ids: List[str] = []
        for part_request, decision, candidate_sellers in planned:
            part_request.subscribedSellers = candidate_sellers
            # Only what joining changes. Writing toJson() back stored createdAt/updatedAt as ISO text.
            edit_payload = {"subscribedSellers": part_request.subscribedSellers, "updatedAt": now}
            if decision is not None:
                edit_payload["reach"] = decision
            edited_part_request = partRequestRepository.edit_part_request(
                part_request.id, edit_payload)
            edited_part_request_ids.append(str(edited_part_request["_id"]))
            slot = (part_request.creatorGroup, (decision or {}).get("day"), part_request.id)
            if slot in reserved:
                reserved.remove(slot)

        return {"joined_ids": edited_part_request_ids, "full_ids": full_ids}
    except HTTPException as e:
        for group_id, day, request_id in reserved:
            try:
                sellerReachService.release(group_id, day, request_id)
            except Exception as release_error:
                print(f"Seller reach: failed to release slot {request_id} ({day}): {release_error}")
        if isinstance(e, sellerReachService.SellerReachError):
            raise
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except Exception:
        for group_id, day, request_id in reserved:
            try:
                sellerReachService.release(group_id, day, request_id)
            except Exception as release_error:
                print(f"Seller reach: failed to release slot {request_id} ({day}): {release_error}")
        raise


TURN_DAYS_WINDOW = 60
DEFAULT_SELLER_TZ = "America/Mexico_City"


def _seller_zone(tz: Optional[str]) -> str:
    """`tz` when it names a known IANA zone, else the default."""
    if not tz:
        return DEFAULT_SELLER_TZ
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        return DEFAULT_SELLER_TZ
    return tz


def answered_request_ids(seller_group_id: str, request_ids) -> set:
    """Parts this seller answered: an offer in any status, or a discard in the cotizador."""
    ids = [str(rid) for rid in request_ids]  # Offers store request_id as text; part _ids arrive as ObjectIds
    offered = offerRepository.distinct_request_ids_for_group(seller_group_id, ids)
    discarded = requestStatusByGroupRepository.distinct_request_ids_for_group(seller_group_id, ids)
    return {str(rid) for rid in [*offered, *discarded]}


def find_open_turn_days(seller_group_id: str, tz: Optional[str], now: datetime) -> List[dict]:
    """Days (seller's local calendar, last 60 incl. today) with open turns, newest first.

    `to_quote` counts the day's batches with at least one part of that day still unanswered.
    """
    zone = _seller_zone(tz)
    local_today = now.astimezone(ZoneInfo(zone)).replace(hour=0, minute=0, second=0, microsecond=0)
    since = (local_today - timedelta(days=TURN_DAYS_WINDOW - 1)).astimezone(ZoneInfo("UTC"))

    rows = partRequestRepository.open_turn_days(seller_group_id, since, zone)
    answered = answered_request_ids(seller_group_id, [pid for row in rows for pid in row["part_ids"]])

    days: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        day = days.setdefault(row["day"], {"day": row["day"], "turns": 0, "to_quote": 0})
        day["turns"] += 1
        if any(str(pid) not in answered for pid in row["part_ids"]):
            day["to_quote"] += 1
    return sorted(days.values(), key=lambda d: d["day"], reverse=True)


def find_grouped_by_parent_request_uid(
    creator_group_id: Optional[str],
    seller_group_id: Optional[str],
    status: Optional[str],
    specific_order_uid: Optional[str] = None,
    created_from: Optional[datetime] = None,
    created_to: Optional[datetime] = None,
):
    """Turns for the cotizador: each batch with its buyer, car, arrival and how many parts this seller answered."""
    from app.utils.datetime_utils import serialize_datetime

    try:
        status_enum = PartRequestStatus(status) if status else None

        results = list(partRequestRepository.find_grouped_by_parent_request_uid(
            creator_group_id,
            seller_group_id,
            status_enum,
            specific_order_uid,
            created_from=created_from,
            created_to=created_to,
        ))

        quoted_ids: set = set()
        if seller_group_id:
            all_ids = [pr["_id"] for group in results for pr in group.get("part_requests") or []]
            quoted_ids = answered_request_ids(seller_group_id, all_ids)

        buyer_names: Dict[str, str] = {}
        for group_result in results:
            part_requests = group_result.get("part_requests") or []
            base_request = part_requests[0]
            buyer_id = str(base_request.get("creatorGroup") or "")
            if buyer_id not in buyer_names:
                buyer_names[buyer_id] = ((groupRepository.find_by_id(buyer_id) if buyer_id else None) or {}).get("name") or ""

            vehicle = base_request.get("vehicleInformation") or {}
            car = " ".join(str(vehicle.get(key)) for key in ("maker", "model", "year") if vehicle.get(key))

            group_result["creator_group_id"] = buyer_id
            group_result["creator_group"] = buyer_names[buyer_id]
            group_result["car_data"] = car
            group_result["created_at"] = serialize_datetime(group_result.pop("first_created", None) or base_request.get("createdAt"))
            group_result["part_count"] = len(part_requests)
            group_result["quoted_count"] = sum(1 for pr in part_requests if str(pr.get("_id")) in quoted_ids)
            group_result["part_requests"] = [PartRequest(**pr).toJson() for pr in part_requests]

        return results
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while finding part requests grouped by parent_request_uid: {e}')


FIRST_REMINDER_AFTER = timedelta(minutes=15)
REMINDER_AFTER = timedelta(hours=1)
WIDEN_AFTER = timedelta(minutes=30)


def _created_at_utc(value) -> Optional[datetime]:
    """A part request's createdAt (datetime or ISO string; naive means UTC)."""
    if value is None:
        return None
    try:
        created = value if isinstance(value, datetime) else date_parser.parse(str(value))
    except (ValueError, OverflowError):
        return None
    return created if created.tzinfo else created.replace(tzinfo=ZoneInfo("UTC"))


def check_widen_cooldown(part_request_data: Dict[str, Any], now: Optional[datetime] = None) -> None:
    """Enforce the shared 30-minute widen wait (`max(createdAt, last_widened_at)`)."""
    current = now or datetime.now(ZoneInfo("UTC"))
    created = _created_at_utc(part_request_data.get("createdAt"))
    last_widened = _created_at_utc(part_request_data.get("last_widened_at"))
    anchor = max([t for t in (created, last_widened) if t is not None], default=None)
    if anchor is None:
        return
    elapsed = current - anchor
    if elapsed < WIDEN_AFTER:
        remaining = WIDEN_AFTER - elapsed
        remaining_seconds = max(1, int(remaining.total_seconds()))
        remaining_minutes = max(1, (remaining_seconds + 59) // 60)
        available_at = (anchor + WIDEN_AFTER).isoformat()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "widen_cooldown",
                "remaining_seconds": remaining_seconds,
                "available_at": available_at,
                "message": f"Podrás sumar tiendas de tu red en {remaining_minutes} min.",
            },
        )


def send_seller_reminder(
    part_request_id: str,
    pending_group_ids: List[str],
    store_name: str,
    caller_group_id: Optional[str] = None,
) -> int:
    from app.services import notification_fanout

    part_request_data = partRequestRepository.find_one_by_id(part_request_id)
    if not part_request_data:
        raise HTTPException(status_code=404, detail="Part request not found")

    resolved_store_name = store_name
    if caller_group_id is not None:
        creator_group = str(part_request_data.get("creatorGroup") or "")
        commissioner_group = str(part_request_data.get("commissioner_group") or "")
        allowed_groups = {g for g in (creator_group, commissioner_group) if g}
        if str(caller_group_id) not in allowed_groups:
            raise HTTPException(
                status_code=403,
                detail="Solo el comprador o su comisionista pueden enviar recordatorios en esta solicitud.",
            )
        req_status = part_request_data.get("status")
        req_status_val = req_status.value if hasattr(req_status, "value") else str(req_status or "")
        if (
            part_request_data.get("isActive") is False
            or part_request_data.get("removed")
            or (req_status_val and req_status_val != PartRequestStatus.CREATED.value)
        ):
            raise HTTPException(
                status_code=409,
                detail="Ya no se pueden enviar recordatorios en esta pieza.",
            )
        subscribed = {
            str(g)
            for g in (part_request_data.get("subscribedSellers") or [])
            + (part_request_data.get("subscribedFollowers") or [])
            + (part_request_data.get("commissioner_added_sellers") or [])
            if g
        }
        cleaned_pending = [str(g).strip() for g in pending_group_ids if g and str(g).strip()]
        if not cleaned_pending:
            return 0
        unauthorized_targets = [g for g in cleaned_pending if g not in subscribed]
        if unauthorized_targets:
            raise HTTPException(
                status_code=403,
                detail="Solo puedes enviar recordatorios a tiendas invitadas en esta solicitud.",
            )
        pending_group_ids = cleaned_pending

        resolved_store_name = ""
        if creator_group:
            creator_group_doc = groupRepository.find_by_id(creator_group)
            if isinstance(creator_group_doc, dict):
                resolved_store_name = str(creator_group_doc.get("name") or "").strip()
        if not resolved_store_name:
            resolved_store_name = "Una tienda"

    # Stores get 15 minutes to answer a new request and an hour after each reminder before the buyer or commissioner
    # can nudge them (the monitor shows the wait).
    now = datetime.now(ZoneInfo("UTC"))
    created = _created_at_utc(part_request_data.get("createdAt"))
    if created and now - created < FIRST_REMINDER_AFTER:
        raise HTTPException(status_code=409, detail="Podrás enviar un recordatorio 15 minutos después de crear la solicitud.")
    last_reminder = _created_at_utc(part_request_data.get("last_reminder_at"))
    if last_reminder and now - last_reminder < REMINDER_AFTER:
        raise HTTPException(status_code=409, detail="Podrás enviar otro recordatorio una hora después del anterior.")

    formatted = __format_part_request(part_request_data)
    sent = notification_fanout.fanout_part_request_reminder(
        part_request=formatted,
        pending_group_ids=pending_group_ids,
        store_name=resolved_store_name,
    )
    partRequestRepository.edit_part_request(part_request_id, {"last_reminder_at": now})
    return sent


def close_part_request(part_request_id: str, uid: str, group_id: str) -> Dict[str, Any]:
    """The buyer closes a request. A reopened one (a store canceled) had a pending 'choose' decision: settle it.
    `group_id` is the store the caller acts for (where the grant was checked); the request must be that store's."""
    doc = partRequestRepository.find_one_by_id(part_request_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Part request not found")
    if str(doc.get("creatorGroup") or "") != group_id or not _user_in_group(uid, group_id):
        raise HTTPException(status_code=403, detail="Solo quien creó la solicitud puede cerrarla.")
    close_request_side_effects(part_request_id)
    return {"_id": part_request_id, "isActive": False}


def close_request_side_effects(part_request_id: str) -> None:
    """Close a request and settle what hung on it. No auth check: the caller has already proven the right to close."""
    from app.services import NotificationService

    partRequestRepository.edit_part_request(
        part_request_id,
        {"isActive": False, "last_cancellation": None, "updatedAt": datetime.now(ZoneInfo("UTC"))},
    )
    try:
        NotificationService.resolve_decisions(f"request:{part_request_id}:choose")
        NotificationService.resolve_decisions_prefix(f"request:{part_request_id}:quote:")
        from app.repositories import OrderRepository
        OrderRepository.clear_request_cancellation(part_request_id, closed=True)
    except Exception:
        pass
