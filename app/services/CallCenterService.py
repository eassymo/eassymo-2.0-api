from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException, status
from pymongo.errors import PyMongoError

from app.repositories import (
    CallCenterConnectionRepository,
    CallCenterManagementListRepository,
    CallCenterRequestStatusRepository,
    GroupRepository,
    OfferRepository,
    PartRequestRepository,
    UserRepository,
)
from app.schemas.Groups import GroupSchema
from app.schemas.PartRequest import PartRequest, PartRequestStatus


def _parse_timestamp(value: Any) -> float:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, str) and value.strip():
        try:
            iso = value.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _offer_sort_key(offer: Dict[str, Any], index: int) -> tuple:
    ts = _parse_timestamp(offer.get("updatedAt")) or _parse_timestamp(offer.get("createdAt"))
    if not ts:
        oid = offer.get("_id")
        if isinstance(oid, ObjectId):
            ts = oid.generation_time.timestamp()
        elif isinstance(oid, str) and ObjectId.is_valid(oid):
            ts = ObjectId(oid).generation_time.timestamp()
    return (ts, index)


def _offer_status_str(offer: Dict[str, Any]) -> Optional[str]:
    raw_status = offer.get("status")
    if raw_status is None:
        return None
    return raw_status.value if hasattr(raw_status, "value") else str(raw_status)


def _extract_offer_cc_id(offer: Dict[str, Any]) -> Optional[str]:
    cc = offer.get("call_center_that_posted_offer")
    if cc is None:
        return None
    if isinstance(cc, dict):
        val = cc.get("_id") or cc.get("id")
        return str(val).strip() if val is not None and str(val).strip() else None
    if isinstance(cc, (str, ObjectId)):
        s = str(cc).strip()
        return s if s else None
    val = getattr(cc, "id", None) or getattr(cc, "_id", None)
    return str(val).strip() if val is not None and str(val).strip() else None


def _build_offer_summary(group_offers: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not group_offers:
        return {
            "count": 0,
            "latest_status": None,
            "latest_brand": None,
            "latest_price": None,
        }

    rejected_offers = [
        offer for offer in group_offers if _offer_status_str(offer) == "Rejected"
    ]
    active_offers = [
        offer for offer in group_offers if _offer_status_str(offer) != "Rejected"
    ]

    if active_offers:
        _, latest = max(
            enumerate(active_offers),
            key=lambda item: _offer_sort_key(item[1], item[0]),
        )
        latest_status = _offer_status_str(latest)
        raw_brand = latest.get("brand")
        latest_brand = str(raw_brand) if raw_brand is not None else None
        raw_price = latest.get("price")
        latest_price = (
            float(raw_price)
            if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool)
            else None
        )
        summary: Dict[str, Any] = {
            "count": len(active_offers),
            "latest_status": latest_status,
            "latest_brand": latest_brand,
            "latest_price": latest_price,
        }
        if rejected_offers:
            summary["rejected_count"] = len(rejected_offers)
        return summary

    # Only rejected offers exist: keep active count=0 and surface "Rejected" so CC sees "No aprobada"
    _, latest_rejected = max(
        enumerate(rejected_offers),
        key=lambda item: _offer_sort_key(item[1], item[0]),
    )
    raw_brand = latest_rejected.get("brand")
    latest_brand = str(raw_brand) if raw_brand is not None else None
    raw_price = latest_rejected.get("price")
    latest_price = (
        float(raw_price)
        if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool)
        else None
    )
    return {
        "count": 0,
        "latest_status": "Rejected",
        "latest_brand": latest_brand,
        "latest_price": latest_price,
        "rejected_count": len(rejected_offers),
    }


