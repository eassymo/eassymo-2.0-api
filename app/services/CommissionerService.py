from app.repositories import PartRequestRepository as partRequestRepository
import math
from app.repositories import OfferRepository as offerRepository
from app.repositories import GroupRepository as groupRepository
from app.repositories import ListsRepository as listRepository
from app.repositories import OrderRepository as orderRepository
from pymongo.errors import PyMongoError
from fastapi import HTTPException, status
from app.schemas.Groups import GroupSchema
from app.schemas.Offer import Offer, OfferStatus
from app.schemas.Order import Order
from app.schemas.PartRequest import PartRequest
from typing import List, Dict, Any, Optional
from datetime import datetime, timedelta
from app.services import OfferService as offerService
from app.factories.NotificationsCreator import (
    create_offer_selected_notification, create_offer_selected_by_commissioner_to_origin_group_notification)
from app.schemas.Notification import Notification, NotificationType
from app.utils.notification_routes import order_management_path
from app.utils.notifications import send_notification
from app.utils.datetime_utils import serialize_datetime
from zoneinfo import ZoneInfo
from bson import ObjectId
from app.services import SellerReachService as sellerReachService
from app.services import ArmadoraCompatibilityService, SistemasCompatibilityService


def _is_comisionables_list(name: str) -> bool:
    return (name or "").strip().lower() in ("comisionables", "comisionistas")


