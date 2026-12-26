from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Depends, status, Query
from app.services import PartRequestService as partRequestService
from app.services import PartRemovalService as partRemovalService
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response
from app.schemas.PartRequest import PartRequest, PartRequestEdit
from typing import List, Dict, Any
from fastapi.encoders import jsonable_encoder
from typing import Optional
from fastapi import Request, HTTPException
from datetime import datetime, timezone
from app.authz import grant_keys
from app.dependencies import group_auth
from app.dependencies.associate_auth import validate_object_id
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_read_any_group_access,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.dependencies.group_scope import check_group_scope
from app.middleware.rate_limit import rate_limit_dependency
from app.services import RouteService, authz

partRequestRouter = APIRouter(prefix="/partRequest")


@partRequestRouter.post("", response_description="Created id of the part request", tags=["PartRequest"])
@partRequestRouter.post("/", include_in_schema=False)
def create(request: Request, payload: PartRequest):
    try:
        # Extract user token from Authorization header
        user_token = None
        authorization = request.headers.get("Authorization")
        if authorization and authorization.startswith("Bearer "):
            user_token = authorization.replace("Bearer ", "")
        
        response = partRequestService.insert(payload, user_token)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("", response_description="Will return the list of part requests using the user uid and group uid")
@partRequestRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    user_uid: Optional[str] = Query(
        None, title="user_uid", description="User uid"),
    group_id: Optional[str] = Query(
        None, title="group_id", description="Group id"),
    specific_order_uid: Optional[str] = Query(None, title="specific_order_uid"),
    stat: Optional[str] = Query(None)
):
    try:
        from app.dependencies.group_auth import (
            _caller_uid,
            _log_read_scope_denied,
            _read_scope_enforcing,
            assert_read_any_group_access,
            assert_read_group_access,
            is_super_admin_request,
        )

        clean_user_uid = user_uid.strip() if isinstance(user_uid, str) and user_uid.strip() else None
        clean_group_id = group_id.strip() if isinstance(group_id, str) and group_id.strip() else None
        clean_specific_uid = specific_order_uid.strip() if isinstance(specific_order_uid, str) and specific_order_uid.strip() else None
        clean_stat = stat.strip() if isinstance(stat, str) and stat.strip() else None

        if clean_group_id:
            assert_read_group_access(request, clean_group_id)

        if clean_user_uid and not is_super_admin_request(request):
            caller_uid = _caller_uid(request)
            if clean_user_uid != caller_uid:
                _log_read_scope_denied(
                    request,
                    caller_uid,
                    "part_request_foreign_user_uid",
                    target_user_uid=clean_user_uid,
                    group_id=clean_group_id,
                )
                if _read_scope_enforcing():
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No tienes acceso a las solicitudes de otro usuario.",
                    )

        response = partRequestService.find(
            clean_user_uid, clean_group_id, clean_specific_uid, clean_stat)

        if clean_specific_uid and response:
            from app.dependencies.associate_auth import linked_callcenter_ids_for_groups
            for item in response:
                if not isinstance(item, dict):
                    continue
                item_groups = []
                item_sellers = [s for s in (item.get("subscribedSellers") or []) if s]
                if item.get("creatorGroup"):
                    item_groups.append(item.get("creatorGroup"))
                if item.get("commissioner_group"):
                    item_groups.append(item.get("commissioner_group"))
                item_groups.extend(item_sellers)
                for f in (item.get("subscribedFollowers") or []):
                    item_groups.append(f)
                if item_sellers:
                    item_groups.extend(linked_callcenter_ids_for_groups(item_sellers))
                item_uids = [item.get("creatorUser")] if item.get("creatorUser") else []
                assert_read_any_group_access(
                    request,
                    item_groups,
                    allowed_uids=item_uids,
                    detail="No tienes acceso a esta solicitud.",
                )

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/grouped", response_description="part requests grouped by group")
def find_grouped(
    request: Request,
    group_id: Optional[str] = Query(None, title="group_id", description=""),
    group_role: Optional[str] = Query(
        None, title="group_role", description="current logged in role"),
    search_argument: Optional[str] = Query(None, title="search_argument"),
    creator_group: Optional[str] = Query(
        None, title="creator_group"),
    vehicle_model: Optional[str] = Query(
        None, title="vehicle_model"),
    vehicle_id: Optional[str] = Query(None, title="vehicle_id"),
    created_at: Optional[str] = Query(
        None, title="created_at"),
    page: Optional[int] = Query(1, title="page", description="Page number"),
    limit: Optional[int] = Query(
        10, title="limit", description="Items per page"),
    state: Optional[str] = Query(
        None, title="state", description="Inicio filter: offers|waiting (buyer), unquoted|approval|sent|unsent (seller)"),
    open_only: Optional[bool] = Query(
        False, title="open_only", description="Inicio: only open (Created) requests; sellers always get only those"),
    since: Optional[str] = Query(
        None, title="since", description="Inicio window: requests from this Mexico day (YYYY-MM-DD) on, at most 30 days back")
):
    check_group_scope(request, group_id)
    try:
        part_requests = partRequestService.find_grouped(
            group_id,
            group_role,
            creator_group,
            vehicle_model,
            vehicle_id,
            created_at,
            search_argument,
            page,
            limit,
            state=state,
            open_only=bool(open_only),
            since=since,
        )

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(part_requests))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/grouped/counts", response_description="Inicio filter chip counts for a group", tags=["PartRequest"])
def find_grouped_counts(
    request: Request,
    group_id: str = Query(..., title="group_id"),
    group_role: str = Query(..., title="group_role", description="1 buyer, 2 seller"),
    since: Optional[str] = Query(None, title="since", description="Inicio window start, Mexico day YYYY-MM-DD"),
):
    check_group_scope(request, group_id)
    try:
        counts = partRequestService.count_grouped_states(group_id, group_role, since=since)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(counts))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/grouped/shortcuts", response_description="Inicio search sheet: open cars and buyer shops", tags=["PartRequest"])