def find(callcenter_id: str, filters: Dict[str, Any]) -> Dict[str, Any]:
    try:
        query_filters: Dict[str, Any] = dict(filters or {})

        # Get active groups linked to the callcenter
        groups_linked_to_callcenter = CallCenterConnectionRepository.find_many(
            {"callcenter_id": callcenter_id}
        )
        connected_group_ids = list(
            dict.fromkeys(
                str(group.group_id)
                for group in groups_linked_to_callcenter
                if getattr(group, "group_id", None)
            )
        )
        connected_set = set(connected_group_ids)

        effective_group_ids = list(connected_group_ids)
        if "managementListIds" in query_filters:
            list_ids = query_filters.pop("managementListIds")
            list_group_ids = _get_group_ids_from_management_lists(
                list_ids, callcenter_id=callcenter_id
            )
            effective_group_ids = [
                gid for gid in dict.fromkeys(list_group_ids) if gid in connected_set
            ]

        if not effective_group_ids:
            return {
                "part_requests": [],
                "filter_data": {"units": [], "statuses": [], "positions": []},
            }

        effective_set = set(effective_group_ids)
        query_filters["subscribedSellers"] = {"$in": effective_group_ids}

        if "search_term" in query_filters:
            raw_term = str(query_filters.pop("search_term") or "").strip()
            if raw_term:
                search_pattern = {"$regex": re.escape(raw_term), "$options": "i"}
                or_clauses: List[Dict[str, Any]] = [
                    {"part.tipoParteDescripcion": search_pattern},
                    {"vehicleInformation.model": search_pattern},
                    {"vehicleInformation.maker": search_pattern},
                    {"vehicleInformation.year": search_pattern},
                    {"vehicleInformation.engine": search_pattern},
                ]

                groups_matching = list(
                    GroupRepository.find(
                        {
                            "$or": [
                                {"name": search_pattern},
                                {"address": search_pattern},
                            ]
                        },
                        {"_id": 1},
                    )
                )

                if groups_matching:
                    matching_group_ids = [str(group["_id"]) for group in groups_matching]
                    or_clauses.append({"creatorGroup": {"$in": matching_group_ids}})
                    matching_effective_sellers = [
                        gid for gid in matching_group_ids if gid in effective_set
                    ]
                    if matching_effective_sellers:
                        or_clauses.append(
                            {"subscribedSellers": {"$in": matching_effective_sellers}}
                        )

                query_filters["$or"] = or_clauses

        if "positions" in query_filters:
            query_filters["part.position"] = {"$in": query_filters.pop("positions")}

        if "unitsOfMeasure" in query_filters:
            query_filters["part.unitOfMeasure"] = {"$in": query_filters.pop("unitsOfMeasure")}

        if "statuses" in query_filters:
            query_filters["status"] = {"$in": query_filters.pop("statuses")}

        filters_for_part_requests = build_callcenter_requests_filters(
            callcenter_id, query_filters
        )

        # Get part requests and convert directly to the final format
        part_requests_data = list(PartRequestRepository.find_for_call_center(query_filters))

        all_request_ids = [str(pr.get("_id")) for pr in part_requests_data]
        all_needed_group_ids = list(
            dict.fromkeys(
                str(seller)
                for pr in part_requests_data
                for seller in (pr.get("subscribedSellers") or [])
                if str(seller) in effective_set
            )
        )

        # Batch group lookups once outside the loop (eliminates N+1)
        groups_by_id: Dict[str, Dict[str, Any]] = {}
        if all_needed_group_ids:
            valid_group_oids = [
                ObjectId(gid) for gid in all_needed_group_ids if ObjectId.is_valid(gid)
            ]
            if valid_group_oids:
                for group_doc in GroupRepository.find({"_id": {"$in": valid_group_oids}}):
                    groups_by_id[str(group_doc.get("_id"))] = group_doc

        all_offers = (
            list(
                OfferRepository.find(
                    {
                        "request_id": {"$in": all_request_ids},
                        "call_center_that_posted_offer._id": str(callcenter_id),
                        "group_id": {"$in": all_needed_group_ids},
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
            if all_request_ids and all_needed_group_ids
            else []
        )

        # Group offers by request_id with defensive fail-closed in-memory CC ownership check
        offers_by_request: Dict[str, List[Dict[str, Any]]] = {}
        for offer in all_offers:
            if _extract_offer_cc_id(offer) != str(callcenter_id):
                continue
            request_id = str(offer.get("request_id"))
            offers_by_request.setdefault(request_id, []).append(offer)

        # Batch-fetch isolated call-center request statuses once (0 N+1s)
        cc_statuses = (
            CallCenterRequestStatusRepository.find_many(
                {
                    "callcenter_id": str(callcenter_id),
                    "request_id": {"$in": all_request_ids},
                }
            )
            if all_request_ids
            else []
        )
        cc_status_by_key: Dict[tuple, Dict[str, Any]] = {}
        for status_doc in cc_statuses or []:
            req_key = str(status_doc.get("request_id") or "")
            grp_key = str(status_doc.get("group_id") or "")
            if req_key and grp_key:
                cc_status_by_key[(req_key, grp_key)] = status_doc

        part_requests = []
        for part_request_data in part_requests_data:
            part_request = PartRequest(**part_request_data)

            offers_for_part_request = offers_by_request.get(part_request.id, [])

            # Only emit rows for stores in the active effective_set
            subscribed_groups = list(
                dict.fromkeys(
                    str(seller)
                    for seller in (part_request.subscribedSellers or [])
                    if str(seller) in effective_set
                )
            )

            subscribed_groups_list: List[Dict[str, Any]] = []
            for group_id in subscribed_groups:
                group = groups_by_id.get(group_id)
                if not group:
                    continue

                group_offers = [
                    offer
                    for offer in offers_for_part_request
                    if str(offer.get("group_id")) == group_id
                ]
                offer_summary = _build_offer_summary(group_offers)
                cc_status_doc = cc_status_by_key.get((str(part_request.id), group_id))

                subscribed_groups_list.append(
                    {
                        "group_id": group_id,
                        "owner": group.get("owner"),
                        "group_name": group.get("name") if group else "Unknown",
                        "offers_count": offer_summary["count"],
                        "offer_summary": offer_summary,
                        "callcenter_status": (
                            cc_status_doc.get("status") if cc_status_doc else None
                        ),
                        "callcenter_status_id": (
                            str(cc_status_doc.get("_id"))
                            if cc_status_doc and cc_status_doc.get("_id")
                            else None
                        ),
                    }
                )

            part_request.offers_amount = sum(
                item["offers_count"] for item in subscribed_groups_list
            )
            part_request_json = part_request.toJson()
            for subscribed_group_details in subscribed_groups_list:
                part_requests.append(
                    {
                        **part_request_json,
                        "subscribed_group": subscribed_group_details,
                        "subscribed_groups": subscribed_groups_list,
                    }
                )

        return {
            "part_requests": part_requests,
            "filter_data": filters_for_part_requests,
        }
    except HTTPException:
        raise
    except PyMongoError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error while finding part requests for callcenter",
        )


def _get_group_ids_from_management_lists(
    management_list_ids: List[str], callcenter_id: Optional[str] = None
) -> List[str]:
    try:
        ids = [
            ObjectId(list_id)
            for list_id in (management_list_ids or [])
            if ObjectId.is_valid(str(list_id))
        ]
        if not ids:
            return []
        list_filter: Dict[str, Any] = {"_id": {"$in": ids}, "active": {"$ne": False}}
        if callcenter_id:
            list_filter["callcenter_id"] = callcenter_id
        management_lists_data = list(
            CallCenterManagementListRepository.find(list_filter)
        )

        all_groups = []
        for management_list in management_lists_data:
            all_groups.extend(management_list.groups or [])

        group_ids = []
        for group in all_groups:
            if isinstance(group, GroupSchema) and group.id:
                group_ids.append(str(group.id))
            elif isinstance(group, str) and group.strip():
                group_ids.append(group.strip())
            elif isinstance(group, dict) and group.get("_id"):
                group_ids.append(str(group["_id"]))

        return group_ids
    except PyMongoError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error while getting groups from management lists",
        )


def build_callcenter_requests_filters(callcenter_id: str, filters: Dict[str, Any]) -> Dict[str, Any]:
    try:

        filters = {
            **filters,
            "status": PartRequestStatus.CREATED.value
        }

        if "subscribedSellers" in filters and len(filters.get("subscribedSellers")) > 0:

            filters["subscribedSellers"] = filters.get("subscribedSellers")
        else:
            groups_linked_to_callcenter = CallCenterConnectionRepository.find_many(
                {"callcenter_id": callcenter_id})

            group_ids = [
                group.group_id for group in groups_linked_to_callcenter]

            filters["subscribedSellers"] = {
                "$in": group_ids
            }

        units = PartRequestRepository.distinct("part.unitOfMeasure", filters)
        statuses = PartRequestRepository.distinct("status", filters)
        positions = PartRequestRepository.distinct("part.position", filters)

        return {"units": units, "statuses": statuses, "positions": positions}

    except PyMongoError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Error while building filters for requests filters")


def get_users_of_callcenters_from_group_ids(group_ids: List[str]) -> List[Dict[str, Any]]:
    try:

        callcenters_for_group = CallCenterConnectionRepository.find(
            {"group_id": {"$in": group_ids}})

        if len(callcenters_for_group) > 0:
            callcenter_ids = sorted({c.callcenter_id for c in callcenters_for_group})
            users_by_callcenter: Dict[str, List[Dict[str, Any]]] = {}
            for user in UserRepository.find_all(
                    {"groups": {"$in": callcenter_ids}}, {"uid": 1, "name": 1, "groups": 1}):
                for callcenter_id in user.get("groups") or []:
                    users_by_callcenter.setdefault(callcenter_id, []).append(user)

            users_formatted = []
            for callcenter_connection in callcenters_for_group:
                for user in users_by_callcenter.get(callcenter_connection.callcenter_id, []):
                    users_formatted.append({
                        "user_id": user.get("uid"),
                        "name": user.get("name"),
                        "callcenter_id": callcenter_connection.callcenter_id,
                        "group_id": callcenter_connection.group_id
                    })

            return users_formatted
        else:
            return []

    except PyMongoError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Error while building filters for requests filters")


def get_related_groups(callcenter_id: str) -> List[Dict[str, Any]]:
    try:
        groups_linked_to_callcenter = CallCenterConnectionRepository.find_many(
            {"callcenter_id": callcenter_id})

        group_ids = [ObjectId(group.group_id)
                     for group in groups_linked_to_callcenter]

        groups_data = list(GroupRepository.find(
            {"_id": {"$in": group_ids}}, {}))

        groups: List[Dict[str, Any]] = []
        for group_data in groups_data:
            group = GroupSchema(**group_data)
            groups.append(group.toJson())

        return groups
    except PyMongoError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Error while fetching related groups")