def get_commissioner_offers(
    commissioner_id: str,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    offer_status: Optional[str] = None,
    search_argument: Optional[str] = None
):
    try:
        group_data = groupRepository.find_by_id(commissioner_id)

        if group_data == None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f'Group not found with id {commissioner_id}')

        group = GroupSchema(**group_data)

        if not group.is_commissioner:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f'Group {group.name} is not a commissioner')

        groups_list = __get_groups_connected_to_commissioner(commissioner_id)
        # Include commissioner so requests that list this group in subscribedSellers match even if lists are empty.
        # Also match rows assigned via commissioner_group (call-center flow).
        groups_for_match = list(dict.fromkeys(groups_list + [commissioner_id]))

        part_requests_data = list(partRequestRepository.find(
            {"$or": [
                {"subscribedSellers": {"$in": groups_for_match}},
                {"commissioner_group": commissioner_id},
            ]}, None))

        if len(part_requests_data) == 0:
            return []

        part_request_ids = [str(part_request_item.get("_id"))
                            for part_request_item in part_requests_data]

        additional_filters = {
            "status": {
                "$in": [
                    OfferStatus.pending_approval.value,
                    OfferStatus.rejected.value,
                    OfferStatus.selected.value
                ]
            }
        }

        if min_price is not None or max_price is not None:
            price_filter = {}
            if min_price is not None:
                price_filter["$gte"] = min_price
            if max_price is not None:
                price_filter["$lte"] = max_price
            additional_filters["price"] = price_filter

        dt_range: Dict[str, Any] = {}
        iso_range: Dict[str, Any] = {}
        space_range: Dict[str, Any] = {}

        if from_date is not None:
            try:
                from_datetime = datetime.fromisoformat(from_date.replace('Z', '+00:00'))
                dt_range["$gte"] = from_datetime
                iso_range["$gte"] = from_datetime.isoformat()
                space_range["$gte"] = str(from_datetime)
            except (ValueError, AttributeError):
                pass

        if to_date is not None:
            try:
                to_datetime = datetime.fromisoformat(to_date.replace('Z', '+00:00'))
                dt_range["$lte"] = to_datetime
                iso_range["$lte"] = to_datetime.isoformat()
                space_range["$lte"] = str(to_datetime)
            except (ValueError, AttributeError):
                pass

        if dt_range:
            additional_filters["$or"] = [
                {"createdAt": dt_range},
                {"createdAt": iso_range},
                {"createdAt": space_range},
            ]

        if offer_status is not None and offer_status.strip():
            try:
                status_list = [st.strip() for st in offer_status.split(',') if st.strip()]

                valid_statuses = []
                for st in status_list:
                    try:
                        status_value = OfferStatus(st).value
                        valid_statuses.append(status_value)
                    except ValueError:
                        continue

                if valid_statuses:
                    if len(valid_statuses) == 1:
                        additional_filters["status"] = valid_statuses[0]
                    else:
                        additional_filters["status"] = {"$in": valid_statuses}
            except (ValueError, AttributeError):
                pass

        offers_data = list(
            offerRepository.find_by_request_ids(part_request_ids, None, additional_filters)
        )

        offers: List[Offer] = [Offer(**offer) for offer in offers_data] if offers_data else []

        needed_group_ids = list(
            dict.fromkeys(
                [
                    *(str(pr.get("creatorGroup")) for pr in part_requests_data if pr.get("creatorGroup")),
                    *(str(o.group_id) for o in offers if o.group_info is None and o.group_id),
                ]
            )
        )
        groups_by_id: Dict[str, GroupSchema] = {}
        if needed_group_ids:
            for g_doc in groupRepository.find_many_by_string_ids(needed_group_ids, {"name": 1}):
                groups_by_id[str(g_doc["_id"])] = GroupSchema(**g_doc)

        part_requests: List[PartRequest] = []
        for part_request_data in part_requests_data:
            part_request = PartRequest(**part_request_data)
            creator_group = groups_by_id.get(str(part_request.creatorGroup))
            if creator_group is not None:
                part_request.group_info = creator_group
            part_requests.append(part_request)

        for offer in offers:
            if offer.group_info is None and offer.group_id:
                seller_group = groups_by_id.get(str(offer.group_id))
                if seller_group is not None:
                    offer.group_info = seller_group

        specific_orders_uids_dicts = {}

        if search_argument is not None and search_argument.strip():
            search_term = search_argument.strip().lower()
            filtered_offers = []
            
            for offer in offers:
                include_offer = False
                
                # Search in offer fields
                if (offer.brand and search_term in str(offer.brand).lower()):
                    include_offer = True
                
                # Search in offer group info name
                if not include_offer and offer.group_info and hasattr(offer.group_info, 'name'):
                    if search_term in str(offer.group_info.name).lower():
                        include_offer = True
                
                # Search in part request data
                if not include_offer:
                    for part_request in part_requests:
                        if offer.request_id == part_request.id:
                            # Search in creator group name
                            if (part_request.group_info and 
                                hasattr(part_request.group_info, 'name') and
                                search_term in str(part_request.group_info.name).lower()):
                                include_offer = True
                                break
                            
                            # Search in part description (specifically in tipoParteDescripcion)
                            if (part_request.part and 
                                isinstance(part_request.part, dict) and
                                part_request.part.get("tipoParteDescripcion") and
                                search_term in str(part_request.part.get("tipoParteDescripcion")).lower()):
                                include_offer = True
                                break
                            
                            # Search in vehicle information (model, maker/brand, year)
                            if (part_request.vehicleInformation and
                                hasattr(part_request.vehicleInformation, 'toJson')):
                                vehicle_data = part_request.vehicleInformation.toJson()
                                # Search only in specific vehicle fields: model, maker, year
                                searchable_fields = ['model', 'maker', 'year']
                                for field in searchable_fields:
                                    if (vehicle_data.get(field) and 
                                        search_term in str(vehicle_data.get(field)).lower()):
                                        include_offer = True
                                        break
                                if include_offer:
                                    break
                
                if include_offer:
                    filtered_offers.append(offer)
            
            offers = filtered_offers

        for offer in offers:
            for part_request in part_requests:
                if offer.request_id == part_request.id:
                    offer.request_info = part_request.toJson()

                    if not specific_orders_uids_dicts.get(f'{part_request.specific_order_uid}-{part_request.id}'):
                        specific_orders_uids_dicts[f'{part_request.specific_order_uid}-{part_request.id}'] = [
                            offer.toJson()
                        ]
                    else:
                        specific_orders_uids_dicts[f'{part_request.specific_order_uid}-{part_request.id}'].append(
                            offer.toJson())

        for order_uid, offers_list in specific_orders_uids_dicts.items():
            if len(offers_list) > 1:
                sorted_offers = sorted(
                    offers_list, key=lambda x: x.get('price', float('inf')))

                for index, offer in enumerate(sorted_offers):
                    offer['ranking'] = index + 1

                specific_orders_uids_dicts[order_uid] = sorted_offers

        formatted_response: List[Dict[str, Any]] = []

        for order_uid in specific_orders_uids_dicts:
            formatted_response.append({
                "specific_order_id": order_uid,
                "offers": specific_orders_uids_dicts.get(order_uid)
            })

        return formatted_response
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def __get_groups_connected_to_commissioner(commissioner_id: str):
    try:
        user_lists = list(listRepository.find_by_user_and_group(
            {"group_id": commissioner_id}))

        groups_list = []
        for user_list in user_lists:
            groups = user_list.get("groups", [])
            groups_list.extend(groups)

        return groups_list
    except HTTPException:
        raise


_ACTIVE_SIBLING_OFFER_STATUSES = {
    OfferStatus.created,
    OfferStatus.pending_approval,
    OfferStatus.workshop_approval_pending,
}


