import logging
from bson import ObjectId
from bson.errors import InvalidId
from app.repositories import OfferRepository as offerRepository
from app.repositories import GroupRepository as groupRepository
from app.repositories import PartRequestRepository as partRequestRepository
from app.services import NotificationService
from app.services import BrandService as brandService
from app.services import GuaranteeService as guaranteeService
from app.services import ListsService as listService
from app.schemas.Offer import Offer
from app.schemas.Brand import Brand
from app.schemas.Guarantee import Guarantee
from app.schemas.PartRequest import PartRequest, PartRequestStatus
from app.schemas.Groups import GroupSchema
from app.schemas.Notification import Notification
from fastapi import HTTPException, Request, status
from uuid import uuid4
from app.schemas.Offer import OfferStatus, OfferType
from app.repositories import OrderRepository as orderRepository
from app.repositories import CallCenterConnectionRepository as callCenterConnectionRepository
from app.schemas.Order import Order, OrderStatus, live_order_for_offer_query, live_order_status_filter
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import List, Optional, Dict
from app.factories.NotificationsCreator import (
    create_offer_workshop_approval, create_offer_notification)
from app.utils.notification_routes import (
    buyer_offer_notification_meta,
    buyer_offer_review_path,
)
from app.utils.notifications import send_notification

from app.repositories import ListsRepository as listsRepository
from app.repositories import RequestStatusByGroupRepository as requestStatusByGroupRepository

logger = logging.getLogger(__name__)


def _group_acts_as_callcenter(group: GroupSchema) -> bool:
    """Call-center offer queries match on call_center_that_posted_offer, not group_id."""
    if group.is_callcenter:
        return True
    return len(callCenterConnectionRepository.find({"callcenter_id": group.id})) > 0


