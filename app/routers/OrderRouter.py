from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Depends, status, Query, Request
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_read_any_group_access,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.schemas.Order import Order, OrderStatus
from app.services import OrderService
from app.services import DeliveryService
from app.services import authz
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response
from typing import Any, Dict, Literal, Optional
from pydantic import BaseModel, Field
from app.authz import grant_keys as grant_keys
from app.middleware.rate_limit import rate_limit_dependency
from app.schemas.Order import BuyerCancelReason, CancelReason

# Role value for delivery persons (DEALER_SHOP)
_DELIVERY_PERSON_ROLE = "215"


def _order_seller_group(order_id: Optional[str]) -> Optional[str]:
    from app.repositories import OrderRepository as orderRepository
    from bson import ObjectId

    if not order_id or not ObjectId.is_valid(str(order_id)):
        return None
    doc = orderRepository.find_one({"_id": ObjectId(str(order_id))})
    group_id = ((doc or {}).get("offer") or {}).get("group_id")
    return str(group_id) if group_id else None


def _is_delivery_restricted_caller(request: Request, user: dict, order_id: Optional[str] = None) -> bool:
    """Delivery-only callers (deliveries.perform without orders.change_status) may only mark
    their own assigned orders as received. Checked in the order's seller group, which the
    caller cannot choose, and in the selected group. The legacy global role claim still applies."""
    if _DELIVERY_PERSON_ROLE in (user.get("roles") or []):
        return True
    header_group = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
    groups = {g for g in (header_group, _order_seller_group(order_id)) if g}
    return any(
        authz.is_delivery_restricted(authz.effective_grants(user.get("uid"), gid, request))
        for gid in groups
    )

orderRouter = APIRouter(prefix="/order")