def accept_commissioner_offer(offer_id: str, user_token: str, group_selected: str, new_price: float):
    try:
        offer_data = offerRepository.find_offer_by_id(offer_id)

        if offer_data is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail=f'No offer was found with id {offer_id}')
        offer = Offer(**offer_data)

        part_request_data = list(
            partRequestRepository.find_by_id(offer.request_id))

        if part_request_data is None or len(part_request_data) == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail=f'No request was found with id {offer.request_id}')

        part_request: PartRequest = PartRequest(**part_request_data[0])

        if str(group_selected) != str(part_request.commissioner_group):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail='This commissioner is not authorized to accept this offer')

        offer_status_val = offer.status.value if isinstance(offer.status, OfferStatus) else str(offer.status)
        if offer_status_val not in (OfferStatus.pending_approval.value, OfferStatus.created.value):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='Esta oferta ya no puede ser aceptada.',
            )

        if not isinstance(new_price, (int, float)) or isinstance(new_price, bool) or not math.isfinite(new_price) or new_price <= 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail='Invalid price')

        if offer.price is None or new_price < offer.price:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail='The price should be equal or higher than the original offer price')

        group_selected_data = groupRepository.find_by_id(group_selected)
        store_name = ""
        if group_selected_data is not None:
            group = GroupSchema(**group_selected_data)
            store_name = group.name or ""

        # Set commissioner_price ONLY on the winning offer before creating the order.
        offer.commissioner_price = new_price
        offerService.edit_offer(offer.id, offer)

        # Transition active sibling offers to Rejected without touching their commissioner_price.
        part_request_offers_list = list(
            offerRepository.find({"request_id": offer.request_id}))

        for offer_data_item in part_request_offers_list:
            offer_item = Offer(**offer_data_item)
            if str(offer_item.id) == str(offer.id):
                continue
            if offer_item.status in _ACTIVE_SIBLING_OFFER_STATUSES:
                offer_item.update_status(OfferStatus.rejected)
                offerService.edit_offer(offer_item.id, offer_item)

        # Select the winning offer and generate the order (also notifies the winning seller once).
        offerService.change_offer_status(
            offer.request_id, offer_id=offer.id, status=OfferStatus.selected.value, user_token=user_token)

        order_data = orderRepository.find_one({"offer._id": offer.id})

        if order_data is not None:
            order = Order(**order_data)

            __build_and_send_request_creator_accepted_offer_notification(
                request_group=part_request.creatorGroup,
                order=order,
                store_name=store_name,
                user_token=user_token,
                price=new_price,
            )

            return {
                "status": OfferStatus.selected.value,
                "offerId": offer.id,
                "orderId": order.id
            }

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail='Error while creating order')
    except HTTPException:
        raise


def __build_and_send_offer_group_notifications(
    offer_creator_group_id: str,
    order: Order,
    store_name: str,
    user_token: str
):
    try:
        offer_creator_user_list = groupRepository.find_users_by_group_id(
            offer_creator_group_id)

        if offer_creator_user_list is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail='Cannot find users to notify')

        for user_id in offer_creator_user_list.get("users"):
            build_and_send_notification(
                user_id=user_id,
                group_id=offer_creator_group_id,
                order_id=order.id,
                part_name=order.part_request.part.get("tipoParteDescripcion"),
                store_name=store_name,
                user_token=user_token,
            )
    except HTTPException:
        raise


def build_and_send_notification(
    user_id: str,
    group_id: str,
    order_id: str,
    store_name: str,
    part_name: str,
    user_token: str
) -> None:
    try:
        if isinstance(user_id, dict):
            owner_id = user_id.get("_id") or user_id.get(
                "uid") or user_id.get("id")
        else:
            owner_id = user_id

        if not owner_id:
            print(f"⚠️ Warning: Invalid user_id format: {user_id}")
            return

        # meta_data = {"order": offer_id}

        notification: Notification

        notification = create_offer_selected_notification(
            order_id=order_id,
            owner=user_id,
            store_name=store_name,
            owner_group=group_id,
            part_name=part_name,
            navigate_to_url=order_management_path(order_id),
            meta_data={"orderId": order_id}
        )

        send_notification(notification, user_token)

    except Exception as error:
        print(f"❌ Critical error in notification system: {error}")
        print(
            f"📧 Failed notification - User: {user_id}, Part: {part_name}, Store: {store_name}")


def __build_and_send_request_creator_accepted_offer_notification(
    request_group: str,
    order: Order,
    store_name: str,
    user_token: str,
    price: Optional[float] = None,
):
    try:
        request_creator_user_list = groupRepository.find_users_by_group_id(
            request_group)

        if request_creator_user_list is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail='Cannot find users from request origin to notify')

        for user_id in request_creator_user_list.get("users") or []:
            build_and_accepted_offer_notification_for_req_creator(
                user_id=user_id,
                group_id=request_group,
                order_id=order.id,
                part_name=order.part_request.part.get("tipoParteDescripcion"),
                store_name=store_name,
                user_token=user_token,
                price=price,
            )

    except Exception as e:
        print(f"❌ Critical error in notification system: {e}")


def build_and_accepted_offer_notification_for_req_creator(
        user_id: str,
        group_id: str,
        order_id: str,
        store_name: str,
        part_name: str,
        user_token: str,
        price: Optional[float] = None,
):
    try:
        if isinstance(user_id, dict):
            owner_id = user_id.get("_id") or user_id.get("uid") or user_id.get("id")
        else:
            owner_id = user_id

        if not owner_id:
            print(f"⚠️ Warning: Invalid user_id format: {user_id}")
            return

        notification = create_offer_selected_by_commissioner_to_origin_group_notification(
            order_id=order_id,
            owner=owner_id,
            store_name=store_name,
            owner_group=group_id,
            part_name=part_name,
            navigate_to_url=order_management_path(order_id),
            meta_data={"orderId": order_id},
            price=price,
        )
        notification.type = NotificationType.OFFER_SELECTED_BY_COMMISSIONER_TO_ORIGIN_GROUP

        send_notification(notification, user_token)
    except Exception as e:
        print(f"❌ Critical error in notification system: {e}")