def _selected_group_id(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    state = getattr(request, "state", None)
    state_dict = getattr(state, "_state", None) if state is not None else None
    raw = getattr(state, "groupSelected", None) if state is not None else None
    if not raw and isinstance(state_dict, dict):
        raw = state_dict.get("groupSelected") or state_dict.get("groupselected")
    if not raw:
        headers = getattr(request, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            raw = (
                headers.get("groupselected")
                or headers.get("groupSelected")
                or headers.get("GroupSelected")
            )
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _safe_find_group(group_id: str) -> Optional[dict]:
    try:
        return groupRepository.find_by_id(group_id)
    except (InvalidId, ValueError, TypeError):
        return None


def _request_caller_uid(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    state = getattr(request, "state", None)
    state_dict = getattr(state, "_state", None) if state is not None else None
    user_info = getattr(state, "user", None)
    if user_info is None and isinstance(state_dict, dict):
        user_info = state_dict.get("user")
    uid = user_info.get("uid") if isinstance(user_info, dict) else None
    cleaned = str(uid).strip() if uid else ""
    return cleaned or None


def _group_doc_acts_as_callcenter(group_doc: Optional[dict], group_id: Optional[str] = None) -> bool:
    if isinstance(group_doc, dict) and group_doc.get("is_callcenter") is True:
        return True
    gid = str(group_id or (group_doc.get("_id") if isinstance(group_doc, dict) else "") or "").strip()
    if not gid:
        return False
    return len(callCenterConnectionRepository.find({"callcenter_id": gid})) > 0


def _is_caller_acting_as_owning_seller_store(request: Optional[Request], offer_group_id: str) -> bool:
    if request is None:
        return False
    from app.dependencies import group_auth

    selected_gid = _selected_group_id(request)
    selected_is_cc = False
    if selected_gid:
        sel_group_doc = _safe_find_group(selected_gid)
        selected_is_cc = _group_doc_acts_as_callcenter(sel_group_doc, selected_gid)

    if group_auth.is_super_admin_request(request):
        return not selected_is_cc

    if not offer_group_id:
        return False
    caller_uid = _request_caller_uid(request)
    if not caller_uid:
        return False
    if selected_is_cc:
        return False
    if selected_gid and selected_gid != offer_group_id:
        return False
    return bool(group_auth.user_belongs_to_group(caller_uid, offer_group_id))


def _is_rejected_callcenter_offer(offer_dict: dict) -> bool:
    return (
        _status_value(offer_dict.get("status")) == OfferStatus.rejected.value
        and bool(offer_dict.get("call_center_that_posted_offer"))
    )


def redact_buyer_callcenter_fields(offer_dict: dict) -> dict:
    """Strip internal call-center attribution fields from buyer-facing offer payloads."""
    if isinstance(offer_dict, dict):
        offer_dict.pop("call_center_that_posted_offer", None)
        offer_dict.pop("call_center_user_that_posted_offer", None)
    return offer_dict


def _assert_seller_store_offer_action(request: Optional[Request], offer: Offer) -> None:
    """Enforce that only the owning seller store (or super_admin) approves/discards/restores an offer."""
    if request is None:
        return
    from app.dependencies import group_auth

    if group_auth.is_super_admin_request(request):
        return
    caller_uid = group_auth.require_authenticated_uid(request)
    offer_group_id = str(getattr(offer, "group_id", "") or "").strip()
    selected_gid = _selected_group_id(request)
    if selected_gid and selected_gid != offer_group_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo la tienda vendedora puede aprobar, descartar o restaurar esta oferta.",
        )
    if not offer_group_id or not group_auth.user_belongs_to_group(caller_uid, offer_group_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo la tienda vendedora puede aprobar, descartar o restaurar esta oferta.",
        )


def _extract_group_ref_id(group_ref) -> Optional[str]:
    if not group_ref:
        return None
    if isinstance(group_ref, dict):
        raw = group_ref.get("_id") or group_ref.get("id")
    elif isinstance(group_ref, str):
        raw = group_ref
    else:
        raw = getattr(group_ref, "id", None) or getattr(group_ref, "_id", None)
    raw_s = str(raw).strip() if raw else ""
    return raw_s or None


def _extract_callcenter_id(payload: Offer) -> Optional[str]:
    return _extract_group_ref_id(getattr(payload, "call_center_that_posted_offer", None))


def _assert_offer_write_access(
    request: Optional[Request],
    offer_group_id: str,
    part_request: Optional[object],
    cc_candidates: List[Optional[str]],
    detail: str,
) -> Optional[str]:
    """Always-enforcing write guard for offer create/edit.

    Allows super_admin, members of `offer_group_id`, members of a call center
    actively managing `offer_group_id`, or members of `part_request.commissioner_group`.
    """
    if request is None:
        return None
    from app.dependencies import associate_auth, group_auth

    if group_auth.is_super_admin_request(request):
        return _request_caller_uid(request)
    caller_uid = _request_caller_uid(request)
    if not caller_uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not authenticated",
        )

    gid = str(offer_group_id or "").strip()
    if gid and group_auth._safe_user_belongs_to_group(caller_uid, gid):
        return caller_uid

    if isinstance(part_request, dict):
        comm_gid = str(part_request.get("commissioner_group") or "").strip()
    else:
        comm_gid = str(getattr(part_request, "commissioner_group", "") or "").strip()
    if comm_gid and group_auth._safe_user_belongs_to_group(caller_uid, comm_gid):
        return caller_uid

    if gid:
        for raw_cc in cc_candidates:
            cc_id = str(raw_cc or "").strip()
            if not cc_id or cc_id == gid:
                continue
            if group_auth._safe_user_belongs_to_group(caller_uid, cc_id) and associate_auth.assert_callcenter_manages_store(cc_id, gid):
                return caller_uid

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _enforce_callcenter_offer_rules(
    payload: Offer,
    part_request: Optional[PartRequest],
    request: Optional[Request] = None,
) -> None:
    cc_id = _extract_callcenter_id(payload)
    if not cc_id:
        return
    from app.dependencies import associate_auth, group_auth

    if request is not None and not group_auth.is_super_admin_request(request):
        caller_uid = group_auth.require_authenticated_uid(request)
        if not group_auth.user_belongs_to_group(caller_uid, cc_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No perteneces a este call center.",
            )
    if not associate_auth.assert_callcenter_manages_store(cc_id, str(payload.group_id or "")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu call center no está vinculado a esta tienda.",
        )
    if isinstance(part_request, dict):
        has_commissioner = bool(part_request.get("commissioner_group"))
    else:
        has_commissioner = part_request is not None and part_request.commissioner_group is not None
    if not has_commissioner and _status_value(payload.status) == OfferStatus.created.value:
        payload.status = OfferStatus.pending_approval


def insert(payload: Offer, user_token: str, request: Optional[Request] = None):
    try:
        from app.dependencies import group_auth

        is_super_admin = False
        caller_uid: Optional[str] = None
        if request is not None:
            is_super_admin = group_auth.is_super_admin_request(request)
            caller_uid = _request_caller_uid(request)
            if not is_super_admin and not caller_uid:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User not authenticated",
                )

        if payload.offer_group_uid == None:
            offer_group_uid = str(uuid4())
            payload.offer_group_uid = offer_group_uid

        if payload.status is not None:
            if isinstance(payload.status, str):
                payload.status = OfferStatus[payload.status.lower()]
            elif isinstance(payload.status, OfferStatus):
                pass
            else:
                raise ValueError(
                    f"Invalid status type: {type(payload.status)}")

        if payload.type is not None:
            if isinstance(payload.type, str):
                payload.type = OfferType[payload.type]
            elif isinstance(payload.type, OfferType):
                pass
            else:
                raise ValueError(f"Invalid offer type: {type(payload.status)}")

        if payload.request_id is not None and str(payload.request_id).strip():
            payload.request_id = group_auth.validate_oid(str(payload.request_id).strip(), "request_id")

        part_request_data = partRequestRepository.find_one_by_id(
            payload.request_id)

        part_request: PartRequest | None = None

        if part_request_data != None:
            part_request = PartRequest(**part_request_data)

        if request is not None and not is_super_admin:
            offer_gid = str(payload.group_id or "").strip()
            selected_gid = _selected_group_id(request)
            cc_candidates = [_extract_callcenter_id(payload), selected_gid]
            verified_uid = _assert_offer_write_access(
                request,
                offer_gid,
                part_request,
                cc_candidates,
                detail="No tienes permiso para crear ofertas para esta tienda.",
            )
            if verified_uid:
                payload.user_uid = verified_uid

            is_member_of_offer_group = bool(
                verified_uid and offer_gid and group_auth._safe_user_belongs_to_group(verified_uid, offer_gid)
            )
            if not is_member_of_offer_group and part_request is not None:
                comm_gid = str(getattr(part_request, "commissioner_group", "") or "").strip()
                is_comm_caller = bool(
                    verified_uid and comm_gid and group_auth._safe_user_belongs_to_group(verified_uid, comm_gid)
                )
                if is_comm_caller:
                    allowed_sellers = {
                        str(sid).strip()
                        for sid in [
                            *(part_request.subscribedSellers or []),
                            *(part_request.subscribedFollowers or []),
                            *(part_request.commissioner_added_sellers or []),
                        ]
                        if sid and str(sid).strip()
                    }
                    if offer_gid not in allowed_sellers:
                        from app.dependencies import associate_auth

                        acting_via_linked_cc = any(
                            cc_id
                            and cc_id != offer_gid
                            and group_auth._safe_user_belongs_to_group(verified_uid, cc_id)
                            and associate_auth.assert_callcenter_manages_store(cc_id, offer_gid)
                            for cc_id in (str(c or "").strip() for c in cc_candidates)
                        )
                        if not acting_via_linked_cc:
                            raise HTTPException(
                                status_code=status.HTTP_403_FORBIDDEN,
                                detail="La tienda no pertenece a esta solicitud.",
                            )

        if request is not None and not _extract_callcenter_id(payload):
            from app.dependencies import associate_auth

            offer_gid = str(payload.group_id or "").strip()
            selected_gid = _selected_group_id(request)
            is_member_of_offer_group = bool(
                caller_uid and offer_gid and group_auth._safe_user_belongs_to_group(caller_uid, offer_gid)
            )
            if (
                selected_gid
                and offer_gid
                and selected_gid != offer_gid
                and not is_member_of_offer_group
            ):
                sel_group = _safe_find_group(selected_gid)
                if (
                    _group_doc_acts_as_callcenter(sel_group, selected_gid)
                    and associate_auth.assert_callcenter_manages_store(selected_gid, offer_gid)
                ):
                    if isinstance(sel_group, dict):
                        payload.call_center_that_posted_offer = GroupSchema(**sel_group)
                    else:
                        payload.call_center_that_posted_offer = GroupSchema(_id=selected_gid)

        _enforce_callcenter_offer_rules(payload, part_request, request=request)

        brand_payload = Brand(label=payload.brand, user_uid=payload.user_uid)
        brandService.insert(brand_payload)

        guarantee_payload = Guarantee(
            label=payload.guarantee, user_uid=payload.user_uid)
        guaranteeService.insert(guarantee_payload)

        group_info = groupRepository.find_by_id(payload.group_id)

        group: GroupSchema

        if (group_info != None):
            group = GroupSchema(**group_info)
            payload.group_info = group

        payload.createdAt = datetime.now(ZoneInfo('UTC'))

        send_workshop_approval = False
        has_commissioner = (
            part_request is not None
            and part_request.commissioner_group is not None
            and str(part_request.commissioner_group).strip() != ""
        )
        if has_commissioner and _status_value(payload.status) in (
            OfferStatus.created.value,
            OfferStatus.workshop_approval_pending.value,
        ):
            payload.status = OfferStatus.workshop_approval_pending
            send_workshop_approval = True

        offer_payload = payload.toJson()

        offer_payload.pop('_id')

        inserted_id = offerRepository.insert(offer_payload).inserted_id
        payload.id = str(inserted_id)
        _resolve_decisions_quietly(f"request:{payload.request_id}:quote:{payload.group_id}")

        if send_workshop_approval and part_request is not None:
            __send_workshop_notification_for_approval(
                part_request.creatorGroup, part_request, payload, user_token)

        if part_request is not None:
            from app.services import notification_fanout

            notification_fanout.fanout_offer_after_insert(
                offer_payload=offer_payload,
                part_request=part_request.toJson(),
                offer_id=str(inserted_id),
            )

        return str(inserted_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while creating offer Error: {e}')


def _resolve_offer_store_name(offer_data: Offer) -> str:
    if offer_data.group_info and getattr(offer_data.group_info, "name", None):
        return str(offer_data.group_info.name)
    gid = getattr(offer_data, "group_id", None)
    if gid and ObjectId.is_valid(str(gid)):
        try:
            doc = groupRepository.find_by_id(str(gid))
            if isinstance(doc, dict) and doc.get("name"):
                return str(doc["name"])
        except Exception:
            pass
    return ""


def __send_workshop_notification_for_approval(request_creator_id: str,
                                              part_request_data: PartRequest,
                                              offer_data: Offer,
                                              user_token: str
                                              ):

    request_creator_user_list = groupRepository.find_users_by_group_id(
        request_creator_id)

    if not request_creator_user_list:
        return

    store_name = _resolve_offer_store_name(offer_data)
    for user_id in request_creator_user_list.get("users") or []:
        build_and_send_notification(
            user_id=user_id,
            group_id=request_creator_id,
            part_name=(part_request_data.part or {}).get("tipoParteDescripcion") or "",
            offer_id=offer_data.id,
            part_request_id=part_request_data.id,
            store_name=store_name,
            user_token=user_token,
            status=OfferStatus.workshop_approval_pending,
            parent_request_uid=part_request_data.parent_request_uid,
        )


def find(filters: Offer):
    try:
        found_offers = offerRepository.find(__format_filters(filters))
        return __format_offers_response(found_offers)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while fetching offer Error: {e}')


def find_by_request_id_and_group(
    request: Request,
    part_request_id: str,
    group_id: str,
    *,
    enforce_auth: Optional[bool] = None,
):
    try:
        from app.dependencies import associate_auth, group_auth

        should_enforce_auth = (
            enforce_auth if enforce_auth is not None else isinstance(request, Request)
        )

        part_request_id = associate_auth.validate_object_id(part_request_id, "part_request_id")
        if group_id is not None:
            cleaned_gid = str(group_id).strip()
            group_id = (
                associate_auth.validate_object_id(cleaned_gid, "group_id")
                if cleaned_gid
                else None
            )

        group_ids = []

        logged_in_user = _request_caller_uid(request)
        selected_gid = _selected_group_id(request)
        if selected_gid:
            selected_gid = associate_auth.validate_object_id(selected_gid, "GroupSelected")

        is_super_admin = group_auth.is_super_admin_request(request)
        if should_enforce_auth and not is_super_admin:
            if not logged_in_user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User not authenticated",
                )
            if selected_gid and not group_auth.user_belongs_to_group(logged_in_user, selected_gid):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No perteneces al grupo seleccionado.",
                )

        part_request_data = list(
            partRequestRepository.find_by_id(part_request_id))

        if len(part_request_data) > 0:
            part_request = PartRequest(**part_request_data[0])
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Part Request not found")

        caller_cc_id: Optional[str] = None
        if selected_gid and (group_id is None or str(selected_gid) != str(group_id)):
            sel_group_info = _safe_find_group(selected_gid)
            if sel_group_info is not None:
                sel_group = GroupSchema(**sel_group_info)
                if _group_acts_as_callcenter(sel_group):
                    caller_cc_id = str(selected_gid)
                    if (
                        group_id is not None
                        and str(group_id) != caller_cc_id
                        and str(group_id) != str(part_request.creatorGroup)
                    ):
                        if not is_super_admin:
                            if not associate_auth.assert_callcenter_manages_store(
                                caller_cc_id, str(group_id)
                            ):
                                raise HTTPException(
                                    status_code=status.HTTP_403_FORBIDDEN,
                                    detail="Tu call center no está vinculado con esta tienda.",
                                )

        if should_enforce_auth and not is_super_admin and caller_cc_id is None:
            creator_gid = str(part_request.creatorGroup or "").strip()
            comm_gid = str(part_request.commissioner_group or "").strip()

            def _is_buyer_caller() -> bool:
                return (
                    (bool(creator_gid) and group_auth.user_belongs_to_group(logged_in_user, creator_gid))
                    or (bool(comm_gid) and group_auth.user_belongs_to_group(logged_in_user, comm_gid))
                    or (bool(part_request.creatorUser) and str(part_request.creatorUser) == str(logged_in_user))
                )

            if group_id is not None and str(group_id) != creator_gid:
                if not group_auth.user_belongs_to_group(logged_in_user, str(group_id)) and not _is_buyer_caller():
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No tienes acceso a las ofertas de esta tienda.",
                    )
            else:
                if not _is_buyer_caller():
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No tienes acceso a las ofertas de esta solicitud.",
                    )

        followers = []

        group: Optional[GroupSchema] = None

        if group_id != None:
            group_info = groupRepository.find_by_id(group_id)

            followers = listService.get_followers_list(
                logged_in_user, group_id)

            if group_info == None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Group info is not found")

            group = GroupSchema(**group_info)

            group_ids.append(group.id)

        if group_id == part_request.creatorGroup:
            group_ids = []

        acts_as_callcenter = _group_acts_as_callcenter(group) if group is not None else False
        if (
            caller_cc_id is None
            and group is not None
            and acts_as_callcenter
        ):
            caller_cc_id = str(group.id)

        if caller_cc_id:
            found_offers_dicts = list(offerRepository.find_by_request_id_and_group(
                part_request_id, group_ids, True, callcenter_id=caller_cc_id))
        else:
            found_offers_dicts = list(offerRepository.find_by_request_id_and_group(
                part_request_id, group_ids, acts_as_callcenter))

        has_commissioner = bool(
            part_request.commissioner_group and str(part_request.commissioner_group).strip()
        )
        is_buyer_view = not group_ids and not caller_cc_id

        if is_buyer_view:
            # The buyer can't pick an offer the store withdrew (No_Inventory), an unsent draft (Pending_Changes),
            # a seller-discarded call-center proposal (Rejected), or an unapproved call-center Pending_Approval
            # (unless commissioner_group owns the flow).
            hidden_from_buyer = {OfferStatus.no_inventory.value, OfferStatus.pending_changes.value}
            if not has_commissioner:
                hidden_from_buyer.add(OfferStatus.pending_approval.value)
            found_offers_dicts = [
                o
                for o in found_offers_dicts
                if _status_value(o.get("status")) not in hidden_from_buyer
                and not _is_rejected_callcenter_offer(o)
            ]

        if len(found_offers_dicts) == 0:
            return []

        # The schema has no before_change (a default would write it on insert); pass the stored flag through.
        found_offers: List[Dict[str, any]] = [
            {**Offer(**offer_data).toJson(), "before_change": bool(offer_data.get("before_change"))}
            for offer_data in found_offers_dicts]

        if is_buyer_view:
            for offer in found_offers:
                redact_buyer_callcenter_fields(offer)
                if has_commissioner:
                    _redact_buyer_commissioner_offer_dict(offer)

        follower_group_ids = {
            str(follower.get('_id')) for follower in followers if follower.get('_id')
        }
        creator_group_id = part_request.creatorGroup

        for offer in found_offers:
            if _status_value(offer.get('status')) == OfferStatus.selected.value:
                order = _live_order_for_offer(str(offer.get('_id')))
                offer['order_id'] = str(order['_id']) if order else None
            offer_group_id = offer.get('group_id')
            offer['createdByFollower'] = str(offer_group_id) in follower_group_ids

            offer_group_info = groupRepository.find_by_id(offer_group_id)
            if offer_group_info is None:
                offer['creatorIsFavoriteAtSomeList'] = False
                offer['creatorIsInSomeList'] = False
                continue

            offer_group = GroupSchema(**offer_group_info)
            is_favorite = __check_if_group_is_favorite(
                offer_group, creator_group_id, logged_in_user)
            offer['creatorIsFavoriteAtSomeList'] = is_favorite
            offer['creatorIsInSomeList'] = (
                not is_favorite
                and __check_if_group_is_in_non_favorite_list(
                    offer_group, creator_group_id, logged_in_user)
            )

        return found_offers

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while getting specific offer {e}')


def __check_if_group_is_favorite(
    group: GroupSchema,
    creator_group_id: str,
    logged_in_user: str,
) -> bool:
    favorite_lists = list(listsRepository.find({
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
    non_favorite_lists = list(listsRepository.find({
        "is_favorite": False,
        "groups": group.id,
        "group_id": creator_group_id,
        "user_uid": logged_in_user,
    }))

    return len(non_favorite_lists) > 0


def __format_filters(payload: Offer):
    offer_filters = {}
    if payload.request_id != None:
        offer_filters["request_id"] = payload.request_id

    return offer_filters


def __format_offers_response(offers):
    formatted_offers = []
    for offer in offers:
        formatted_offers.append({
            **offer,
            "_id": str(offer["_id"])
        })
    return formatted_offers


def build_filters(propName):
    filters = []

    if (propName == "group"):
        group_ids = list(groupRepository.distinct_by_id())
        filters = group_ids

    if (propName == "car"):
        car_list = list(partRequestRepository.distinct_by_vehicle())
        filters = car_list

    return filters


def find_specific(car_models: str, group_ids: str):
    filters = {}
    part_request_ids = []
    if car_models != None:
        car_model_list = car_models.split(",")
        part_requests_found = list(partRequestRepository.find(
            {
                "vehicleInformation.model": {"$in": car_model_list},
            },
            {
                "_id": {"$toString": "$_id"}
            }
        ))
        for part_request_id in part_requests_found:
            part_request_ids.append(part_request_id["_id"])
        filters = {
            **filters,
            "request_id": {"$in": part_request_ids}
        }

    if group_ids != None:
        group_id_list = [g.strip() for g in group_ids.split(",") if g.strip()]
        filters = {
            **filters,
            "group_id": {"$in": group_id_list}
        }

    offer_list = list(offerRepository.find(filters))
    offer_list = __format_offer_list(offer_list)
    return offer_list


def __format_offer_list(offer_list):
    formatted_offers = []
    for offer in offer_list:
        offer = {
            **offer,
            "_id": str(offer["_id"]),
            "to_be_delivered_time": str(offer["to_be_delivered_time"])
        }
        formatted_offers.append(offer)

    return formatted_offers


# The offer creator saves the option being typed as a draft and sends it later through edit_offer, so the
# buyer's «Nueva oferta» (or the approvers' / workshop's request) goes out when a draft becomes a sent offer, once.
_SENT_FROM_DRAFT = {
    OfferStatus.created.value,
    OfferStatus.pending_approval.value,
    OfferStatus.workshop_approval_pending.value,
}


def _notify_if_draft_was_sent(
    previous: dict,
    edited: dict,
    offer_id: str,
    user_token: Optional[str] = None,
    part_request_data: Optional[dict] = None,
) -> None:
    if _status_value(previous.get("status")) != OfferStatus.pending_changes.value:
        return
    if _status_value(edited.get("status")) not in _SENT_FROM_DRAFT:
        return
    try:
        pr_doc = part_request_data or partRequestRepository.find_one_by_id(str(edited.get("request_id") or ""))
        if pr_doc is None:
            return
        pr_obj = PartRequest(**pr_doc)
        if (
            pr_obj.commissioner_group
            and str(pr_obj.commissioner_group).strip() != ""
            and _status_value(edited.get("status")) == OfferStatus.workshop_approval_pending.value
        ):
            offer_obj = Offer(**{**edited, "_id": str(offer_id)})
            __send_workshop_notification_for_approval(
                pr_obj.creatorGroup,
                pr_obj,
                offer_obj,
                user_token or "",
            )
            return
        from app.services import notification_fanout

        notification_fanout.fanout_offer_after_insert(
            offer_payload={k: v for k, v in edited.items() if k != "_id"},
            part_request=pr_obj.toJson(),
            offer_id=offer_id,
        )
    except Exception:
        # The offer is saved; a missed notice must not turn the send into an error.
        logger.exception("offer %s sent from draft: notice failed", offer_id)


def _resolve_decisions_quietly(key: str) -> None:
    try:
        NotificationService.resolve_decisions(key)
    except Exception:
        pass


def _status_value(status):
    return status.value if hasattr(status, "value") else status


def _redact_buyer_commissioner_offer_dict(offer_dict: dict) -> dict:
    """Redact raw seller cost on buyer-facing commissioner offer payloads; Selected exposes only commissioner_price."""
    if _status_value(offer_dict.get("status")) == OfferStatus.selected.value:
        offer_dict["price"] = offer_dict.get("commissioner_price")
    else:
        offer_dict["price"] = None
        offer_dict["commissioner_price"] = None
    return offer_dict


def find_request_offers_by_groups(request_id: str):
    part_request_data = partRequestRepository.find_one_by_id(request_id)
    part_request = PartRequest(**part_request_data)
    has_commissioner = bool(
        part_request.commissioner_group and str(part_request.commissioner_group).strip()
    )
    excluded_self_ids = {str(part_request.creatorGroup or "").strip()} - {""}
    if has_commissioner:
        excluded_self_ids.add(str(part_request.commissioner_group or "").strip())
    # Selected sellers plus the buyer's followers, each store once.
    store_ids = dict.fromkeys(
        sid
        for sid in [*(part_request.subscribedSellers or []), *(part_request.subscribedFollowers or [])]
        if str(sid).strip() not in excluded_self_ids
    )

    seller_dict = list(map(lambda seller_id: {
        "seller_id": seller_id,
        "has_offered": False,
        "no_stock": False,
        "rejected": False,
        "offer_summary": None,
    }, store_ids))

    active_order = _find_existing_order_for_selection(request_id)
    ordered_group = str((active_order or {}).get("offer", {}).get("group_id") or "")

    # A malformed store id fails here as it always did (groupRepository.find_by_id raised bson InvalidId).
    for seller in seller_dict:
        ObjectId(seller["seller_id"])

    # Three batched reads for all the stores (never an empty group list: the offers query would then not filter).
    offers_by_group: Dict[str, list] = {}
    status_by_group: Dict[str, object] = {}
    if seller_dict:
        group_ids = [seller["seller_id"] for seller in seller_dict]
        for offer in offerRepository.find_by_request_id_and_group(request_id, group_ids):
            offers_by_group.setdefault(str(offer.get("group_id")), []).append(offer)
        for request_status in requestStatusByGroupRepository.find_by_request_id_and_groups(request_id, group_ids):
            status_by_group.setdefault(str(request_status.group_id), request_status)

    ordered_offer_id = str(((active_order or {}).get("offer") or {}).get("_id") or "")

    for seller in seller_dict:
        raw_offers = offers_by_group.get(str(seller["seller_id"]), [])
        offers = [
            redact_buyer_callcenter_fields(dict(o))
            for o in raw_offers
            if _status_value(o.get("status")) != OfferStatus.pending_changes.value
            and not _is_rejected_callcenter_offer(o)
            and (has_commissioner or _status_value(o.get("status")) != OfferStatus.pending_approval.value)
        ]
        is_ordered_seller = bool(active_order) and str(seller["seller_id"]) == ordered_group

        # Offers the store withdrew (No_Inventory, e.g. it canceled the order) don't count; on commissioner requests
        # unselected Rejected siblings also must not mask live/ordered options.
        live = [
            o
            for o in offers
            if _status_value(o.get("status")) != "No_Inventory"
            and (not has_commissioner or is_ordered_seller or _status_value(o.get("status")) != OfferStatus.rejected.value)
        ]
        if live:
            seller["has_offered"] = True
            ordered_match = None
            if is_ordered_seller:
                ordered_match = (
                    next((o for o in live if ordered_offer_id and str(o.get("_id")) == ordered_offer_id), None)
                    or next((o for o in live if _status_value(o.get("status")) == OfferStatus.selected.value), None)
                )
            best = ordered_match or min(
                live,
                key=lambda o: o.get("price") if o.get("price") is not None else float("inf"),
            )
            created = best.get("createdAt")
            if has_commissioner:
                summary_price = (
                    best.get("commissioner_price")
                    if is_ordered_seller and best.get("commissioner_price") is not None
                    else (((active_order or {}).get("offer") or {}).get("commissioner_price") if is_ordered_seller else None)
                )
            else:
                summary_price = best.get("price")
            seller["offer_summary"] = {
                "offer_id": str(best["_id"]) if best.get("_id") is not None else None,
                "price": summary_price,
                "created_at": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else ""),
                "ordered": is_ordered_seller,
                "order_id": str(active_order["_id"]) if active_order and is_ordered_seller else None,
            }
        elif offers and not (has_commissioner and all(_status_value(o.get("status")) == OfferStatus.rejected.value for o in offers)):
            seller["no_stock"] = True  # every offer this store made was withdrawn (it canceled)

        request_status = status_by_group.get(str(seller["seller_id"]))

        if request_status is not None:
            if request_status.status == OfferStatus.no_inventory:
                seller["no_stock"] = True
            elif request_status.status == OfferStatus.rejected:
                seller["rejected"] = True

    group_docs = {}
    if seller_dict:
        group_docs = {str(doc["_id"]): doc for doc in groupRepository.find_many_by_string_ids(
            [seller["seller_id"] for seller in seller_dict])}

    have_offered = []
    have_not_offered = []
    no_stock = []
    rejected = []

    for seller in seller_dict:
        group_data = group_docs.get(str(seller["seller_id"]))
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


def edit_offer(offer_uid: str, payload: Offer, request: Optional[Request] = None):
    try:
        from app.dependencies import group_auth

        offer_uid = group_auth.validate_oid(offer_uid, "offer_uid")
        user_token: Optional[str] = None
        part_request_data: Optional[dict] = None
        if request is not None:
            is_super_admin = group_auth.is_super_admin_request(request)
            caller_uid = _request_caller_uid(request)
            if not is_super_admin and not caller_uid:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User not authenticated",
                )

            authorization = request.headers.get("Authorization")
            if authorization and authorization.startswith("Bearer "):
                user_token = authorization.replace("Bearer ", "")

            existing_doc = offerRepository.find_offer_by_id(offer_uid)
            if existing_doc is None:
                raise HTTPException(status_code=404, detail="Esta opción ya no existe.")

            existing_gid = str(existing_doc.get("group_id") or "").strip()
            existing_req_id = str(existing_doc.get("request_id") or "").strip()
            payload_gid = str(getattr(payload, "group_id", "") or "").strip()
            payload_req_id = str(getattr(payload, "request_id", "") or "").strip()

            if not is_super_admin:
                if existing_gid and payload_gid and payload_gid != existing_gid:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No puedes cambiar la tienda de una oferta existente.",
                    )
                if existing_req_id and payload_req_id and payload_req_id != existing_req_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No puedes cambiar la solicitud de una oferta existente.",
                    )

            lookup_req_id = existing_req_id or payload_req_id
            if lookup_req_id and ObjectId.is_valid(lookup_req_id):
                part_request_data = partRequestRepository.find_one_by_id(lookup_req_id)

            existing_cc = (
                existing_doc.get("call_center_that_posted_offer")
                if isinstance(existing_doc, dict)
                else None
            )
            existing_cc_user = (
                existing_doc.get("call_center_user_that_posted_offer")
                if isinstance(existing_doc, dict)
                else None
            )
            offer_group_id = existing_gid or payload_gid
            cc_candidates = [
                _extract_group_ref_id(existing_cc),
                _extract_callcenter_id(payload),
                _selected_group_id(request),
            ]
            _assert_offer_write_access(
                request,
                offer_group_id,
                part_request_data,
                cc_candidates,
                detail="No tienes permiso para editar esta oferta.",
            )
            if not is_super_admin:
                if existing_gid:
                    payload.group_id = existing_gid
                if existing_req_id:
                    payload.request_id = existing_req_id

            acting_as_owning_seller = bool(
                existing_cc and _is_caller_acting_as_owning_seller_store(request, offer_group_id)
            )

            if existing_cc:
                if isinstance(existing_cc, dict):
                    try:
                        payload.call_center_that_posted_offer = GroupSchema(**existing_cc)
                    except Exception:
                        payload.call_center_that_posted_offer = existing_cc
                else:
                    payload.call_center_that_posted_offer = existing_cc
            if existing_cc_user and not getattr(payload, "call_center_user_that_posted_offer", None):
                payload.call_center_user_that_posted_offer = existing_cc_user

            cc_id = _extract_callcenter_id(payload)
            if not cc_id:
                group_selected = _selected_group_id(request)
                if group_selected and str(group_selected) != str(payload.group_id or "").strip():
                    sel_group = _safe_find_group(str(group_selected))
                    if isinstance(sel_group, dict) and _group_doc_acts_as_callcenter(sel_group, str(group_selected)):
                        payload.call_center_that_posted_offer = GroupSchema(**sel_group)
                        cc_id = str(group_selected)

            comm_gid = (
                str(part_request_data.get("commissioner_group") or "").strip()
                if isinstance(part_request_data, dict)
                else ""
            )
            acting_as_commissioner = bool(
                not is_super_admin
                and caller_uid
                and comm_gid
                and group_auth._safe_user_belongs_to_group(caller_uid, comm_gid)
                and (not cc_id or not group_auth._safe_user_belongs_to_group(caller_uid, cc_id))
            )

            if cc_id and not acting_as_owning_seller and not acting_as_commissioner:
                if part_request_data is None and getattr(payload, "request_id", None):
                    part_request_data = partRequestRepository.find_one_by_id(payload.request_id)
                _enforce_callcenter_offer_rules(payload, part_request_data, request=request)

        req_id_raw = getattr(payload, "request_id", None)
        if (
            _status_value(payload.status) == OfferStatus.created.value
            and payload.commissioner_price is None
            and req_id_raw
            and ObjectId.is_valid(str(req_id_raw))
        ):
            if part_request_data is None:
                try:
                    part_request_data = partRequestRepository.find_one_by_id(str(req_id_raw))
                except Exception:
                    part_request_data = None
            if isinstance(part_request_data, dict) and str(part_request_data.get("commissioner_group") or "").strip():
                payload.status = OfferStatus.workshop_approval_pending

        offer_json = payload.toJson()
        offer_json.pop("_id", None)
        # Preserve stored immutable/enriched fields when the edit payload carries schema defaults / None.
        offer_json.pop("createdAt", None)
        if payload.group_info is None:
            offer_json.pop("group_info", None)
        if payload.commissioner_price is None:
            offer_json.pop("commissioner_price", None)
        if payload.call_center_that_posted_offer is None:
            offer_json.pop("call_center_that_posted_offer", None)
        if payload.call_center_user_that_posted_offer is None:
            offer_json.pop("call_center_user_that_posted_offer", None)
        # An edited offer is the store's answer to any change the buyer made to the part.
        offer_json["before_change"] = False
        previous = offerRepository.edit_offer_from(offer_uid, offer_json)
        if previous is None:
            # The store withdrew it (moved to OffersArchive) while this editor was still open.
            raise HTTPException(status_code=404, detail="Esta opción ya no existe.")
        edited_offer = {**previous, **offer_json}
        _notify_if_draft_was_sent(
            previous,
            edited_offer,
            offer_uid,
            user_token=user_token,
            part_request_data=part_request_data,
        )

        brand_payload = Brand(label=payload.brand, user_uid=payload.user_uid)
        brandService.insert(brand_payload)

        guarantee_payload = Guarantee(
            label=payload.guarantee, user_uid=payload.user_uid)
        guaranteeService.insert(guarantee_payload)

        edited_offer["_id"] = str(edited_offer["_id"])
        return edited_offer
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while editing offer {e}')


def find_offer_by_id(offer_uid: str):
    try:
        from app.dependencies import group_auth

        offer_uid = group_auth.validate_oid(offer_uid, "offer_uid")
        offer = offerRepository.find_offer_by_id(offer_uid)
        if offer is None:
            raise HTTPException(status_code=404, detail="Oferta no encontrada.")
        offer = Offer(**offer)
        return offer.toJson()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while fetching offer {e}')


def _live_order_for_offer(offer_id: str) -> dict | None:
    """The live order placed on this offer."""
    return orderRepository.find_one(live_order_for_offer_query(offer_id))


def _find_existing_order_for_selection(request_id: str) -> dict | None:
    # A canceled order (the store backed out, online or at the counter) leaves the request free to choose another offer.
    not_canceled = live_order_status_filter()
    for query in (
        {"part_request._id": request_id, "status": not_canceled},
        {"part_request.id": request_id, "status": not_canceled},
    ):
        existing = orderRepository.find_one(query)
        if existing is not None:
            return existing
    return None


def _selected_offer_response(offer: Offer, order_doc: dict) -> dict:
    offer_json = offer.toJson()
    offer_json.pop("_id", None)
    offer_json["order_id"] = str(order_doc["_id"])
    return offer_json


def change_offer_status(
    request_id: str,
    offer_id: str,
    status: str,
    user_token: str,
    request: Optional[Request] = None,
):
    try:
        part_request: PartRequest = _get_part_request_data(request_id)
        if part_request is None:
            raise HTTPException(status_code=404, detail="Esta solicitud no existe.")
        offer: Offer = _get_offer_data(offer_id)
        if offer is None:
            # Withdrawn by its store (moved to OffersArchive): it can't be chosen or moved any more.
            raise HTTPException(status_code=409, detail="Esta oferta ya no está disponible.")
        offer_req_id = getattr(offer, "request_id", None)
        if isinstance(offer_req_id, str) and offer_req_id and str(offer_req_id) != str(request_id):
            raise HTTPException(status_code=400, detail="La oferta no pertenece a esta solicitud.")
        previous_status = offer.status
        try:
            offer_status = OfferStatus[status.lower()]
        except (KeyError, AttributeError):
            raise HTTPException(status_code=400, detail=f"Estado de oferta inválido: {status}")
        order_id: str = ""
        match offer_status:
            case offer_status.created:
                if request is not None:
                    _assert_seller_store_offer_action(request, offer)
                if previous_status == OfferStatus.selected:
                    raise HTTPException(
                        status_code=409,
                        detail="Esta oferta ya fue seleccionada.",
                    )
                if previous_status == OfferStatus.rejected:
                    raise HTTPException(
                        status_code=409,
                        detail="No se puede enviar una oferta descartada directamente. Restáurala primero.",
                    )
                offer.update_status(OfferStatus.created)
            case offer_status.rejected:
                _assert_seller_store_offer_action(request, offer)
                if previous_status == OfferStatus.selected:
                    raise HTTPException(
                        status_code=409,
                        detail="No se puede descartar una oferta ya seleccionada.",
                    )
                offer.update_status(OfferStatus.rejected)
            case offer_status.pending_approval:
                if previous_status == OfferStatus.rejected:
                    _assert_seller_store_offer_action(request, offer)
                    if not getattr(offer, "call_center_that_posted_offer", None):
                        raise HTTPException(
                            status_code=409,
                            detail="Solo se pueden restaurar propuestas de call center.",
                        )
                    if part_request.status == PartRequestStatus.OFFER_SELECTED:
                        raise HTTPException(
                            status_code=409,
                            detail="La solicitud ya tiene una oferta seleccionada.",
                        )
                elif offer.status == OfferStatus.workshop_approval_pending:
                    if request is not None:
                        from app.dependencies import group_auth

                        group_auth.assert_any_group_membership(
                            request,
                            [part_request.creatorGroup, part_request.commissioner_group],
                            detail="Solo la tienda compradora o su comisionista puede aprobar esta oferta.",
                        )
                    __create_workshop_approved_for_commissioner_notification(
                        part_request.commissioner_group,
                        part_request,
                        offer,
                        user_token
                    )
                elif request is not None:
                    _assert_offer_write_access(
                        request,
                        str(getattr(offer, "group_id", "") or "").strip(),
                        part_request,
                        [_extract_callcenter_id(offer), _selected_group_id(request)],
                        detail="No tienes permiso para cambiar el estado de esta oferta.",
                    )
                if previous_status == OfferStatus.selected:
                    raise HTTPException(
                        status_code=409,
                        detail="No se puede revertir una oferta ya seleccionada.",
                    )
                offer.update_status(OfferStatus.pending_approval)
            case offer_status.selected:
                if request is not None:
                    from app.dependencies import group_auth

                    group_auth.assert_any_group_membership(
                        request,
                        [part_request.creatorGroup, part_request.commissioner_group],
                        detail="Solo la tienda compradora o su comisionista puede aceptar esta oferta.",
                    )
                if _status_value(previous_status) == OfferStatus.pending_changes.value:
                    raise HTTPException(status_code=409, detail="Esta oferta aún es un borrador sin enviar.")
                req_comm = getattr(part_request, "commissioner_group", None)
                if isinstance(req_comm, str) and req_comm.strip():
                    if _status_value(previous_status) == OfferStatus.workshop_approval_pending.value:
                        raise HTTPException(
                            status_code=409,
                            detail="El taller debe validar la especificación técnica primero.",
                        )
                    if getattr(offer, "commissioner_price", None) is None and _status_value(previous_status) != OfferStatus.selected.value:
                        raise HTTPException(
                            status_code=403,
                            detail="Solo el comisionista puede cerrar esta compra.",
                        )
                existing_order = _find_existing_order_for_selection(request_id)
                if existing_order is not None:
                    existing_offer_id = existing_order.get("offer", {}).get("_id")
                    if existing_offer_id == offer_id:
                        return _selected_offer_response(offer, existing_order)
                    raise HTTPException(
                        status_code=409,
                        detail="Part request already has a selected offer",
                    )

                if offer.status == OfferStatus.selected:
                    raise HTTPException(
                        status_code=409,
                        detail="Offer already selected",
                    )

                if part_request.status == PartRequestStatus.OFFER_SELECTED:
                    raise HTTPException(
                        status_code=409,
                        detail="Part request already has a selected offer",
                    )

                # Claim the offer before any order exists: if its store withdrew it (or it changed) meanwhile, the
                # claim fails here, and a withdraw arriving later finds it Selected and refuses.
                claimed_from = previous_status.value if isinstance(previous_status, OfferStatus) else str(previous_status)
                if not offerRepository.claim_status(offer_id, claimed_from, OfferStatus.selected.value):
                    raise HTTPException(status_code=409, detail="Esta oferta ya no está disponible.")

                part_request.update_status(PartRequestStatus.OFFER_SELECTED)
                part_request.last_cancellation = None
                offer.update_status(OfferStatus.selected)

                order_created_at = datetime.now(ZoneInfo('UTC'))
                order_to_be_delivered_time = None
                if offer.to_be_delivered_time:
                    offer_time = offer.to_be_delivered_time
                    order_to_be_delivered_time = order_created_at.replace(
                        hour=offer_time.hour,
                        minute=offer_time.minute,
                        second=offer_time.second,
                        microsecond=0
                    )

                order = Order(offer=offer, part_request=part_request, status=OrderStatus.WAITING_FOR_CONFIRMATION,
                              creator_user=part_request.creatorUser, group=part_request.creatorGroup, created_at=order_created_at, to_be_delivered_time=order_to_be_delivered_time)
                order_json = order.toJson()
                order_json.pop("_id")
                inserted_order = orderRepository.insert(order_json)
                order_id = str(inserted_order.inserted_id)
                # Only what choosing changes. Writing toJson() back stored createdAt/updatedAt as ISO text.
                partRequestRepository.edit_part_request(
                    request_id,
                    {
                        "status": PartRequestStatus.OFFER_SELECTED.value,
                        "last_cancellation": None,
                        "updatedAt": part_request.updatedAt,
                    },
                )
            case _:
                if request is not None:
                    _assert_seller_store_offer_action(request, offer)

        offer_json = offer.toJson()
        offer_json.pop('_id')
        offerRepository.edit_offer(offer_id, offer_json)

        if previous_status in (OfferStatus.pending_approval, OfferStatus.workshop_approval_pending) \
                and offer_status != previous_status:
            _resolve_decisions_quietly(f"offer:{offer_id}:approve")
            if previous_status == OfferStatus.workshop_approval_pending:
                _resolve_decisions_quietly(f"offer:{offer_id}:workshop_approve")

        if len(order_id) > 0:
            offer_json["order_id"] = order_id

        from app.services import notification_fanout

        part_request_json = part_request.toJson()
        offer_json_for_notify = offer.toJson()

        if offer_status == OfferStatus.selected and order_id:
            try:
                NotificationService.resolve_decisions(f"request:{request_id}:choose")
                NotificationService.resolve_decisions_prefix(f"request:{request_id}:quote:")
                orderRepository.clear_request_cancellation(request_id)
            except Exception:
                pass
            creator_group_doc = groupRepository.find_by_id(str(part_request.creatorGroup))
            buyer_name = (creator_group_doc or {}).get("name") or ""
            notification_fanout.fanout_offer_selected(
                offer=offer_json_for_notify,
                part_request=part_request_json,
                order_id=order_id,
                buyer_store_name=buyer_name,
            )
        elif (
            offer_status == OfferStatus.created
            and previous_status == OfferStatus.pending_approval
            and offer_json_for_notify.get("call_center_that_posted_offer")
        ):
            offer_group_doc = groupRepository.find_by_id(str(offer.group_id))
            approver_name = (offer_group_doc or {}).get("name") or ""
            notification_fanout.fanout_callcenter_offer_approved(
                offer=offer_json_for_notify,
                part_request=part_request_json,
                approver_group_name=approver_name,
            )

        return offer_json

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while changing offer status {e}')