def find_search_shortcuts(
    request: Request,
    group_id: str = Query(..., title="group_id"),
    group_role: str = Query(..., title="group_role", description="1 buyer, 2 seller"),
):
    check_group_scope(request, group_id)
    try:
        shortcuts = partRequestService.search_shortcuts(group_id, group_role)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(shortcuts)))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/unquoted", response_description="open requests the seller hasn't answered yet", tags=["PartRequest"])
def find_unquoted(
    request: Request = None,
    group_id: str = Query(..., title="group_id", description="seller group"),
    limit: Optional[int] = Query(200, ge=1, le=200, title="limit"),
):
    try:
        from app.dependencies.group_auth import assert_read_group_access

        if request is not None:
            assert_read_group_access(request, group_id)
        response = partRequestService.find_unquoted_for_seller(group_id, limit=limit)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/turn-days", response_description="days with open turns for a seller, with what is left to quote", tags=["PartRequest"])
def find_open_turn_days(
    request: Request = None,
    seller_group_id: Optional[str] = Query(None, title="seller_group_id", description="seller group"),
    tz: Optional[str] = Query(None, description="IANA time zone of the seller; defaults to America/Mexico_City"),
):
    try:
        from app.dependencies.group_auth import assert_read_group_access

        if not seller_group_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="seller_group_id is required")
        if request is not None:
            assert_read_group_access(request, seller_group_id)
        response = partRequestService.find_open_turn_days(seller_group_id, tz, datetime.now(timezone.utc))
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/vehicles-available-in-requests", tags=["PartRequest"])
def vehicles_available_in_requests(
    request: Request = None,
    group_id: Optional[str] = Query(None, title="group_id", description=""),
    group_role: Optional[str] = Query(
        None, title="group_role", description="current logged in role")
):
    try:
        if request is not None:
            if group_id and str(group_id).strip():
                assert_read_group_access(request, group_id)
            else:
                assert_read_any_group_access(
                    request,
                    [],
                    detail="Debes indicar una tienda para consultar vehículos.",
                )
        vehicle_ids = partRequestService.find_distinct_vehicle_ids_in_requests(
            group_id,
            group_role,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response({"vehicleIds": vehicle_ids}),
        )
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/group/group-by-parent", response_description="part requests grouped by parent_request_uid", tags=["PartRequest"])
def find_grouped_by_parent_request_uid(
    request: Request = None,
    creator_group_id: Optional[str] = Query(None, title="creator_group_id"),
    seller_group_id: Optional[str] = Query(None, title="seller_group_id"),
    part_request_status: Optional[str] = Query(None, title="part_request_status"),
    specific_order_uid: Optional[str] = Query(None, title="specific_order_uid"),
    created_from: Optional[str] = Query(None, description="ISO instant, inclusive: start of the day to list"),
    created_to: Optional[str] = Query(None, description="ISO instant, exclusive: end of the day to list"),
):
    try:
        from app.dependencies.group_auth import assert_read_any_group_access

        try:
            window_from = datetime.fromisoformat(created_from) if created_from else None
            window_to = datetime.fromisoformat(created_to) if created_to else None
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="created_from / created_to must be ISO dates")

        scoped_groups = [g for g in (creator_group_id, seller_group_id) if g and str(g).strip()]
        clean_specific_uid = str(specific_order_uid).strip() if specific_order_uid else ""
        if request is not None:
            if scoped_groups:
                assert_read_any_group_access(request, scoped_groups)
            elif not clean_specific_uid:
                assert_read_any_group_access(
                    request,
                    [],
                    detail="Debes indicar una tienda o solicitud específica.",
                )

        results = partRequestService.find_grouped_by_parent_request_uid(
            creator_group_id,
            seller_group_id,
            part_request_status,
            specific_order_uid,
            created_from=window_from,
            created_to=window_to,
        )

        if request is not None and not scoped_groups and results:
            for batch in results:
                if not isinstance(batch, dict):
                    continue
                b_groups = []
                b_uids = []
                if batch.get("creator_group_id"):
                    b_groups.append(batch.get("creator_group_id"))
                if batch.get("creatorGroup"):
                    b_groups.append(batch.get("creatorGroup"))
                b_sellers = []
                for pr in (batch.get("part_requests") or []):
                    if not isinstance(pr, dict):
                        continue
                    if pr.get("creatorGroup"):
                        b_groups.append(pr.get("creatorGroup"))
                    if pr.get("commissioner_group"):
                        b_groups.append(pr.get("commissioner_group"))
                    for s in (pr.get("subscribedSellers") or []):
                        b_groups.append(s)
                        if s:
                            b_sellers.append(s)
                    for f in (pr.get("subscribedFollowers") or []):
                        b_groups.append(f)
                    if pr.get("creatorUser"):
                        b_uids.append(pr.get("creatorUser"))
                if b_sellers:
                    from app.dependencies.associate_auth import linked_callcenter_ids_for_groups
                    b_groups.extend(linked_callcenter_ids_for_groups(b_sellers))
                assert_read_any_group_access(
                    request,
                    b_groups,
                    allowed_uids=b_uids,
                    detail="No tienes acceso a estas solicitudes.",
                )

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(results)))
    except Exception as e:
        return error_json_response(e)