def get_commissioner_orders(commissioner_id: str):
    try:
        orders_found = list(orderRepository.find(
            {"part_request.commissioner_group": commissioner_id}))
        if orders_found is not None and len(orders_found) > 0:
            orders: List[Order] = []
            for order_data in orders_found:
                orders.append(Order(**order_data))

            return [order.toJson() for order in orders]

        return []
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def _require_commissioner_group(commissioner_id: str) -> GroupSchema:
    group_data = groupRepository.find_by_id(commissioner_id)
    if group_data is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Group not found with id {commissioner_id}",
        )
    group = GroupSchema(**group_data)
    if not group.is_commissioner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Group {group.name} is not a commissioner",
        )
    return group


def _part_name_from_doc(doc: Dict[str, Any]) -> str:
    part = doc.get("part")
    if isinstance(part, dict):
        name = part.get("tipoParteDescripcion") or part.get("name") or part.get("description")
        if name:
            return str(name)
    return "Pieza solicitada"


def _vehicle_label_from_doc(doc: Dict[str, Any]) -> str:
    v = doc.get("vehicleInformation")
    if isinstance(v, dict):
        return " ".join(str(x) for x in (v.get("maker"), v.get("model"), v.get("year")) if x).strip()
    return ""


def _serialize_dt_safe(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return serialize_datetime(val)
    return str(val)


def _commissioner_network_seller_ids(commissioner_id: str, exclude_group_ids: set[str]) -> List[str]:
    """Return deduplicated seller group IDs from the commissioner's non-Comisionables lists."""
    user_lists = list(listRepository.find_by_user_and_group({"group_id": commissioner_id}) or [])
    seen: set[str] = set()
    ordered: List[str] = []
    for lst in user_lists:
        list_name = str(lst.get("name") or "")
        if _is_comisionables_list(list_name):
            continue
        for raw_gid in lst.get("groups") or []:
            gid = str(raw_gid.get("_id") if isinstance(raw_gid, dict) else raw_gid).strip()
            if not gid or gid == commissioner_id or gid in exclude_group_ids or gid in seen:
                continue
            seen.add(gid)
            ordered.append(gid)
    return ordered


def _load_groups_by_ids(group_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    valid_oids = [ObjectId(gid) for gid in set(group_ids) if ObjectId.is_valid(gid)]
    if not valid_oids:
        return {}
    docs = list(groupRepository.find({"_id": {"$in": valid_oids}}) or [])
    return {str(d["_id"]): d for d in docs if d.get("_id")}


def _store_type_label(raw: Any) -> str:
    if raw == 2 or str(raw).strip() == "2":
        return "Taller"
    if raw == 1 or str(raw).strip() == "1":
        return "Refaccionaria"
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return "Refaccionaria"


def _store_meta_from_doc(gid: str, g: Dict[str, Any], source: str) -> Dict[str, Any]:
    return {
        "group_id": gid,
        "name": str(g.get("name") or "Refaccionaria"),
        "city": str(g.get("city") or ""),
        "state": str(g.get("state") or ""),
        "store_type": _store_type_label(g.get("group_store_type")),
        "source": source,
    }


def _offer_status_str(raw: Any) -> str:
    if isinstance(raw, OfferStatus):
        return raw.value
    return str(raw or "")


def get_commissioner_monitor_requests(
    commissioner_id: str,
    status_filter: Optional[str] = None,
    search_argument: Optional[str] = None,
) -> List[Dict[str, Any]]:
    try:
        _require_commissioner_group(commissioner_id)
        statuses = [status_filter] if status_filter else ["Created", "Offer_selected"]
        raw_requests = list(
            partRequestRepository.find(
                {
                    "commissioner_group": commissioner_id,
                    "isActive": {"$ne": False},
                    "status": {"$in": statuses},
                },
                None,
            )
            or []
        )
        if not raw_requests:
            return []

        req_ids = [str(r["_id"]) for r in raw_requests if r.get("_id")]
        all_offers = list(offerRepository.find({"request_id": {"$in": req_ids}}) or [])
        offers_by_req: Dict[str, List[Dict[str, Any]]] = {}
        for o in all_offers:
            rid = str(o.get("request_id") or "")
            offers_by_req.setdefault(rid, []).append(o)

        workshop_ids = [str(r.get("creatorGroup") or "") for r in raw_requests if r.get("creatorGroup")]
        groups_map = _load_groups_by_ids(workshop_ids)

        q = (search_argument or "").strip().lower()
        items: List[Dict[str, Any]] = []
        for r in raw_requests:
            rid = str(r["_id"])
            part_name = _part_name_from_doc(r)
            vehicle_label = _vehicle_label_from_doc(r)
            creator_gid = str(r.get("creatorGroup") or "")
            workshop_doc = groups_map.get(creator_gid) or {}
            workshop_name = str(workshop_doc.get("name") or "Taller")

            if q and q not in f"{part_name} {vehicle_label} {workshop_name}".lower():
                continue

            subs = list(
                dict.fromkeys(
                    [str(g) for g in (r.get("subscribedSellers") or []) if g]
                    + [str(g) for g in (r.get("subscribedFollowers") or []) if g]
                )
            )
            comm_added = {str(g) for g in (r.get("commissioner_added_sellers") or []) if g}
            req_offers = offers_by_req.get(rid, [])

            active_prices: List[float] = []
            offered_gids: set[str] = set()
            no_stock_gids: set[str] = set()
            ordered_offer_id: Optional[str] = None
            ordered_final_price: Optional[float] = None

            for o in req_offers:
                st = _offer_status_str(o.get("status"))
                ogid = str(o.get("group_id") or "")
                if st in (
                    OfferStatus.created.value,
                    OfferStatus.pending_approval.value,
                    OfferStatus.workshop_approval_pending.value,
                    OfferStatus.selected.value,
                ):
                    offered_gids.add(ogid)
                    if o.get("price") is not None:
                        active_prices.append(float(o["price"]))
                    if st == OfferStatus.selected.value:
                        ordered_offer_id = str(o.get("_id") or "")
                        ordered_final_price = (
                            float(o["commissioner_price"])
                            if o.get("commissioner_price") is not None
                            else (float(o["price"]) if o.get("price") is not None else None)
                        )
                elif st in (OfferStatus.no_inventory.value, OfferStatus.rejected.value):
                    no_stock_gids.add(ogid)

            no_stock_only = no_stock_gids - offered_gids
            pending_count = len([g for g in subs if g not in offered_gids and g not in no_stock_only])
            part_obj = r.get("part") if isinstance(r.get("part"), dict) else {}

            items.append(
                {
                    "_id": rid,
                    "specific_order_uid": r.get("specific_order_uid"),
                    "status": r.get("status").value if hasattr(r.get("status"), "value") else str(r.get("status") or "Created"),
                    "createdAt": _serialize_dt_safe(r.get("createdAt")),
                    "last_reminder_at": _serialize_dt_safe(r.get("last_reminder_at")),
                    "last_widened_at": _serialize_dt_safe(r.get("last_widened_at")),
                    "part_name": part_name,
                    "qty": part_obj.get("amount") or 1,
                    "unit_of_measure": part_obj.get("unitOfMeasure") or "Pieza",
                    "vehicle_label": vehicle_label,
                    "workshop_group_id": creator_gid,
                    "workshop_name": workshop_name,
                    "counts": {
                        "total": len(subs),
                        "offers": len(offered_gids),
                        "no_stock": len(no_stock_only),
                        "pending": pending_count,
                        "responded": len(offered_gids) + len(no_stock_only),
                        "commissioner_added": len([g for g in subs if g in comm_added]),
                    },
                    "lowest_price": min(active_prices) if active_prices else None,
                    "ordered_offer_id": ordered_offer_id,
                    "ordered_final_price": ordered_final_price,
                }
            )

        items.sort(key=lambda x: str(x.get("createdAt") or ""), reverse=True)
        return items
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def get_commissioner_monitor_detail(commissioner_id: str, part_request_id: str) -> Dict[str, Any]:
    try:
        _require_commissioner_group(commissioner_id)
        doc = partRequestRepository.find_one_by_id(part_request_id)
        if not doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Part request not found")

        if str(doc.get("commissioner_group") or "") != commissioner_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This commissioner is not authorized to view this monitor",
            )

        now = datetime.now(ZoneInfo("UTC"))
        creator_gid = str(doc.get("creatorGroup") or "")
        subs = [str(g) for g in (doc.get("subscribedSellers") or []) if g]
        followers = [str(g) for g in (doc.get("subscribedFollowers") or []) if g]
        comm_added_set = {str(g) for g in (doc.get("commissioner_added_sellers") or []) if g}
        follower_set = set(followers)
        all_sub_ids = list(dict.fromkeys(subs + followers))

        req_offers = list(offerRepository.find({"request_id": part_request_id}) or [])
        offer_gids = [str(o.get("group_id") or "") for o in req_offers if o.get("group_id")]

        available_ids = _commissioner_network_seller_ids(
            commissioner_id,
            exclude_group_ids={creator_gid, *all_sub_ids},
        )
        groups_map = _load_groups_by_ids([creator_gid, *all_sub_ids, *offer_gids, *available_ids])
        workshop_doc = groups_map.get(creator_gid) or {}

        def _source_of(gid: str) -> str:
            if gid in comm_added_set:
                return "commissioner"
            if gid in follower_set and gid not in set(subs):
                return "follower"
            return "buyer"

        def _store_meta(gid: str) -> Dict[str, Any]:
            return _store_meta_from_doc(gid, groups_map.get(gid) or {}, _source_of(gid))

        have_offered: List[Dict[str, Any]] = []
        no_stock: List[Dict[str, Any]] = []
        offered_gids: set[str] = set()
        no_stock_gids: set[str] = set()
        ordered_offer_id: Optional[str] = None
        ordered_final_price: Optional[float] = None

        for o in req_offers:
            st = _offer_status_str(o.get("status"))
            ogid = str(o.get("group_id") or "")
            if not ogid:
                continue
            if st in (
                OfferStatus.created.value,
                OfferStatus.pending_approval.value,
                OfferStatus.workshop_approval_pending.value,
                OfferStatus.selected.value,
            ):
                offered_gids.add(ogid)
                if st == OfferStatus.selected.value:
                    ordered_offer_id = str(o.get("_id") or "")
                    ordered_final_price = (
                        float(o["commissioner_price"])
                        if o.get("commissioner_price") is not None
                        else (float(o["price"]) if o.get("price") is not None else None)
                    )
                have_offered.append(
                    {
                        **_store_meta(ogid),
                        "offer": {
                            "_id": str(o.get("_id") or ""),
                            "request_id": part_request_id,
                            "group_id": ogid,
                            "price": float(o["price"]) if o.get("price") is not None else None,
                            "commissioner_price": float(o["commissioner_price"]) if o.get("commissioner_price") is not None else None,
                            "brand": str(o.get("brand") or ""),
                            "code": str(o.get("code") or ""),
                            "guarantee": str(o.get("guarantee") or ""),
                            "unit_of_measure": str(o.get("unit_of_measure") or "Pieza"),
                            "to_be_delivered_time": _serialize_dt_safe(o.get("to_be_delivered_time")),
                            "status": st,
                            "createdAt": _serialize_dt_safe(o.get("createdAt")),
                            "publicComments": str(o.get("publicComments") or ""),
                        },
                    }
                )
            elif st in (OfferStatus.no_inventory.value, OfferStatus.rejected.value):
                no_stock_gids.add(ogid)

        # Sort offers cheapest first (selected offer keeps its place at top if present)
        have_offered.sort(
            key=lambda item: (
                0 if item["offer"]["status"] == OfferStatus.selected.value else 1,
                item["offer"]["price"] if item["offer"]["price"] is not None else float("inf"),
            )
        )

        # Build no_stock / discarded rows (only for stores without an active offer)
        discarded_by_gid: Dict[str, bool] = {}
        rejected_by_gid: Dict[str, bool] = {}
        for o in req_offers:
            ogid = str(o.get("group_id") or "")
            if o.get("discarded_by_commissioner"):
                discarded_by_gid[ogid] = True
            if _offer_status_str(o.get("status")) == OfferStatus.rejected.value:
                rejected_by_gid[ogid] = True

        for gid in no_stock_gids - offered_gids:
            no_stock.append(
                {
                    **_store_meta(gid),
                    "discarded_by_commissioner": bool(discarded_by_gid.get(gid, False)),
                    "rejected_by_other_winner": bool(
                        ordered_offer_id and rejected_by_gid.get(gid, False) and not discarded_by_gid.get(gid, False)
                    ),
                }
            )

        have_not_offered = [
            _store_meta(gid)
            for gid in all_sub_ids
            if gid not in offered_gids and gid not in (no_stock_gids - offered_gids)
        ]

        # Sibling parts in same specific_order_uid for multi-part switching
        sibling_parts: List[Dict[str, Any]] = []
        spec_uid = doc.get("specific_order_uid")
        if spec_uid:
            sib_docs = list(
                partRequestRepository.find(
                    {
                        "specific_order_uid": spec_uid,
                        "commissioner_group": commissioner_id,
                        "isActive": {"$ne": False},
                    },
                    None,
                )
                or []
            )
            sib_ids = [str(s["_id"]) for s in sib_docs if s.get("_id")]
            sib_offers = list(offerRepository.find({"request_id": {"$in": sib_ids}}) or [])
            sib_offer_counts: Dict[str, int] = {}
            for so in sib_offers:
                st = _offer_status_str(so.get("status"))
                if st in (
                    OfferStatus.created.value,
                    OfferStatus.pending_approval.value,
                    OfferStatus.workshop_approval_pending.value,
                    OfferStatus.selected.value,
                ):
                    srid = str(so.get("request_id") or "")
                    sib_offer_counts[srid] = sib_offer_counts.get(srid, 0) + 1
            for sdoc in sib_docs:
                sid = str(sdoc["_id"])
                s_status = sdoc.get("status").value if hasattr(sdoc.get("status"), "value") else str(sdoc.get("status") or "Created")
                sibling_parts.append(
                    {
                        "_id": sid,
                        "part_name": _part_name_from_doc(sdoc),
                        "status": s_status,
                        "offers_count": sib_offer_counts.get(sid, 0),
                    }
                )

        pr_model = PartRequest(**doc)
        room_left = sellerReachService.room(pr_model, now)
        limits = sellerReachService.limits_for(creator_gid)
        audience_now = sellerReachService.audience(pr_model.subscribedSellers, pr_model.subscribedFollowers)

        available_network_sellers = [
            {
                "group_id": gid,
                "name": str((groups_map.get(gid) or {}).get("name") or "Refaccionaria"),
                "city": str((groups_map.get(gid) or {}).get("city") or ""),
                "state": str((groups_map.get(gid) or {}).get("state") or ""),
                "store_type": _store_type_label((groups_map.get(gid) or {}).get("group_store_type")),
            }
            for gid in available_ids
            if gid in groups_map
        ]

        part_obj = doc.get("part") if isinstance(doc.get("part"), dict) else {}
        req_status = doc.get("status").value if hasattr(doc.get("status"), "value") else str(doc.get("status") or "Created")

        return {
            "part_request": {
                "_id": part_request_id,
                "specific_order_uid": spec_uid,
                "status": req_status,
                "creatorGroup": creator_gid,
                "workshop_name": str(workshop_doc.get("name") or "Taller"),
                "part_name": _part_name_from_doc(doc),
                "qty": part_obj.get("amount") or 1,
                "unit_of_measure": part_obj.get("unitOfMeasure") or "Pieza",
                "vehicle_label": _vehicle_label_from_doc(doc),
                "createdAt": _serialize_dt_safe(doc.get("createdAt")),
                "last_reminder_at": _serialize_dt_safe(doc.get("last_reminder_at")),
                "last_widened_at": _serialize_dt_safe(doc.get("last_widened_at")),
                "commissioner_added_sellers": list(doc.get("commissioner_added_sellers") or []),
                "ordered_offer_id": ordered_offer_id,
                "ordered_final_price": ordered_final_price,
            },
            "sibling_parts": sibling_parts,
            "stores": {
                "have_offered": have_offered,
                "no_stock": no_stock,
                "have_not_offered": have_not_offered,
            },
            "reach_room": {
                "capped": room_left is not None,
                "room": room_left,
                "audience": audience_now,
                "limit": limits.capped_max if room_left is not None else None,
            },
            "available_network_sellers": available_network_sellers,
        }
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def add_commissioner_network_sellers(
    commissioner_id: str,
    part_request_id: str,
    seller_group_ids: List[str],
    actor_uid: Optional[str] = None,
) -> Dict[str, Any]:
    from app.services import PartRequestService as partRequestService
    from app.services import notification_fanout

    try:
        _require_commissioner_group(commissioner_id)
        if not isinstance(seller_group_ids, list) or len(seller_group_ids) == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Selecciona al menos una tienda de tu red.",
            )

        cleaned_ids: List[str] = []
        seen: set[str] = set()
        for raw_id in seller_group_ids:
            sid = str(raw_id or "").strip()
            if not ObjectId.is_valid(sid):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="seller_group_ids contiene un identificador inválido.",
                )
            if sid not in seen:
                seen.add(sid)
                cleaned_ids.append(sid)

        doc = partRequestRepository.find_one_by_id(part_request_id)
        if not doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Part request not found")

        if str(doc.get("commissioner_group") or "") != commissioner_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This commissioner is not authorized to modify this request",
            )

        req_status = doc.get("status").value if hasattr(doc.get("status"), "value") else str(doc.get("status") or "")
        if doc.get("isActive") is False or doc.get("removed") or req_status != "Created":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Esta pieza ya no admite nuevas tiendas.",
            )

        now = datetime.now(ZoneInfo("UTC"))
        # Enforce the shared 30-minute widen rule (`max(createdAt, last_widened_at)`).
        partRequestService.check_widen_cooldown(doc, now=now)

        creator_gid = str(doc.get("creatorGroup") or "")
        existing_subs = [str(g) for g in (doc.get("subscribedSellers") or []) if g]
        existing_followers = [str(g) for g in (doc.get("subscribedFollowers") or []) if g]
        already_subscribed = set(existing_subs) | set(existing_followers)

        allowed_network = set(_commissioner_network_seller_ids(commissioner_id, exclude_group_ids={creator_gid}))
        not_in_network = [sid for sid in cleaned_ids if sid not in allowed_network]
        if not_in_network:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Solo puedes sumar tiendas que estén en tu red.",
            )

        new_candidates = [sid for sid in cleaned_ids if sid not in already_subscribed]
        if not new_candidates:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Las tiendas seleccionadas ya recibieron esta pieza.",
            )

        # Compatibility filtering (armadora + sistemas)
        v_info = doc.get("vehicleInformation")
        vehicle_maker = v_info.get("maker") if isinstance(v_info, dict) else None
        car_part = doc.get("part")
        armadora_eval = ArmadoraCompatibilityService.evaluate_bulk(new_candidates, vehicle_maker)
        armadora_excluded = {
            item["group_id"]: item["reason"]
            for item in armadora_eval.get("excluded", [])
            if item.get("group_id")
        }
        sistemas_eval = SistemasCompatibilityService.evaluate_bulk_for_car_part(
            armadora_eval.get("compatible", []),
            car_part,
        )
        sistemas_excluded = {
            item["group_id"]: item["reason"]
            for item in sistemas_eval.get("excluded", [])
            if item.get("group_id")
        }
        compatible_new = list(sistemas_eval.get("compatible", []))
        non_compatible_new: List[Dict[str, str]] = []
        for gid in new_candidates:
            if gid in armadora_excluded:
                non_compatible_new.append({"group_id": gid, "reason": armadora_excluded[gid]})
            elif gid in sistemas_excluded:
                non_compatible_new.append({"group_id": gid, "reason": sistemas_excluded[gid]})

        if not compatible_new:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ninguna de las tiendas elegidas atiende esta pieza o vehículo.",
            )

        merged_subs = list(dict.fromkeys(existing_subs + compatible_new))
        prev_audience = sellerReachService.audience(existing_subs, existing_followers)
        new_audience = sellerReachService.audience(merged_subs, existing_followers)
        limits = sellerReachService.limits_for(creator_gid)
        current_tier = (doc.get("reach") or {}).get("tier") if isinstance(doc.get("reach"), dict) else None
        if doc.get("reach") is None and prev_audience >= limits.wide_threshold:
            current_tier = "wide"

        reach_decision = sellerReachService.decide(
            creator_gid,
            part_request_id,
            new_audience,
            prev_audience,
            current_tier,
            now,
            limits=limits,
        )
        reserved_wide = reach_decision.get("tier") == "wide" and current_tier != "wide"

        existing_comm_added = [str(g) for g in (doc.get("commissioner_added_sellers") or []) if g]
        merged_comm_added = list(dict.fromkeys(existing_comm_added + compatible_new))
        existing_nc = list(doc.get("nonCompatibleSellers") or [])
        existing_nc_ids = {
            str(entry.get("group_id"))
            for entry in existing_nc
            if isinstance(entry, dict) and entry.get("group_id")
        }
        merged_nc = existing_nc + [
            entry for entry in non_compatible_new if entry["group_id"] not in existing_nc_ids
        ]

        audit_entry = {
            "action": "commissioner_add_sellers",
            "at": now,
            "by": actor_uid,
            "commissioner_group_id": commissioner_id,
            "added_group_ids": compatible_new,
        }
        try:
            partRequestRepository.edit_part_request(
                part_request_id,
                {
                    "subscribedSellers": merged_subs,
                    "commissioner_added_sellers": merged_comm_added,
                    "nonCompatibleSellers": merged_nc,
                    "last_widened_at": now,
                    "reach": reach_decision,
                    "updatedAt": now,
                },
                push={"change_log": audit_entry},
            )
        except Exception:
            if reserved_wide:
                sellerReachService.release(creator_gid, reach_decision["day"], part_request_id)
            raise

        try:
            creator_group_name = ""
            if creator_gid and ObjectId.is_valid(creator_gid):
                creator_doc = groupRepository.find_by_id(creator_gid)
                if isinstance(creator_doc, dict) and creator_doc.get("name"):
                    creator_group_name = str(creator_doc["name"])
            fanout_part = {**doc, "_id": part_request_id}
            notification_fanout.fanout_part_request_to_new_sellers(
                part_request=fanout_part,
                new_seller_group_ids=compatible_new,
                creator_group_name=creator_group_name,
            )
        except Exception as e:
            print(f"⚠️ Warning: fanout_part_request_to_new_sellers failed: {e}")

        return {
            "added_seller_ids": compatible_new,
            "non_compatible": non_compatible_new,
            "last_widened_at": serialize_datetime(now),
            "reach": reach_decision,
        }
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def reject_commissioner_offer(
    offer_id: str,
    group_selected: str,
    actor_uid: Optional[str] = None,
) -> Dict[str, Any]:
    try:
        offer_data = offerRepository.find_offer_by_id(offer_id)
        if offer_data is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No offer was found with id {offer_id}",
            )
        offer = Offer(**offer_data)

        part_request_data = list(partRequestRepository.find_by_id(offer.request_id) or [])
        if not part_request_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No request was found with id {offer.request_id}",
            )
        raw_pr_doc = part_request_data[0]
        part_request = PartRequest(**raw_pr_doc)
        if str(group_selected) != str(part_request.commissioner_group):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This commissioner is not authorized to reject this offer",
            )
        if raw_pr_doc.get("isActive") is False or raw_pr_doc.get("removed"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Esta solicitud ya no está activa.",
            )

        status_val = _offer_status_str(offer.status)
        if status_val not in (OfferStatus.pending_approval.value, OfferStatus.created.value):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Esta oferta ya no puede ser descartada.",
            )

        offer.update_status(OfferStatus.rejected)
        offer.discarded_by_commissioner = True
        offerService.edit_offer(offer.id, offer)

        return {
            "status": OfferStatus.rejected.value,
            "offerId": offer.id,
            "discarded_by_commissioner": True,
        }
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )