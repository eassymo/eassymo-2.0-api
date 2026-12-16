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