def __create_workshop_approved_for_commissioner_notification(
    commissioner_id: str,
    part_request_data: PartRequest,
    offer_data: Offer,
    user_token: str
):
    if not commissioner_id:
        return

    commissioner_user_list = groupRepository.find_users_by_group_id(
        commissioner_id)

    if not commissioner_user_list:
        return

    store_name = _resolve_offer_store_name(offer_data)
    for user_id in commissioner_user_list.get("users") or []:
        build_and_send_notification(
            user_id=user_id,
            group_id=commissioner_id,
            part_name=(part_request_data.part or {}).get("tipoParteDescripcion") or "",
            offer_id=offer_data.id,
            part_request_id=part_request_data.id,
            store_name=store_name,
            user_token=user_token,
            status=OfferStatus.pending_approval,
            parent_request_uid=part_request_data.parent_request_uid,
        )


def get_ranked_offers(request_id: str):

    found_request = partRequestRepository.find_one_by_id(request_id)

    if found_request == None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f'Part Request with id {request_id} not found')

    part_request: PartRequest = PartRequest(**found_request)

    filters = {"request_id": request_id, "status": {
        "$in": [OfferStatus.created.value, OfferStatus.selected.value]}}

    if part_request.commissioner_group != None:
        filters = {
            **filters,
            "status": {
                "$in": [OfferStatus.created.value, OfferStatus.selected.value, OfferStatus.pending_approval.value]
            }
        }

    found_offers = list(offerRepository.find(filters))

    ids = [offer["_id"] for offer in found_offers]

    ranked_offers = {}

    counter = 1

    offers = list(offerRepository.get_ranked_offers(
        ids,
        [{"status": OfferStatus.pending_approval.value}] if part_request.commissioner_group != None else None)
    )

    for offer_item in offers:
        ranked_offers[str(offer_item["_id"])] = counter
        counter += 1

    return ranked_offers