@partRequestRouter.get(
    "/vehicle-requests-with-offers/{vehicle_id}",
    response_description="part requests with offers for a vehicle",
    tags=["PartRequest"],
)
def find_vehicle_requests_with_offers(
    request: Request,
    vehicle_id: str,
    creator_group_id: str = Query(..., title="creator_group_id"),
    offer_owner_group: Optional[str] = Query(None, title="offer_owner_group"),
    part_request_status: Optional[str] = Query(None, title="status"),
    filters: Optional[str] = Query(None, title="filters", description="Filters as a JSON string"),
):
    try:
        import json

        filters_dict: List[Dict[str, Any]] = []
        if filters is not None:
            try:
                filters_dict = json.loads(filters)
            except Exception:
                filters_dict = []

        part_requests_with_offers = partRequestService.find_vehicle_requests_with_offers(
            request,
            vehicle_id,
            creator_group_id,
            offer_owner_group,
            part_request_status,
            filters_dict,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(part_requests_with_offers),
        )
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get(
    "/{part_request_id}/buyer-route",
    response_description="Driving route from the selected store to the buyer",
    dependencies=[Depends(rate_limit_dependency("part_request_buyer_route", limit=30, window_seconds=60, scope="uid"))],
)
def buyer_route(request: Request, part_request_id: str):
    try:
        uid = authz.caller_uid(request)
        gid = authz.selected_group(request)
        grants = authz.effective_grants(uid, gid, request)
        if grant_keys.OFFERS_VIEW_INCOMING not in grants and grant_keys.OFFERS_VIEW_ALL not in grants:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing grant: offers.view_incoming")
        response = partRequestService.get_buyer_route(part_request_id, gid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except (partRequestService.LocationMissing, RouteService.RouteEstimatesUnavailable) as e:
        return JSONResponse(status_code=e.status_code, content={"code": e.code, "error": str(e.detail)})
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/{id}", response_description="Will return the specific part response")
def find_by_id(request: Request, id: str):
    try:
        from app.dependencies.associate_auth import linked_callcenter_ids_for_groups, validate_object_id
        validate_object_id(id, "id")
        response = partRequestService.find_by_id(id, request)
        if isinstance(response, dict):
            authz_snapshot = getattr(getattr(request, "state", None), "_part_request_authz", None)
            raw_sellers = (
                authz_snapshot.get("subscribedSellers")
                if isinstance(authz_snapshot, dict)
                else response.get("subscribedSellers")
            )
            raw_followers = (
                authz_snapshot.get("subscribedFollowers")
                if isinstance(authz_snapshot, dict)
                else response.get("subscribedFollowers")
            )
            item_groups = []
            item_sellers = [s for s in (raw_sellers or []) if s]
            if response.get("creatorGroup"):
                item_groups.append(response.get("creatorGroup"))
            if response.get("commissioner_group"):
                item_groups.append(response.get("commissioner_group"))
            item_groups.extend(item_sellers)
            for f in (raw_followers or []):
                item_groups.append(f)
            if item_sellers:
                item_groups.extend(linked_callcenter_ids_for_groups(item_sellers))
            item_uids = [response.get("creatorUser")] if response.get("creatorUser") else []
            assert_read_any_group_access(
                request,
                item_groups,
                allowed_uids=item_uids,
                detail="No tienes acceso a esta solicitud.",
            )
        response = {
            **response,
            "createdAt": str(response["createdAt"]),
            "updatedAt": str(response["updatedAt"])
        }
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/search/reduced", response_description="Will return the reduced description")
def search(
    request: Request,
    search_argument: Optional[str] = Query(None, title="search_argument"),
    category: Optional[str] = Query(None, title="category"),
    sub_category: Optional[str] = Query(None, title="sub_category"),
    part_type: Optional[str] = Query(None, title="part_type")
):
    try:
        if is_super_admin_request(request):
            raw_gid = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            scoped_group_id = str(raw_gid).strip() if raw_gid and str(raw_gid).strip() else None
        else:
            scoped_group_id = group_auth.require_group_membership_from_header(request)
        reduced_part_requests = partRequestService.search(
            search_argument, category, sub_category, part_type, group_id=scoped_group_id)

        reduced_part_requests = __format_reduced_parts(reduced_part_requests)

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(reduced_part_requests))
    except Exception as e:
        return error_json_response(e)