@orderRouter.get("", description="returns the list of orders", tags=["Orders"])
@orderRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    id: str = Query(None, title="order_id"),
    group_id: str = Query(None, title="group_id"),
    current_role: str = Query(None, title="current_role"),
    search_argument: Optional[str] = Query(None, title="search_argument")
):
    try:
        if group_id:
            assert_read_group_access(request, group_id)
        response = OrderService.find(
            id, group_id, current_role, search_argument,
            requesting_user_uid=(getattr(request.state, "user", None) or {}).get("uid"),
            is_super_admin=is_super_admin_request(request))
        if id and not group_id and response:
            if isinstance(response, dict) and ("orders" in response or "sales" in response):
                items = [*(response.get("orders") or []), *(response.get("sales") or [])]
            elif isinstance(response, list):
                items = response
            else:
                items = [response]
            for item in items:
                g_ids, u_ids = _order_allowed_groups_and_uids(item)
                assert_read_any_group_access(
                    request,
                    g_ids,
                    allowed_uids=u_ids,
                    detail="No tienes acceso a esta orden.",
                )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@orderRouter.post(
    "/assign-delivery",
    description="Assigns a delivery person and advances order to DISPATCHED",
    tags=["Orders"],
    dependencies=[Depends(rate_limit_dependency("order_assign_delivery", limit=10, window_seconds=60, scope="uid"))],
)
def assign_delivery(request: Request, data: dict = Body(...)):
    try:
        requesting_uid = require_authenticated_uid(request)
        order_id = data.get("order_id")
        assignment_type = data.get("assignment_type")
        user_id = data.get("user_id")
        guest_name = data.get("guest_name")
        guest_phone = data.get("guest_phone")
        guest_token = data.get("guest_token")

        if not order_id:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=get_unsuccessful_response("order_id is required"),
            )
        if not assignment_type:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=get_unsuccessful_response("assignment_type is required"),
            )

        response = OrderService.assign_delivery(
            order_id=order_id,
            assignment_type=assignment_type,
            requesting_user_uid=requesting_uid,
            user_id=user_id,
            guest_name=guest_name,
            guest_phone=guest_phone,
            guest_token=guest_token,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        status_code = e.status_code if hasattr(e, "status_code") else status.HTTP_500_INTERNAL_SERVER_ERROR
        return JSONResponse(status_code=status_code, content=get_unsuccessful_response(e))


@orderRouter.post(
    "/change-status",
    description="Changes the status of the order",
    tags=["Orders"],
    dependencies=[Depends(rate_limit_dependency("order_change_status", limit=30, window_seconds=60, scope="uid"))],
)
def change_order_status(request: Request, data: dict = Body(...)):
    try:
        new_status = data.get("new_status")
        order_id = data.get("order_id")

        delivery_notes_buyer = data.get("delivery_notes_buyer")
        delivery_pictures_buyer = data.get("delivery_pictures_buyer")

        delivery_notes_seller = data.get("delivery_notes_seller")
        delivery_pictures_seller = data.get("delivery_pictures_seller")

        packaged_notes_seller = data.get("packaged_notes_seller")
        packaged_pictures_seller = data.get("packaged_pictures_seller")

        delivery_customer_signature_url = data.get("delivery_customer_signature_url")
        delivery_received_by_name = data.get("delivery_received_by_name")

        to_be_delivered_time = data.get("to_be_delivered_time")
        is_delayed = data.get("is_delayed")

        if not new_status:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=get_unsuccessful_response("new_status is required in the request body"),
            )

        # --- Guest token path (X-Guest-Token header) ---
        guest_token = request.headers.get("X-Guest-Token")
        if guest_token:
            if new_status != OrderStatus.RECIEVED.name:
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content=get_unsuccessful_response("Guest delivery persons can only mark orders as RECIEVED"),
                )
            guest_profile = DeliveryService.validate_guest_token(guest_token)
            order_id = validate_oid(order_id, "order_id")
            from app.repositories import OrderRepository as orderRepository
            from bson import ObjectId
            order_doc = orderRepository.find_one({"_id": ObjectId(order_id)})
            if not order_doc:
                return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content=get_unsuccessful_response("Order not found"))
            if (
                new_status == OrderStatus.RECIEVED.name
                and order_doc.get("status") == OrderStatus.WAITING_FOR_CUSTOMER_PICKUP.value
            ):
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content=get_unsuccessful_response(
                        "Guest delivery flow cannot confirm pickup orders as received"
                    ),
                )
            assigned_token = (order_doc.get("delivery_assignment") or {}).get("guest_token")
            if assigned_token != guest_token:
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content=get_unsuccessful_response("This order is not assigned to the provided guest token"),
                )
            response = OrderService.change_order_status(
                order_id, new_status,
                delivery_notes_buyer=delivery_notes_buyer,
                delivery_notes_seller=delivery_notes_seller,
                delivery_pictures_buyer=delivery_pictures_buyer,
                delivery_pictures_seller=delivery_pictures_seller,
                packaged_notes_seller=packaged_notes_seller,
                packaged_pictures_seller=packaged_pictures_seller,
                delivery_customer_signature_url=delivery_customer_signature_url,
                delivery_received_by_name=delivery_received_by_name,
                to_be_delivered_time=to_be_delivered_time,
                is_delayed=is_delayed,
                requesting_user_uid=None,
                enforce_delivery_completion_proof=True,
                is_guest_verified=True,
            )
            return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))

        # --- Authenticated path ---
        caller_uid = require_authenticated_uid(request)
        order_id = validate_oid(order_id, "order_id")
        user = getattr(request.state, "user", None) or {}
        super_admin = is_super_admin_request(request)
        if _is_delivery_restricted_caller(request, user, order_id):
            if new_status != OrderStatus.RECIEVED.name:
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content=get_unsuccessful_response("Delivery persons can only mark orders as RECIEVED"),
                )
            from app.repositories import OrderRepository as orderRepository
            from bson import ObjectId
            order_doc = orderRepository.find_one({"_id": ObjectId(order_id)})
            if not order_doc:
                return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content=get_unsuccessful_response("Order not found"))
            if (
                new_status == OrderStatus.RECIEVED.name
                and order_doc.get("status") == OrderStatus.WAITING_FOR_CUSTOMER_PICKUP.value
            ):
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content=get_unsuccessful_response(
                        "Delivery persons cannot mark pickup orders as received"
                    ),
                )
            assigned_uid = (order_doc.get("delivery_assignment") or {}).get("user_id")
            if assigned_uid != caller_uid:
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content=get_unsuccessful_response("This order is not assigned to you"),
                )

            response = OrderService.change_order_status(
                order_id, new_status,
                delivery_notes_buyer=delivery_notes_buyer,
                delivery_notes_seller=delivery_notes_seller,
                delivery_pictures_buyer=delivery_pictures_buyer,
                delivery_pictures_seller=delivery_pictures_seller,
                packaged_notes_seller=packaged_notes_seller,
                packaged_pictures_seller=packaged_pictures_seller,
                delivery_customer_signature_url=delivery_customer_signature_url,
                delivery_received_by_name=delivery_received_by_name,
                to_be_delivered_time=to_be_delivered_time,
                is_delayed=is_delayed,
                requesting_user_uid=caller_uid,
                enforce_delivery_completion_proof=True,
                is_super_admin=super_admin,
            )
            return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))

        response = OrderService.change_order_status(
            order_id, new_status,
            delivery_notes_buyer=delivery_notes_buyer,
            delivery_notes_seller=delivery_notes_seller,
            delivery_pictures_buyer=delivery_pictures_buyer,
            delivery_pictures_seller=delivery_pictures_seller,
            packaged_notes_seller=packaged_notes_seller,
            packaged_pictures_seller=packaged_pictures_seller,
            delivery_customer_signature_url=delivery_customer_signature_url,
            delivery_received_by_name=delivery_received_by_name,
            to_be_delivered_time=to_be_delivered_time,
            is_delayed=is_delayed,
            requesting_user_uid=caller_uid,
            enforce_delivery_completion_proof=False,
            is_super_admin=super_admin,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        status_code = e.status_code if hasattr(e, "status_code") else status.HTTP_500_INTERNAL_SERVER_ERROR
        return JSONResponse(status_code=status_code, content=get_unsuccessful_response(e))


class ResolveIssueBody(BaseModel):
    action: Literal["fix_and_retry", "reschedule", "return_to_store", "confirm_return", "cancel"]
    note: Optional[str] = None
    new_time: Optional[str] = None
    new_rider: Optional[Dict[str, Any]] = None
    contact: Optional[Dict[str, Any]] = None


@orderRouter.post("/{id}/resolve-issue", description="Store, buyer or support acts on an open delivery issue", tags=["Orders"])
def resolve_issue(request: Request, id: str, data: ResolveIssueBody):
    try:
        from app.services import IssueResolutionService

        user = getattr(request.state, "user", None) or {}
        uid = user.get("uid")
        if not uid:
            return JSONResponse(status_code=status.HTTP_401_UNAUTHORIZED,
                                content=get_unsuccessful_response("User not authenticated"))
        response = IssueResolutionService.resolve_issue(
            id, data.action, uid,
            is_support=user.get("super_admin") is True,
            note=data.note, new_time=data.new_time, new_rider=data.new_rider, contact=data.contact,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


class CancelBySellerBody(BaseModel):
    reason: CancelReason
    note: Optional[str] = Field(None, max_length=200)


@orderRouter.post("/{id}/cancel-by-seller", description="The selling store cancels an order that has not been delivered",
                  tags=["Orders"], dependencies=[Depends(authz.require_grant(grant_keys.ORDERS_CHANGE_STATUS))])
def cancel_by_seller(request: Request, id: str, data: CancelBySellerBody):
    try:
        from app.services import OrderCancellationService

        uid = authz.caller_uid(request)
        response = OrderCancellationService.cancel_by_seller(id, uid, data.reason, data.note)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


class CancelByBuyerBody(BaseModel):
    reason: BuyerCancelReason
    note: Optional[str] = Field(None, max_length=200)
    reopen: bool = True


@orderRouter.post("/{id}/cancel-by-buyer", description="The buyer cancels an order before a rider is assigned",
                  tags=["Orders"])
def cancel_by_buyer(request: Request, id: str, data: CancelByBuyerBody,
                    group_id: str = Depends(authz.require_grant(grant_keys.ORDERS_RECEIVE))):
    try:
        from app.services import OrderCancellationService

        uid = authz.caller_uid(request)
        response = OrderCancellationService.cancel_by_buyer(id, uid, group_id, data.reason, data.note, data.reopen)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


def _order_allowed_groups_and_uids(order_data: dict) -> tuple[list[str], list[str]]:
    if not isinstance(order_data, dict):
        return [], []
    offer = order_data.get("offer") if isinstance(order_data.get("offer"), dict) else {}
    offer_group = order_data.get("offer_group") if isinstance(order_data.get("offer_group"), dict) else {}
    request_group = order_data.get("request_group") if isinstance(order_data.get("request_group"), dict) else {}
    part_request = order_data.get("part_request") if isinstance(order_data.get("part_request"), dict) else {}
    cc_posted = offer.get("call_center_that_posted_offer")
    cc_posted_id = (
        cc_posted.get("_id") or cc_posted.get("id")
        if isinstance(cc_posted, dict)
        else (str(cc_posted) if cc_posted else None)
    )
    group_ids = [
        offer_group.get("_id"),
        offer.get("group_id"),
        request_group.get("_id"),
        part_request.get("creatorGroup"),
        part_request.get("commissioner_group"),
        cc_posted_id,
        order_data.get("group"),
    ]
    delivery_assignment = (
        order_data.get("delivery_assignment")
        if isinstance(order_data.get("delivery_assignment"), dict)
        else {}
    )
    allowed_uids = [
        delivery_assignment.get("user_id"),
        order_data.get("creator_user"),
        order_data.get("delivery_user_id"),
        order_data.get("delivery_assigned_to_user_id"),
        order_data.get("assigned_to_user_id"),
        order_data.get("buyer_uid"),
        part_request.get("creatorUser"),
    ]
    return [str(g) for g in group_ids if g], [str(u) for u in allowed_uids if u]


@orderRouter.get("/{id}", description="Get order by id", tags=["Orders"], response_model=Order)
def find_by_id(request: Request, id: str):
    try:
        response = OrderService.find_by_id(
            id,
            requesting_user_uid=(getattr(request.state, "user", None) or {}).get("uid"),
            is_super_admin=is_super_admin_request(request),
        )
        if response:
            group_ids, allowed_uids = _order_allowed_groups_and_uids(response)
            assert_read_any_group_access(
                request,
                group_ids,
                allowed_uids=allowed_uids,
                detail="No tienes acceso a esta orden.",
            )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@orderRouter.post("/change-delivery-time", description="Changes the delivery time of an order", tags=["Orders"])
def change_delivery_time(request: Request, data: dict = Body(...)):
    try:
        super_admin = is_super_admin_request(request)
        if not super_admin:
            require_authenticated_uid(request)
        caller_uid = (getattr(request.state, "user", None) or {}).get("uid")
        order_id = validate_oid(data.get("order_id"), "order_id")
        existing = OrderService.find_by_id(
            order_id,
            requesting_user_uid=caller_uid,
            is_super_admin=super_admin,
        )
        if not existing:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content=get_unsuccessful_response("Orden no encontrada."),
            )
        offer = existing.get("offer") if isinstance(existing.get("offer"), dict) else {}
        offer_group = existing.get("offer_group") if isinstance(existing.get("offer_group"), dict) else {}
        seller_groups = [offer_group.get("_id"), offer.get("group_id")]
        delivery_assignment = (
            existing.get("delivery_assignment")
            if isinstance(existing.get("delivery_assignment"), dict)
            else {}
        )
        rider_uids = [
            delivery_assignment.get("user_id"),
            existing.get("delivery_user_id"),
            existing.get("delivery_assigned_to_user_id"),
        ]
        assert_any_group_membership(
            request,
            seller_groups,
            allowed_uids=rider_uids,
            detail="Solo la tienda vendedora o el repartidor asignado pueden cambiar la hora de entrega.",
        )
        response = OrderService.change_delivery_time(
            order_id,
            data["new_delivery_time"],
            data["is_delayed"],
            requesting_user_uid=caller_uid,
            is_super_admin=super_admin,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)