def _get_part_request_data(request_id: str) -> PartRequest:
    try:
        part_request_data = partRequestRepository.find_one_by_id(request_id)
        if (part_request_data is not None):
            return PartRequest(**part_request_data)
        return None
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while fetching part request {e}')


def _get_offer_data(offer_id: str) -> Offer:
    try:
        offer_data = offerRepository.find_offer_by_id(offer_id)
        if (offer_data is not None):
            return Offer(**offer_data)
        return None
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f'Error while fetching part offer {e}')


def _serialize_offer_doc(doc: dict, role: str) -> dict:
    serialized = Offer(**doc).toJson()
    serialized["role"] = role
    pr = doc.get("part_request")
    if pr:
        serialized["part_request_snapshot"] = {
            "_id": str(pr.get("_id", "")),
            "creatorGroup": pr.get("creatorGroup"),
            "status": pr.get("status"),
            "part": pr.get("part"),
            "vehicleInformation": pr.get("vehicleInformation"),
            "createdAt": str(pr.get("createdAt", "")),
        }
    if role == "buyer":
        redact_buyer_callcenter_fields(serialized)
        if (
            doc.get("_has_commissioner")
            or bool(isinstance(pr, dict) and str(pr.get("commissioner_group") or "").strip())
        ):
            _redact_buyer_commissioner_offer_dict(serialized)
    if doc.get("group_info"):
        gi = doc["group_info"]
        serialized["group_info"] = {
            "_id": str(gi.get("_id", "")),
            "name": gi.get("name"),
            "type": gi.get("type"),
            "city": gi.get("city"),
            "state": gi.get("state"),
        }
    counterpart_group_id = None
    if role == "seller" and doc.get("part_request"):
        counterpart_group_id = doc["part_request"].get("creatorGroup")
    elif role == "buyer":
        counterpart_group_id = doc.get("group_id")
    if counterpart_group_id:
        counterpart = groupRepository.find_by_id(
            str(counterpart_group_id), {"name": 1, "type": 1, "city": 1, "state": 1}
        )
        if counterpart:
            serialized["counterpart_group"] = {
                "_id": str(counterpart.get("_id", "")),
                "name": counterpart.get("name"),
                "type": counterpart.get("type"),
                "city": counterpart.get("city"),
                "state": counterpart.get("state"),
            }
    return serialized


