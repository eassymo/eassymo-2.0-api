import math
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.dependencies import group_auth
from app.dependencies.associate_auth import exc_detail, validate_object_id
from app.services import CommissionerService as commissionerService
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response

commissionerRouter = APIRouter(prefix="/commissioner")


@commissionerRouter.get("/{commissioner_id}/offers")
def find_offers(
    request: Request,
    commissioner_id: str,
    min_price: Optional[float] = Query(title="min_price", default=None),
    max_price: Optional[float] = Query(title="max_price", default=None),
    from_date: Optional[str] = Query(title="from_date", default=None),
    to_date: Optional[str] = Query(title="to_date", default=None),
    offer_status: Optional[str] = Query(title="offer_status", default=None),
    search_argument: Optional[str] = Query(title="search_argument", default=None),
):
    try:
        commissioner_id = validate_object_id(commissioner_id, "commissioner_id")
        group_auth.assert_read_group_access(request, commissioner_id)
        response = commissionerService.get_commissioner_offers(
            commissioner_id=commissioner_id,
            min_price=min_price,
            max_price=max_price,
            from_date=from_date,
            to_date=to_date,
            offer_status=offer_status,
            search_argument=search_argument,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=get_unsuccessful_response(exc_detail(e)))


@commissionerRouter.get("/{commissioner_id}/orders")
def find_orders(request: Request, commissioner_id: str):
    try:
        commissioner_id = validate_object_id(commissioner_id, "commissioner_id")
        group_auth.assert_read_group_access(request, commissioner_id)
        response = commissionerService.get_commissioner_orders(commissioner_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=get_unsuccessful_response(exc_detail(e)))


@commissionerRouter.post("/accept-offer")
def accept_offer(request: Request, payload=Body(...)):
    try:
        group_selected = group_auth.require_group_membership_from_header(request)
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payload inválido.",
            )
        offer_id = validate_object_id(payload.get("offer_id"), "offer_id")
        raw_price = payload.get("new_price")
        if raw_price is None or isinstance(raw_price, bool):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="new_price es requerido.",
            )
        try:
            new_price = float(raw_price)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="new_price no es válido.",
            )
        if not math.isfinite(new_price) or new_price <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="new_price no es válido.",
            )

        user_token = None
        authorization = request.headers.get("Authorization")
        if authorization and authorization.startswith("Bearer "):
            user_token = authorization.replace("Bearer ", "")

        response = commissionerService.accept_commissioner_offer(
            offer_id,
            user_token=user_token,
            group_selected=group_selected,
            new_price=new_price,
        )

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))

    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=get_unsuccessful_response(exc_detail(e)))
