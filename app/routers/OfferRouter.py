from fastapi.responses import JSONResponse
from fastapi import APIRouter, Body, Depends, status, Query, Request
from app.authz import grant_keys
from app.dependencies.group_scope import check_request_offers_scope
from app.services import authz
from app.schemas.Offer import Offer
from app.services import OfferService as offerService
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response
from fastapi.encoders import jsonable_encoder
from typing import Optional

offerRouter = APIRouter(prefix="/offer")


@offerRouter.post("", description="Creation of an offer for a request", tags=["Offers"])
@offerRouter.post("/", include_in_schema=False)
def insert(request: Request, payload: Offer = Body(...)):
    try:
        user_token = None
        authorization = request.headers.get("Authorization")
        if authorization and authorization.startswith("Bearer "):
            user_token = authorization.replace("Bearer ", "")

        response = offerService.insert(payload, user_token, request=request)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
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
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/build-filters", description="Get the filter options for a specific prop name", tags=["Offers"])
def build_filters(
    prop_name: str = Query(None, title="prop_name")
):
    try:
        response = offerService.build_filters(prop_name)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("", description="General offer get service", tags=["Offers"])
@offerRouter.get("/", include_in_schema=False)
def find(
    car_models: str = Query(None, title="car_models"),
    group_ids: str = Query(None, title="group_ids")
):
    try:
        response = offerService.find_specific(car_models, group_ids)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/offers-by-groups/{request_id}", description="Get offers by groups", tags=["Offers"])
def get_offers_by_groups(request: Request, request_id: str):
    check_request_offers_scope(request, request_id)
    try:
        response = offerService.find_request_offers_by_groups(request_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.put("/edit-offer/{offer_uid}", description="Edit an offer", tags=["Offers"])
def edit_offer(request: Request, offer_uid: str, payload: Offer = Body(...)):
    try:
        response = offerService.edit_offer(offer_uid, payload, request=request)
        serialized_response = jsonable_encoder(response)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(serialized_response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/by-group/{group_id}", description="Aggregated offers for a group (seller + buyer)", tags=["Offers"])
def find_by_group(
    group_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    role: Optional[str] = Query(None, description="buyer or seller"),
    status: Optional[str] = Query(None),
):
    try:
        response = offerService.find_by_group(
            group_id,
            page=page,
            page_size=page_size,
            role=role,
            status=status,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/withdrawn", description="The store's withdrawn offers on one part, newest first", tags=["Offers"])
def list_withdrawn_offers(part_request_id: str = Query(..., title="part_request_id"),
                          group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferWithdrawalService

        response = OfferWithdrawalService.list_withdrawn(part_request_id, group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/{offer_id}/withdraw", description="The store takes back one of its offers (archived, never deleted)",
                  tags=["Offers"])
def withdraw_offer(request: Request, offer_id: str, group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferWithdrawalService

        response = OfferWithdrawalService.withdraw(offer_id, authz.caller_uid(request), group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/{offer_id}/restore", description="Undo withdrawing a draft offer",
                  tags=["Offers"])
def restore_offer(request: Request, offer_id: str, group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferWithdrawalService

        response = OfferWithdrawalService.restore(offer_id, authz.caller_uid(request), group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/{offer_id}/confirm-current", description="The store says its offer still stands after the buyer "
                  "changed the part (clears before_change)", tags=["Offers"])
def confirm_offer_current(request: Request, offer_id: str,
                          group_id: str = Depends(authz.require_grant(grant_keys.OFFERS_EDIT))):
    try:
        from app.services import OfferChangeService

        response = OfferChangeService.confirm_current(offer_id, authz.caller_uid(request), group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.get("/{id}", description="Find an offer by id", tags=["Offers"])
def find_offer_by_id(id: str):
    try:
        response = offerService.find_offer_by_id(id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/change-offer-status", tags=["Offers"])
def change_offer_status(request: Request, payload=Body(...)):
    try:
        user_token = None
        authorization = request.headers.get("Authorization")
        if authorization and authorization.startswith("Bearer "):
            user_token = authorization.replace("Bearer ", "")

        response = offerService.change_offer_status(
            request_id=payload["request_id"],
            offer_id=payload["offer_id"],
            status=payload["status"],
            user_token=user_token,
            request=request,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)


@offerRouter.post("/ranked-offers", tags=["Offers"])
def ranked_offers(payload=Body(...)):
    try:
        response = offerService.get_ranked_offers(payload["request_id"])
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return error_json_response(e)
