from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, status, Request, Header, UploadFile, Form, Query
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session
from app.config.database import get_mysql_db
from app.schemas.VehiculoPartesSearch import HistoricoBusquedaInput, SearchPartesPaginatorRequest
from app.services import BrandService as brandService
from app.services import GuaranteeService as guaranteeService
from app.services import MostradorFolioService as folioService
from app.services import NotificationService
from app.services import UploadPictureService as uploadPictureService
from app.services import WhatsappFolioThreadService as whatsappThreadService
from app.services.VehiculoPartesService import search_partes_paginator
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_group_membership,
    is_super_admin_request,
    optional_verified_claims,
    require_authenticated_uid,
    require_group_membership_from_header,
    validate_oid,
)
from app.middleware.rate_limit import (
    assert_max_upload_files,
    rate_limit_dependency,
    verify_turnstile_if_enabled,
)
from app.utils.firebase_admin import verify_firebase_token
import logging
from typing import Annotated, List, Optional

mostradorRouter = APIRouter(prefix="/mostrador", tags=["Mostrador"])
logger = logging.getLogger(__name__)


def _err_status(e: Exception) -> int:
    return e.status_code if hasattr(e, "status_code") else status.HTTP_500_INTERNAL_SERVER_ERROR


def _require_valid_folio_id(folio_id: str) -> None:
    if not folio_id or not ObjectId.is_valid(str(folio_id)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="folio_id inválido.")


def _verify_claim_caller_claims(request: Request, data: dict) -> tuple[str, dict]:
    claims = optional_verified_claims(request)
    if not isinstance(claims, dict) or not claims.get("uid"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not authenticated",
        )
    caller_uid = str(claims["uid"])
    claimed_uid = data.get("uid")
    if claimed_uid is not None:
        claimed_uid_str = str(claimed_uid).strip()
        if claimed_uid_str and claimed_uid_str != caller_uid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token uid must match claimed uid",
            )
    return caller_uid, claims


def _verify_claim_caller_uid(request: Request, data: dict) -> str:
    caller_uid, _ = _verify_claim_caller_claims(request, data)
    return caller_uid


def _verify_finish_claim_group(caller_uid: str, data: dict) -> str:
    group_id = str(data.get("group_id") or "").strip()
    if not group_id or not ObjectId.is_valid(group_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="group_id inválido.",
        )
    assert_group_membership(caller_uid, group_id)
    return group_id


def _signed_in_uid(request: Request) -> Optional[str]:
    """Public routes skip the auth middleware: read the caller's token when one is sent.

    A missing or unreadable token means an anonymous guest.
    """
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return None
    try:
        return verify_firebase_token(authorization.removeprefix("Bearer ")).get("uid")
    except ValueError:
        return None