def find_by_group(
    group_id: str,
    *,
    page: int = 1,
    page_size: int = 20,
    role: Optional[str] = None,
    status: Optional[str] = None,
) -> dict:
    status_filter: Dict = {}
    if status:
        status_filter["status"] = status

    seller_filters = {"group_id": group_id, **status_filter}
    seller_docs = [
        {**doc, "_role": "seller"}
        for doc in offerRepository.find(seller_filters)
    ]

    buyer_prs = list(
        partRequestRepository.find(
            {"creatorGroup": group_id},
            {"_id": 1, "commissioner_group": 1},
        )
    )
    buyer_request_ids = [str(doc["_id"]) for doc in buyer_prs]
    comm_req_ids = {
        str(doc["_id"])
        for doc in buyer_prs
        if str(doc.get("commissioner_group") or "").strip()
    }
    buyer_docs: List[dict] = []
    if buyer_request_ids:
        buyer_filters: Dict = {"request_id": {"$in": buyer_request_ids}}
        if status:
            buyer_filters["status"] = status
        else:
            buyer_filters["status"] = {
                "$nin": [OfferStatus.no_inventory.value, OfferStatus.pending_changes.value]
            }
        for doc in offerRepository.find(buyer_filters):
            rid = str(doc.get("request_id") or "")
            has_comm = rid in comm_req_ids
            if (
                not has_comm
                and _status_value(doc.get("status")) == OfferStatus.pending_approval.value
            ):
                continue
            if _is_rejected_callcenter_offer(doc):
                continue
            buyer_docs.append({**doc, "_role": "buyer", "_has_commissioner": has_comm})

    if role == "seller":
        merged = seller_docs
    elif role == "buyer":
        merged = buyer_docs
    else:
        merged = seller_docs + buyer_docs

    def sort_key(doc):
        created = doc.get("createdAt")
        if created is None:
            return datetime.min.replace(tzinfo=ZoneInfo("UTC"))
        if isinstance(created, str):
            try:
                return datetime.fromisoformat(created.replace(" ", "T"))
            except ValueError:
                return datetime.min.replace(tzinfo=ZoneInfo("UTC"))
        if getattr(created, "tzinfo", None) is None:
            return created.replace(tzinfo=ZoneInfo("UTC"))
        return created

    merged.sort(key=sort_key, reverse=True)

    total = len(merged)
    skip = (page - 1) * page_size
    page_docs = merged[skip : skip + page_size]

    offer_ids = [doc["_id"] for doc in page_docs if doc.get("_id")]
    enriched_by_id = {
        str(doc["_id"]): doc
        for doc in offerRepository.find_by_ids_enriched(offer_ids)
    }

    items = []
    for raw in page_docs:
        oid = raw["_id"]
        enriched = enriched_by_id.get(str(oid), raw)
        enriched = {**raw, **enriched}
        items.append(_serialize_offer_doc(enriched, raw["_role"]))

    total_pages = max(1, (total + page_size - 1) // page_size) if total else 0
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


def build_and_send_notification(
    user_id: str,
    group_id: str,
    part_name: str,
    store_name: str,
    user_token: str,
    part_request_id: str,
    offer_id: str,
    status: OfferStatus,
    parent_request_uid: str | None = None,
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

        meta_data = buyer_offer_notification_meta(
            request_id=part_request_id,
            parent_request_uid=parent_request_uid,
            offer_id=offer_id,
        )
        buyer_url = buyer_offer_review_path(part_request_id, parent_request_uid)

        notification: Notification

        if status == OfferStatus.workshop_approval_pending:
            notification = create_offer_workshop_approval(
                owner=owner_id,
                owner_group=group_id,
                store_name=store_name,
                part_name=part_name,
                navigate_to_url=buyer_url,
                meta_data=meta_data,
            )

        elif status == OfferStatus.pending_approval:
            notification = create_offer_notification(
                owner=owner_id,
                owner_group=group_id,
                store_name=store_name,
                part_name=part_name,
                navigate_to_url="/commissioner",
                meta_data=meta_data,
            )
        else:
            return

        send_notification(notification, user_token)

    except Exception as error:
        print(f"❌ Critical error in notification system: {error}")
        print(
            f"📧 Failed notification - User: {user_id}, Part: {part_name}, Store: {store_name}")
