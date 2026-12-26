from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Depends, HTTPException, status as http_status, Query, Request
from bson import ObjectId
from app.authz import grant_keys
from app.dependencies import associate_auth
from app.dependencies.group_auth import (
    _safe_user_belongs_to_group,
    assert_read_any_group_access,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.dependencies.group_scope import check_request_offers_scope
from app.services import authz
from app.schemas.Offer import Offer
from app.services import OfferService as offerService
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response
from fastapi.encoders import jsonable_encoder
from typing import Optional

offerRouter = APIRouter(prefix="/offer")


def _assert_read_group_or_callcenter_access(request: Request, group_id: str) -> None:
    if is_super_admin_request(request):
        return
    require_authenticated_uid(request)
    try:
        assert_read_group_access(request, group_id)
        return
    except HTTPException as exc:
        if exc.status_code != http_status.HTTP_403_FORBIDDEN:
            raise
        caller_uid = require_authenticated_uid(request)
        selected_gid = offerService._selected_group_id(request)
        if (
            selected_gid
            and selected_gid != group_id
            and _safe_user_belongs_to_group(caller_uid, selected_gid)
            and associate_auth.assert_callcenter_manages_store(selected_gid, group_id)
        ):
            return
        raise


@offerRouter.post("", description="Creation of an offer for a request", tags=["Offers"])
@offerRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: Offer = Body(...)):
    try:
        user_token = None
        authorization = request.headers.get("Authorization")
        if authorization and authorization.startswith("Bearer "):
            user_token = authorization.replace("Bearer ", "")

        response = offerService.insert(payload, user_token, request=request)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/find_by_request_id_and_group", description="Get a specific offer for a request", tags=["Offers"])
def find_by_id(request: Request, part_request_id: str = Query(None, title="part_request_id",
                                            description="The id of the offer"),
               group_id: str = Query(None, title="group_id",
                                     description="The id of the group")):
    try:
        response = offerService.find_by_request_id_and_group(
            request, part_request_id, group_id, enforce_auth=True
        )
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


_ALLOWED_BUILD_FILTER_PROPS = frozenset({"group", "car"})


@offerRouter.get("/build-filters", description="Get the filter options for a specific prop name", tags=["Offers"])
def build_filters(
    request: Request,
    prop_name: str = Query(None, title="prop_name")
):
    try:
        if not is_super_admin_request(request):
            require_authenticated_uid(request)
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Solo super administradores pueden consultar filtros globales.",
            )
        cleaned_prop = (prop_name or "").strip()
        if cleaned_prop not in _ALLOWED_BUILD_FILTER_PROPS:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="prop_name inválido. Valores permitidos: group, car.",
            )
        response = offerService.build_filters(cleaned_prop)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("", description="General offer get service", tags=["Offers"])
@offerRouter.get("/", include_in_schema=False)
def find(
    request: Request,
    car_models: str = Query(None, title="car_models"),
    group_ids: str = Query(None, title="group_ids")
):
    try:
        if not is_super_admin_request(request):
            require_authenticated_uid(request)
        parsed_gids = [g.strip() for g in (group_ids or "").split(",") if g.strip()]
        if not parsed_gids:
            raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="group_ids es requerido.")
        validated_gids = [validate_oid(gid, "group_id") for gid in parsed_gids]
        for gid in validated_gids:
            assert_read_group_access(request, gid)
        response = offerService.find_specific(car_models, ",".join(validated_gids))
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/offers-by-groups/{request_id}", description="Get offers by groups", tags=["Offers"])
def get_offers_by_groups(request: Request, request_id: str):
    check_request_offers_scope(request, request_id)
    try:
        response = offerService.find_request_offers_by_groups(request_id)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.put("/edit-offer/{offer_uid}", description="Edit an offer", tags=["Offers"])