def __format_reduced_parts(part_requests):
    formatted_part_requests = []
    for part in part_requests:
        part = {
            **part,
            "group_info": {
                **part["group_info"],
                "_id": str(part["group_info"]["_id"])
            }
        }
        formatted_part_requests.append(part)
    return formatted_part_requests


@partRequestRouter.get("/filter/build-filter", response_description="available values for the provided propName")
def build_filter(request: Request, prop_name: Optional[str] = Query(None, title="prop_name")):
    try:
        if is_super_admin_request(request):
            raw_gid = getattr(request.state, "groupSelected", None) or request.headers.get("groupselected")
            scoped_group_id = str(raw_gid).strip() if raw_gid and str(raw_gid).strip() else None
        else:
            scoped_group_id = group_auth.require_group_membership_from_header(request)
        filter_options = partRequestService.build_filter(prop_name, group_id=scoped_group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(filter_options))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.get("/sibling-requests-with-offers/{parent_request_uid}", response_description="part request with offers")
def find_sibling_requests_with_offers(
    request: Request,
    parent_request_uid: str,
    offer_owner_group: Optional[str] = Query(None, title="offer_owner_group"),
    part_request_status: Optional[str] = Query(None, title="status"),
    filters: Optional[str] = Query(None, title="filters", description="Filters as a JSON string")
):
    try:
        filters_dict: List[Dict[str, Any]] = []
        if filters is not None:
            import json
            try:
                filters_dict = json.loads(filters)
            except Exception:
                filters_dict = []

        print(filters_dict)
        part_requests_with_offers = partRequestService.find_sibling_requests_with_offers(request,
            parent_request_uid, offer_owner_group, part_request_status, filters_dict)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(part_requests_with_offers))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.put("", tags=["PartRequest"])