@mostradorRouter.post("", description="Create a Mostrador folio (Solicitud + -> Nueva)")
@mostradorRouter.post("/", include_in_schema=False)
def create(request: Request, data: dict = Body(...), groupselected: str = Header(None)):
    try:
        require_authenticated_uid(request)
        raw_origin = data.get("origin_group_id") if isinstance(data, dict) else None
        clean_origin = str(raw_origin).strip() if raw_origin is not None else ""
        origin_gid = validate_oid(clean_origin or groupselected, "origin_group_id")
        uid = assert_any_group_membership(
            request,
            [origin_gid],
            detail="No tienes permiso para crear folios en esta tienda.",
        )
        data["origin_group_id"] = origin_gid
        response = folioService.create(data, uid, origin_gid)
        return JSONResponse(status_code=status.HTTP_201_CREATED, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get("", description="List folios for the selected group")
@mostradorRouter.get("/", include_in_schema=False)
def list_folios(
    request: Request,
    groupselected: str = Header(None),
    page: Optional[int] = Query(None, ge=1, description="Page number (1-based); used with limit"),
    limit: Optional[int] = Query(None, ge=1, le=100, description="Folios per page; omit to return all"),
    search: Optional[str] = Query(None, description="Case-insensitive match on folio code, customer, vehicle or piece names"),
    hide_assigned: bool = Query(False, description="Leave out this group's folios already assigned to a buyer store"),
):
    try:
        gid = require_group_membership_from_header(request)
        response = folioService.list_for_group(gid, page=page, limit=limit, search=search, hide_assigned=hide_assigned)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get("/orphans", description="List POS folios without a linked Eassymo customer")
def list_orphan_folios(request: Request, groupselected: str = Header(None)):
    try:
        gid = require_group_membership_from_header(request)
        response = folioService.list_orphans(gid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/by-folio/{folio_code}",
    description="Import resolver: load a folio/cart/request by code",
    dependencies=[Depends(rate_limit_dependency("mostrador_by_folio", limit=20, window_seconds=60, scope="uid"))],
)
def get_by_folio(folio_code: str, request: Request):
    try:
        response = folioService.resolve_import_for_request(folio_code, request)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/public/my-folios",
    description="Guest: list folios tied to Firebase-verified phone",
    dependencies=[Depends(rate_limit_dependency("mostrador_public_my_folios", limit=30, window_seconds=60, scope="ip"))],
)
def list_my_folios(request: Request):
    try:
        authorization = request.headers.get("Authorization")
        if not authorization or not authorization.startswith("Bearer "):
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content=get_unsuccessful_response(Exception("Authorization header missing or invalid")),
            )
        token = authorization.replace("Bearer ", "", 1)
        decoded = verify_firebase_token(token)
        phone = decoded.get("phone_number")
        if not phone:
            return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response([]))
        response = folioService.list_by_verified_phone(phone)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except ValueError:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content=get_unsuccessful_response(Exception("Invalid Firebase token")),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/public/redirect-info/{folio_id}",
    description="Public: minimal routing fields for a folio (share link resolution)",
    dependencies=[Depends(rate_limit_dependency("mostrador_public_redirect_info", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def redirect_info(folio_id: str, request: Request):
    try:
        _require_valid_folio_id(folio_id)
        claims = optional_verified_claims(request)
        response = folioService.get_redirect_info_for_claims(folio_id, claims)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/public/{share_token}",
    description="Public/customer folio view by share token",
    dependencies=[Depends(rate_limit_dependency("mostrador_public_view", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def get_public(share_token: str):
    try:
        # Open questions stay visible on the draft. Hiding the link here made
        # the seller's own WhatsApp URL return 404.
        response = folioService.get_by_share_token(
            share_token, require_ready=False, for_customer=True
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/seller-share/{share_token}",
    description="Selling shop: open a draft by share token even when it is not ready",
)
def get_seller_share(share_token: str, request: Request):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.get_for_origin_seller(share_token, caller_uid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/tube/{tube_token}",
    description="Temp-shop restricted tube view by tube token",
    dependencies=[Depends(rate_limit_dependency("mostrador_tube_view", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def get_tube(tube_token: str):
    try:
        response = folioService.get_tube(tube_token)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


# ---- Public (share_token) scoped mutations: usable by a guest customer (no account) ----

@mostradorRouter.post(
    "/public/{share_token}/order",
    description="Guest: order a piece via share token",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_order", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_order(share_token: str, data: dict = Body(...)):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.order_piece(
            folio_id,
            piece_id=data.get("piece_id"),
            option_index=data.get("option_index"),
            delivery_mode=data.get("delivery_mode", "tienda"),
            delivery_address=data.get("delivery_address"),
            delivery_contact=data.get("delivery_contact"),
            allow_when_assigned=True,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.delete(
    "/public/{share_token}/order/{piece_id}",
    description="Guest: remove a piece order via share token",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_unorder", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_unorder(share_token: str, piece_id: str):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.unorder_piece(folio_id, piece_id, allow_when_assigned=True)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/search-parts",
    description="Guest: catalog part search (same intelligence as POS, gated by valid share token)",
    dependencies=[Depends(rate_limit_dependency("mostrador_public_search_parts", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def public_search_parts(
    share_token: str,
    data: dict = Body(...),
    mysql_db: Session = Depends(get_mysql_db),
):
    try:
        folioService.folio_id_for_customer_change(share_token)
        historico = data.get("historicoBusqueda") or {}
        criterio = (historico.get("criterio") or data.get("criterio") or "").strip()
        if not criterio:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=get_unsuccessful_response(ValueError("criterio is required")),
            )
        payload = SearchPartesPaginatorRequest(
            historicoBusqueda=HistoricoBusquedaInput(criterio=criterio),
            page=int(data.get("page") or 0),
            itemsPerPage=int(data.get("itemsPerPage") or 20),
        )
        result = search_partes_paginator(mysql_db, payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(result))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/public/{share_token}/brands",
    description="Guest: brand autocomplete (same catalog as seller offer capture, gated by valid share token)",
    dependencies=[Depends(rate_limit_dependency("mostrador_public_brands", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def public_search_brands(share_token: str, search_param: Optional[str] = None):
    try:
        folioService.folio_id_for_customer_change(share_token)
        response = brandService.find_brand_by_label(search_param)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/public/{share_token}/guarantees",
    description="Guest: guarantee autocomplete (same catalog as seller offer capture, gated by valid share token)",
    dependencies=[Depends(rate_limit_dependency("mostrador_public_guarantees", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def public_search_guarantees(share_token: str, search_param: Optional[str] = None):
    try:
        folioService.folio_id_for_customer_change(share_token)
        response = guaranteeService.find_guarantee_by_label(search_param)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/pieces",
    description="Guest: add a new piece to the folio",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_add_piece", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_add_piece(share_token: str, data: dict = Body(...)):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.add_piece_by_guest(folio_id, data)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.delete(
    "/public/{share_token}/pieces/{piece_id}",
    description="Guest: remove a piece they added",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_remove_piece", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_remove_piece(share_token: str, piece_id: str):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.remove_guest_piece(folio_id, piece_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/pieces/{piece_id}/options",
    description="Guest: manually capture options for a piece",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_piece_options", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_submit_piece_options(share_token: str, piece_id: str, data: dict = Body(...)):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.submit_guest_piece_options(
            folio_id,
            piece_id,
            data.get("options", []),
            shop_id=data.get("shop_id"),
            shop_name=data.get("shop_name"),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/confirm",
    description="Guest: confirm ordered pieces via share token",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_confirm", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_confirm(share_token: str):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.confirm(folio_id, allow_when_assigned=True)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/invite-shop",
    description="Guest: fan out folio to another shop via share token",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_invite_shop", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_invite_shop(share_token: str, request: Request, data: dict = Body(...)):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.invite_shop(
            folio_id,
            group_id=data.get("group_id"),
            name=data.get("name"),
            eassymo=bool(data.get("eassymo", True)),
            visible_piece_ids=data.get("visible_piece_ids"),
            client_origin=folioService._client_origin_from_request(request),
            captured_by_buyer=bool(data.get("captured_by_buyer", False)),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/claim-guest",
    description="Guest: claim an unclaimed folio for this device (no account)",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_claim_guest", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def public_claim_guest(share_token: str, request: Request, data: dict = Body(...)):
    try:
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.claim_guest(
            folio_id,
            guest_device_id=data.get("guest_device_id"),
            caller_uid=_signed_in_uid(request),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/claim-account",
    description="Guest: provision an Eassymo account via share token",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_claim_account", limit=30, window_seconds=60, scope="ip")),
    ],
)
def public_claim_account(share_token: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = _verify_claim_caller_uid(request, data)
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.claim_account(
            folio_id,
            uid=caller_uid,
            name=data.get("name"),
            phone=data.get("phone"),
            group_name=data.get("group_name"),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/create-taller-account",
    description="Guest: create seller shop account without folio reassignment",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_create_taller_account", limit=30, window_seconds=60, scope="ip")),
    ],
)
def public_create_taller_account(share_token: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = _verify_claim_caller_uid(request, data)
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.create_taller_account(
            folio_id,
            uid=caller_uid,
            name=data.get("name"),
            phone=data.get("phone"),
            group_name=data.get("group_name"),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/public/{share_token}/finish-claim",
    description="Guest: finish folio claim after shop-creator-v3 group creation",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_public_finish_claim", limit=30, window_seconds=60, scope="ip")),
    ],
)
def public_finish_claim(share_token: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = _verify_claim_caller_uid(request, data)
        group_id = _verify_finish_claim_group(caller_uid, data)
        folio_id = folioService.folio_id_for_customer_change(share_token)
        response = folioService.finish_claim(
            folio_id,
            uid=caller_uid,
            group_id=group_id,
            account_kind=data.get("account_kind", "buyer"),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(folioService.customer_view(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


# ---- Tube (tube_token) scoped mutations: temp shop quoting / buyer-proxy capture ----

@mostradorRouter.post(
    "/tube/{tube_token}/options",
    description="Temp shop: submit options for a piece via tube token",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_tube_options", limit=30, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def tube_options(tube_token: str, data: dict = Body(...)):
    try:
        folio_id, shop, _ = folioService.folio_and_shop_by_tube_token(tube_token)
        response = folioService.submit_shop_options(
            folio_id,
            piece_id=data.get("piece_id"),
            options=data.get("options", []),
            shop_id=(shop or {}).get("tube_token") or tube_token,
            shop_name=(shop or {}).get("name"),
            captured_by_buyer=bool(data.get("captured_by_buyer", False)),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/tube/{tube_token}/brands",
    description="Temp shop: brand autocomplete (gated by valid tube token)",
    dependencies=[Depends(rate_limit_dependency("mostrador_tube_brands", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def tube_search_brands(tube_token: str, search_param: Optional[str] = None):
    try:
        folioService.require_tube_token(tube_token)
        response = brandService.find_brand_by_label(search_param)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/tube/{tube_token}/guarantees",
    description="Temp shop: guarantee autocomplete (gated by valid tube token)",
    dependencies=[Depends(rate_limit_dependency("mostrador_tube_guarantees", limit=60, window_seconds=60, scope="token_or_ip"))],
)
def tube_search_guarantees(tube_token: str, search_param: Optional[str] = None):
    try:
        folioService.require_tube_token(tube_token)
        response = guaranteeService.find_guarantee_by_label(search_param)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder(response)),
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/tube/{tube_token}/photos",
    description="Temp shop: upload option photos (gated by valid tube token)",
    dependencies=[
        Depends(rate_limit_dependency("mostrador_tube_photos", limit=20, window_seconds=60, scope="token_or_ip")),
        Depends(verify_turnstile_if_enabled),
    ],
)
def tube_upload_photos(
    tube_token: str,
    files: Annotated[List[UploadFile], Form()],
):
    try:
        folioService.require_tube_token(tube_token)
        assert_max_upload_files(files)
        response = uploadPictureService.upload_tube_photos(files, tube_token)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


def _close_review_action(request: Request, folio_id: str, group_id: Optional[str]) -> None:
    """Opening a list, from the notice or anywhere else, settles its «Revisar» in the opener's inbox."""
    user = getattr(request.state, "user", None) or {}
    uid = user.get("uid") if isinstance(user, dict) else None
    if not uid or not group_id:
        return
    try:
        NotificationService.resolve_decisions_for_owner(f"folio:{folio_id}:open", owner=uid, owner_group=group_id)
    except Exception:
        logger.exception("closing the review action of folio %s failed", folio_id)


@mostradorRouter.get("/{folio_id}/for-group", description="Invited Eassymo group: visibility-scoped folio view")
def get_for_group(folio_id: str, request: Request, groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        folio_id = validate_oid(folio_id, "folio_id")
        if not groupselected or not str(groupselected).strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="groupselected is required")
        gid = validate_oid(groupselected, "groupselected")
        if not is_super_admin_request(request):
            assert_group_membership(caller_uid, gid)
        response = folioService.get_for_group(folio_id, gid)
        _close_review_action(request, folio_id, gid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/{folio_id}/whatsapp-thread",
    description="Seller: chronological WhatsApp burst that formed this folio",
)
def get_whatsapp_thread(folio_id: str, request: Request, groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        folio_id = validate_oid(folio_id, "folio_id")
        if not groupselected or not str(groupselected).strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="groupselected is required")
        gid = validate_oid(groupselected, "groupselected")
        if not is_super_admin_request(request):
            assert_group_membership(caller_uid, gid)
        response = whatsappThreadService.get_whatsapp_thread(folio_id, gid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/claim-owner",
    description="Claim an unclaimed folio for the authenticated user's selected group",
)
def claim_owner(folio_id: str, request: Request, groupselected: str = Header(None)):
    try:
        uid = (request.state.user or {}).get("uid") if hasattr(request.state, "user") else None
        name = (request.state.user or {}).get("name") if hasattr(request.state, "user") else None
        phone = (request.state.user or {}).get("phone_number") if hasattr(request.state, "user") else None
        response = folioService.claim_owner(folio_id, uid, groupselected, name, phone)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get("/{folio_id}", description="Get a folio by id")
def get_one(folio_id: str, request: Request, groupselected: Optional[str] = Header(None)):
    try:
        folioService.assert_folio_access(
            request, folio_id, write=False, allow_participant=True, allow_customer=True
        )
        response = folioService.get(folio_id)
        _close_review_action(request, folio_id, groupselected)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.put("/{folio_id}", description="Patch a folio (pieces and/or top-level fields)")
def patch(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.patch_for_seller(folio_id, data, caller_uid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/shop-pieces", description="Origin or invited shop: add a piece while bidding")
def add_shop_piece(folio_id: str, request: Request, data: dict = Body(...), groupselected: str = Header(None)):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_participant=True)
        if groupselected and str(groupselected).strip():
            assert_any_group_membership(
                request,
                [str(groupselected).strip()],
                detail="No perteneces a la tienda seleccionada.",
            )
        response = folioService.add_piece_by_shop(folio_id, groupselected, data)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/group-options", description="Invited Eassymo group: submit options for a piece")
def submit_group_options(folio_id: str, request: Request, data: dict = Body(...), groupselected: str = Header(None)):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_participant=True)
        if groupselected and str(groupselected).strip():
            assert_any_group_membership(
                request,
                [str(groupselected).strip()],
                detail="No perteneces a la tienda seleccionada.",
            )
        response = folioService.submit_group_options(
            folio_id,
            piece_id=data.get("piece_id"),
            options=data.get("options", []),
            group_id=groupselected,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/pieces/{piece_id}/options/{option_index}/confirm",
    description="Participant shop confirms a guest-captured option",
)
def confirm_guest_option(
    folio_id: str,
    piece_id: str,
    option_index: int,
    request: Request,
    groupselected: str = Header(None),
):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_participant=True)
        if groupselected and str(groupselected).strip():
            assert_any_group_membership(
                request,
                [str(groupselected).strip()],
                detail="No perteneces a la tienda seleccionada.",
            )
        response = folioService.confirm_guest_option(
            folio_id,
            piece_id,
            option_index,
            groupselected,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/options", description="A shop submits/updates its options on a piece (Offer Creator)")
def submit_options(folio_id: str, request: Request, data: dict = Body(...), groupselected: str = Header(None)):
    try:
        doc = folioService.assert_folio_access(request, folio_id, write=True, allow_participant=True)
        clean_body_shop = str(data.get("shop_id") or "").strip()
        clean_header_group = str(groupselected or "").strip()
        effective_shop_id = clean_body_shop or clean_header_group
        if not effective_shop_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="shop_id o groupselected requerido.",
            )
        effective_shop_id = validate_oid(effective_shop_id, "shop_id")
        assert_any_group_membership(
            request,
            [doc.get("origin_group_id"), effective_shop_id],
            detail="No tienes permiso para enviar opciones en nombre de esa tienda.",
        )
        response = folioService.submit_shop_options(
            folio_id,
            piece_id=data.get("piece_id"),
            options=data.get("options", []),
            shop_id=effective_shop_id,
            shop_name=data.get("shop_name"),
            captured_by_buyer=bool(data.get("captured_by_buyer", False)),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/invite-shop", description="Invite another shop (or temp shop) to quote a folio")
def invite_shop(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_customer=True)
        response = folioService.invite_shop(
            folio_id,
            group_id=data.get("group_id"),
            name=data.get("name"),
            eassymo=bool(data.get("eassymo", True)),
            visible_piece_ids=data.get("visible_piece_ids"),
            client_origin=folioService._client_origin_from_request(request),
            captured_by_buyer=bool(data.get("captured_by_buyer", False)),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/customer-name",
    description="Seller: store a client name on this draft and its sibling vehicles",
)
def customer_name(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.label_customer_on_folio(
            folio_id, data.get("name"), caller_uid
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/customer-ready",
    description="Seller: let the customer look at this list. Does not open ordering.",
)
def mark_customer_ready(folio_id: str, request: Request, data: dict = Body(default={})):
    try:
        folioService.assert_folio_access(request, folio_id, write=True)
        response = folioService.mark_customer_ready(
            folio_id,
            share_prices=data.get("share_prices"),
            share_codes=data.get("share_codes"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/enable-for-buyer",
    description=(
        "Seller: enable one or more drafts for the buyer. Only a missing year, "
        "make or model blocks a draft; warnings never do."
    ),
)
def enable_for_buyer(request: Request, data: dict = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.enable_for_buyer(
            data.get("folio_ids") or [],
            bool(data.get("acknowledged")),
            caller_uid,
            share_prices=data.get("share_prices"),
            share_codes=data.get("share_codes"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/{folio_id}/move-targets",
    description="Seller: stores this quote can be moved to.",
)
def move_targets(folio_id: str, request: Request):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.move_targets(folio_id, caller_uid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/move-store",
    description="Seller: move a quote that has not been sent to another of their stores.",
)
def move_to_store(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.move_to_store(folio_id, str(data.get("group_id") or ""), caller_uid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.get(
    "/{folio_id}/store-switch",
    description="Seller: the quote's store when the caller works there, to switch to it silently.",
)
def store_switch(folio_id: str, request: Request):
    try:
        caller_uid = require_authenticated_uid(request)
        group = folioService.store_switch_target(folio_id, caller_uid)
        return JSONResponse(
            status_code=status.HTTP_200_OK, content=get_successful_response({"group": group})
        )
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/send-to-customer",
    description=(
        "Seller: enable this quote and its sibling quotes for the buyer and share "
        "one link, in a single call."
    ),
)
def send_to_customer(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.send_to_customer(
            folio_id,
            caller_uid,
            whatsapp_phone=data.get("whatsapp_phone"),
            customer_name=data.get("customer_name"),
            share_prices=data.get("share_prices"),
            share_codes=data.get("share_codes"),
            client_origin=folioService._client_origin_from_request(request),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post(
    "/{folio_id}/order-batch",
    description=(
        "Seller: order one chosen option per piece in a single atomic write. "
        "attempt_id makes a retry safe."
    ),
)
def order_batch(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        response = folioService.order_pieces(
            folio_id,
            caller_uid,
            attempt_id=data.get("attempt_id"),
            picks=data.get("picks") or [],
            delivery=data.get("delivery") or {},
            customer_name=data.get("customer_name"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/share", description="Share a folio with the customer (returns share links + notification)")
def share(folio_id: str, request: Request, data: dict = Body(default={})):
    try:
        folioService.assert_folio_access(request, folio_id, write=True)
        response = folioService.share(
            folio_id,
            customer=data.get("customer"),
            channel=data.get("channel", "whatsapp"),
            whatsapp_phone=data.get("whatsapp_phone"),
            client_origin=folioService._client_origin_from_request(request),
            share_prices=data.get("share_prices"),
            share_codes=data.get("share_codes"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/order", description="Order a piece by choosing one of its options")
def order_piece(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_customer=True)
        response = folioService.order_piece(
            folio_id,
            piece_id=data.get("piece_id"),
            option_index=data.get("option_index"),
            delivery_mode=data.get("delivery_mode", "tienda"),
            delivery_address=data.get("delivery_address"),
            delivery_contact=data.get("delivery_contact"),
            pickup_at=data.get("pickup_at"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.delete("/{folio_id}/order/{piece_id}", description="Remove the order from a piece")
def unorder_piece(folio_id: str, piece_id: str, request: Request):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_customer=True)
        response = folioService.unorder_piece(folio_id, piece_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/confirm", description="Confirm ordered pieces -> create in-person Orders")
def confirm(folio_id: str, request: Request):
    try:
        folioService.assert_folio_access(request, folio_id, write=True, allow_customer=True)
        response = folioService.confirm(folio_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/deliver", description="Mark all ordered pieces as delivered (in-person handoff)")
def deliver_ordered_pieces(folio_id: str, request: Request):
    try:
        folioService.assert_folio_access(request, folio_id, write=True)
        response = folioService.complete_in_person_delivery(folio_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/order/{order_id}/pickup", description="Confirm in-person pickup (signature + received-by)")
def confirm_pickup(order_id: str, request: Request, data: dict = Body(...)):
    try:
        folioService.assert_order_pickup_access(request, order_id)
        response = folioService.confirm_pickup(
            order_id,
            signature_url=data.get("delivery_customer_signature_url"),
            received_by_name=data.get("delivery_received_by_name"),
            pictures=data.get("delivery_pictures_seller"),
            notes=data.get("delivery_notes_seller"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/claim-account", description="Provision an Eassymo taller account for the customer")
def claim_account(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid, claims = _verify_claim_caller_claims(request, data)
        folioService.assert_folio_claimable_by_caller(folio_id, caller_uid, claims=claims)
        response = folioService.claim_account(
            folio_id,
            uid=caller_uid,
            name=data.get("name"),
            phone=data.get("phone"),
            group_name=data.get("group_name"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/create-taller-account", description="Create seller shop account without folio reassignment")
def create_taller_account(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid, claims = _verify_claim_caller_claims(request, data)
        folioService.assert_folio_claimable_by_caller(folio_id, caller_uid, claims=claims)
        response = folioService.create_taller_account(
            folio_id,
            uid=caller_uid,
            name=data.get("name"),
            phone=data.get("phone"),
            group_name=data.get("group_name"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/finish-claim", description="Finish folio claim after shop-creator-v3 group creation")
def finish_claim(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        caller_uid, claims = _verify_claim_caller_claims(request, data)
        _require_valid_folio_id(folio_id)
        group_id = _verify_finish_claim_group(caller_uid, data)
        folioService.assert_folio_claimable_by_caller(
            folio_id,
            caller_uid,
            claims=claims,
            group_id=group_id,
        )
        response = folioService.finish_claim(
            folio_id,
            uid=caller_uid,
            group_id=group_id,
            account_kind=data.get("account_kind", "buyer"),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/link-customer", description="Link an existing Eassymo customer by phone")
def link_customer(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        folioService.assert_folio_access(request, folio_id, write=True)
        response = folioService.link_existing_customer(folio_id, phone=data.get("phone"))
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))


@mostradorRouter.post("/{folio_id}/assign-group", description="Assign folio to a buyer business group and materialize PartRequests")
def assign_group(folio_id: str, request: Request, data: dict = Body(...)):
    try:
        folioService.assert_folio_access(request, folio_id, write=True)
        response = folioService.assign_to_group(
            folio_id,
            group_id=data.get("group_id"),
            with_options=bool(data.get("with_options", True)),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))
    except Exception as e:
        return JSONResponse(status_code=_err_status(e), content=get_unsuccessful_response(e))