def edit_offer(request: Request, offer_uid: str, payload: Offer = Body(...)):
    try:
        response = offerService.edit_offer(offer_uid, payload, request=request)
        serialized_response = jsonable_encoder(response)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(serialized_response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/by-group/{group_id}", description="Aggregated offers for a group (seller + buyer)", tags=["Offers"])
def find_by_group(
    request: Request,
    group_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    role: Optional[str] = Query(None, description="buyer or seller"),
    status: Optional[str] = Query(None),
):
    try:
        group_id = validate_oid(group_id, "group_id")
        _assert_read_group_or_callcenter_access(request, group_id)
        response = offerService.find_by_group(
            group_id,
            page=page,
            page_size=page_size,
            role=role,
            status=status,
        )
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/withdrawn", description="The store's withdrawn offers on one part, newest first", tags=["Offers"])
def list_withdrawn_offers(part_request_id: str = Query(..., title="part_request_id"),
                          group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferWithdrawalService

        response = OfferWithdrawalService.list_withdrawn(part_request_id, group_id)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/{offer_id}/withdraw", description="The store takes back one of its offers (archived, never deleted)",
                  tags=["Offers"])
def withdraw_offer(request: Request, offer_id: str, group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferWithdrawalService

        response = OfferWithdrawalService.withdraw(offer_id, authz.caller_uid(request), group_id)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/{offer_id}/restore", description="Undo withdrawing a draft offer",
                  tags=["Offers"])
def restore_offer(request: Request, offer_id: str, group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferWithdrawalService

        response = OfferWithdrawalService.restore(offer_id, authz.caller_uid(request), group_id)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/{offer_id}/confirm-current", description="The store says its offer still stands after the buyer "
                  "changed the part (clears before_change)", tags=["Offers"])
def confirm_offer_current(request: Request, offer_id: str,
                          group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferChangeService

        response = OfferChangeService.confirm_current(offer_id, authz.caller_uid(request), group_id)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/{id}", description="Find an offer by id", tags=["Offers"])
def find_offer_by_id(request: Request, id: str):
    try:
        id = validate_oid(id, "id")
        super_admin = is_super_admin_request(request)
        caller_uid = None if super_admin else require_authenticated_uid(request)
        response = offerService.find_offer_by_id(id)
        offer_group_id = response.get("group_id") if isinstance(response, dict) else None
        cc_id = offerService._extract_group_ref_id(
            response.get("call_center_that_posted_offer") if isinstance(response, dict) else None
        )
        pr_creator_group = None
        pr_comm_group = None
        req_id = response.get("request_id") if isinstance(response, dict) else None
        if req_id and ObjectId.is_valid(str(req_id)):
            pr_doc = offerService.partRequestRepository.find_one_by_id(str(req_id))
            if isinstance(pr_doc, dict):
                pr_creator_group = pr_doc.get("creatorGroup")
                pr_comm_group = pr_doc.get("commissioner_group")
        assert_read_any_group_access(
            request,
            [
                offer_group_id,
                cc_id,
                pr_creator_group,
                pr_comm_group,
            ],
            detail="No tienes acceso a esta oferta.",
        )
        if not super_admin and caller_uid and isinstance(response, dict):
            is_seller_or_cc_or_comm = any(
                gid and _safe_user_belongs_to_group(caller_uid, str(gid))
                for gid in (offer_group_id, cc_id, pr_comm_group)
            )
            is_buyer_only = bool(
                pr_creator_group
                and _safe_user_belongs_to_group(caller_uid, str(pr_creator_group))
                and not is_seller_or_cc_or_comm
            )
            if is_buyer_only:
                has_comm = bool(pr_comm_group and str(pr_comm_group).strip())
                offer_status = offerService._status_value(response.get("status"))
                hidden = {
                    offerService.OfferStatus.pending_changes.value,
                    offerService.OfferStatus.no_inventory.value,
                }
                if not has_comm:
                    hidden.add(offerService.OfferStatus.pending_approval.value)
                if (
                    offer_status in hidden
                    or offerService._is_rejected_callcenter_offer(response)
                ):
                    raise HTTPException(
                        status_code=http_status.HTTP_403_FORBIDDEN,
                        detail="No tienes acceso a esta oferta.",
                    )
                offerService.redact_buyer_callcenter_fields(response)
                if has_comm:
                    offerService._redact_buyer_commissioner_offer_dict(response)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/change-offer-status", tags=["Offers"])
def change_offer_status(request: Request, payload=Body(...)):
    try:
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Payload inválido.",
            )
        for key in ("request_id", "offer_id", "status"):
            if not payload.get(key):
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail=f"{key} es requerido.",
                )
        request_id = validate_oid(payload["request_id"], "request_id")
        offer_id = validate_oid(payload["offer_id"], "offer_id")
        new_status = payload["status"]
        if not isinstance(new_status, str):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="status debe ser texto.",
            )

        user_token = None
        authorization = request.headers.get("Authorization")
        if authorization and authorization.startswith("Bearer "):
            user_token = authorization.replace("Bearer ", "")

        response = offerService.change_offer_status(
            request_id=request_id,
            offer_id=offer_id,
            status=new_status,
            user_token=user_token,
            request=request,
        )
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/ranked-offers", tags=["Offers"])
def ranked_offers(request: Request, payload=Body(...)):
    try:
        raw_req_id = payload.get("request_id") if isinstance(payload, dict) else None
        request_id = validate_oid(raw_req_id, "request_id")
        if not is_super_admin_request(request):
            require_authenticated_uid(request)
            check_request_offers_scope(request, request_id)
        response = offerService.get_ranked_offers(request_id)
        return JSONResponse(status_code=http_status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)