@partRequestRouter.put("/", include_in_schema=False)
def edit_part_request(
    payload: List[PartRequestEdit],
    request: Request,
    # The service also checks every part belongs to this store and the caller to it.
    _group_id: str = Depends(authz.require_grant(grant_keys.REQUESTS_EDIT)),
):
    try:
        # Who changed the part goes in last_change.
        edited_part_request = partRequestService.edit_part_request(
            payload, by=authz.caller_uid(request), group_id=_group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(edited_part_request))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.put("/join_seller_to_part_request", tags=["PartRequest"])
def join_seller_to_part_request(
    request: Request,
    payload=Body(...),
):
    try:
        caller_uid = require_authenticated_uid(request)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payload inválido.")
        specific_order_uid = str(payload.get("specific_order_uid") or "").strip()
        if not specific_order_uid:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="specific_order_uid es requerido.")
        new_seller_group_id = validate_oid(payload.get("new_seller_group_id"), "new_seller_group_id")

        if not is_super_admin_request(request):
            is_self_join = group_auth._safe_user_belongs_to_group(caller_uid, new_seller_group_id)
            if not is_self_join:
                matching_docs = list(
                    partRequestService.partRequestRepository.find(
                        {"specific_order_uid": specific_order_uid, "removed": {"$exists": False}},
                        None,
                    )
                )
                if not matching_docs:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="No tienes permiso para agregar tiendas a esta solicitud.",
                    )
                for doc in matching_docs:
                    if not isinstance(doc, dict):
                        continue
                    assert_any_group_membership(
                        request,
                        [doc.get("creatorGroup"), doc.get("commissioner_group")],
                        detail="No tienes permiso para agregar tiendas a esta solicitud.",
                    )

        edited_part_request = partRequestService.join_seller_to_part_request(
            specific_order_uid, new_seller_group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(edited_part_request))
    except HTTPException as e:
        return error_json_response(e)


@partRequestRouter.post("/{part_request_id}/close", description="The buyer closes a request", tags=["PartRequest"])
def close_part_request(
    request: Request,
    part_request_id: str,
    # Closing a request edits it; the service also checks the request belongs to this store and the caller to it.
    _group_id: str = Depends(authz.require_grant(grant_keys.REQUESTS_EDIT)),
):
    try:
        response = partRequestService.close_part_request(part_request_id, authz.caller_uid(request), _group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.post(
    "/{part_request_id}/remove",
    description="The buyer removes one part; its offers are archived and the stores that quoted it are notified",
    tags=["PartRequest"],
)
def remove_part_request(
    request: Request,
    part_request_id: str,
    # Removing a part edits the request; the service also checks the part belongs to this store and the caller to it.
    _group_id: str = Depends(authz.require_grant(grant_keys.REQUESTS_EDIT)),
):
    try:
        response = partRemovalService.remove(part_request_id, authz.caller_uid(request), _group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@partRequestRouter.post(
    "/{part_request_id}/send-reminder",
    tags=["PartRequest"],
    dependencies=[Depends(rate_limit_dependency("part_request_send_reminder", limit=10, window_seconds=60, scope="uid"))],
)
def send_seller_reminder(request: Request, part_request_id: str, payload=Body(...)):
    try:
        part_request_id = validate_object_id(part_request_id, "part_request_id")
        group_selected = group_auth.require_group_membership_from_header(request)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payload inválido.")
        raw_pending = payload.get("pending_group_ids")
        if raw_pending is None:
            pending_group_ids = []
        elif isinstance(raw_pending, list):
            pending_group_ids = raw_pending
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="pending_group_ids debe ser una lista.")
        sent = partRequestService.send_seller_reminder(
            part_request_id,
            pending_group_ids,
            store_name="",
            caller_group_id=group_selected,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response({"sent": sent}),
        )
    except Exception as e:
        return error_json_response(e)