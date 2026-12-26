import logging
import os
from contextlib import asynccontextmanager

from fastapi import HTTPException
from app.routers import UserRouter as userRouter
from app.routers import RolesRouter as rolesRouter
from app.routers import CensusRouter as censusRouter
from app.routers import NetworkRouter as networkRouter
from app.routers import GroupRouter as groupRouter
from app.routers import ListsRouter as listRouter
from app.routers import GroupCarRouter as groupCarRouter
from app.routers import PartRequestRouter as partRequestRouter
from app.routers import OfferRouter as offerRouter
from app.routers import BrandRouter as brandRouter
from app.routers import GuaranteeRouter as guaranteeRouter
from app.routers import PhotoRouter as photoRouter
from app.routers import OrderRouter as orderRouter
from app.routers import ChatRouter as chatRouter
from app.routers import WhatsappRouter as whatsAppRouter
from app.routers import InviteRouter as inviteRouter
from app.routers import PartRequestInviteRouter as partRequestInviteRouter
from app.routers import TeamMemberInviteRouter as teamMemberInviteRouter
from app.routers import UserRolesRouter as userRolesRouter
from app.routers import CallCenterConnectionRouter as callCenterConnectionRouter
from app.routers import CallCenterRouter as callCenterRouter
from app.routers import CallCenterManagementListRouter as callCenterManagementListRouter
from app.routers import CommissionerRoutes as commissionerRoutes
from app.routers import CommissionerInviteRoutes as commissionerInviteRoutes
from app.routers import CommissionerFilterRoutes as commissionerFilterRoutes
from app.routers import AcesVehiclesRoutes as acesVehiclesRoutes
from app.routers import PreloadedFiltersRoutes as preloadedFiltersRoutes
from app.routers import RequestStatusByGroupRoutes as RequestStatusByGroupRoutes
from app.routers import VehiculoRouter as vehiculoRouter
from app.routers import EstandarizadorRouter as estandarizadorRouter
from app.routers import GroupConfigRouter as groupConfigRouter
from app.routers import CategoriasRouter as categoriasRouter
from app.routers import PendingCartRouter as pendingCartRouter
from app.routers import DeliveryRouter as deliveryRouter
from app.routers import AdminRouter as adminRouter
from app.routers import MostradorFolioRouter as mostradorFolioRouter
from app.routers import RelationshipRouter as relationshipRouter
from app.routers import PushRouter as pushRouter
from app.routers import NotificationRouter as notificationRouter
from app.routers import WhatsappLinksRouter as whatsappLinksRouter
from app.routers import WhatsappUsageRouter as whatsappUsageRouter
from app.routers import AdminWhatsappUsageRouter as adminWhatsappUsageRouter
from app.routers import SellerReachRouter as sellerReachRouter
from app.routers import AdminSellerReachRouter as adminSellerReachRouter
from app.routers import ActivityRouter as activityRouter
from app.routers import AdminActivityRouter as adminActivityRouter
from app.routers import MeRouter as meRouter


import app.utils.firebase_admin

from fastapi.middleware.cors import CORSMiddleware
from fastapi import FastAPI, Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from app.middleware.auth_middleware import verify_token
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder

_IS_PROD = os.getenv("ENVIRONMENT", "").lower() in ("production", "prod") or os.getenv(
    "RAILWAY_ENVIRONMENT", ""
).lower() == "production"
logger = logging.getLogger(__name__)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def _log_missing_grant_keys():
    """Grant keys checked by code must exist in the `grants` collection (scripts/seed_grants.py)."""
    try:
        from app.services.authz import missing_catalog_keys

        missing = missing_catalog_keys()
        if missing:
            print(f"ERROR: grant keys missing from the grants collection: {sorted(missing)}")
    except Exception as exc:  # never block startup on this check
        print(f"WARNING: could not check grant catalog: {exc}")


def _init_whatsapp_usage():
    try:
        from app.repositories import WhatsappUsageRepository as usage_repo

        usage_repo.ensure_indexes()
        usage_repo.seed_normal_tier()
    except Exception as exc:  # never block startup on usage-limit setup
        print(f"WARNING: could not init whatsapp usage limits: {exc}")


def _init_notification_outbox():
    try:
        from app.repositories import NotificationRepository as notifications_repo

        notifications_repo.ensure_outbox_index()
    except Exception as exc:  # never block startup on this index
        print(f"WARNING: could not init notification outbox index: {exc}")


def _init_pickup_codes():
    try:
        from app.repositories import PickupCodeRepository as pickup_codes_repo

        pickup_codes_repo.ensure_indexes()
    except Exception as exc:  # never block startup on this index
        print(f"WARNING: could not init pickup code index: {exc}")


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    from app.routers.WhatsappRouter import inbound_service

    from app.services import notification_dispatcher

    inbound_service.start_intake_recovery()
    _init_notification_outbox()
    notification_dispatcher.start()
    _log_missing_grant_keys()
    _init_whatsapp_usage()
    _init_pickup_codes()
    try:
        yield
    finally:
        inbound_service.stop_intake_recovery()
        notification_dispatcher.stop()


app = FastAPI(
    docs_url=None if _IS_PROD else "/docs",
    redoc_url=None if _IS_PROD else "/redoc",
    openapi_url=None if _IS_PROD else "/openapi.json",
    lifespan=app_lifespan,
)


@app.get("/health", tags=["Health"])
async def healthcheck():
    return {"status": "ok"}


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException):
    if exc.status_code >= 500:
        merged_headers = {**(exc.headers or {}), **_SECURITY_HEADERS}
        if _IS_PROD:
            logger.error(
                "Masked 5xx HTTPException (%s): %s",
                exc.status_code,
                exc.detail,
                exc_info=exc,
            )
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": "Internal server error"},
                headers=merged_headers,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=merged_headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    logger.exception("Unhandled exception: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
        headers=_SECURITY_HEADERS,
    )


@app.exception_handler(RequestValidationError)
async def part_request_body_validation_handler(
    request: Request, exc: RequestValidationError
):
    path = request.url.path.rstrip("/")
    if path == "/partRequest" and request.method in ("POST", "PUT"):
        return JSONResponse(
            status_code=400,
            content={"detail": jsonable_encoder(exc.errors())},
        )
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(exc.errors())},
    )

# Add a middleware to verify all protected routes


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    public_paths = ["/health"]
    if not _IS_PROD:
        public_paths.extend(["/docs", "/redoc", "/openapi.json"])

    # Prefix-based public paths (delivery invite pages + public/guest mostrador views)
    public_prefixes = [
        "/delivery-invite/",
        "/mostrador/public/",
        "/mostrador/tube/",
        "/delivery/guest-orders",
        "/delivery/guest-notifications",
    ]

    # Guest delivery flow — X-Guest-Token replaces Firebase auth on these paths
    guest_token_paths = frozenset({
        "/order/change-status",
        "/delivery/confirm-pickup",
        "/delivery/report-failed",
        "/delivery/route-legs",
        "/photo/guest",
    })

    path = request.url.path

    if path in public_paths:
        return await call_next(request)

    # Meta verifies this URL with a GET, then posts webhook events. No Firebase token.
    if path.rstrip("/") == "/whatsAppMessage/inbound":
        return await call_next(request)

    if any(path.startswith(prefix) for prefix in public_prefixes):
        return await call_next(request)

    if path in guest_token_paths and request.headers.get("X-Guest-Token"):
        return await call_next(request)

    try:
        await verify_token(request)
        response = await call_next(request)
        return response
    except HTTPException as e:
        if e.status_code >= 500 and _IS_PROD:
            logger.error(
                "Masked 5xx auth middleware HTTPException (%s): %s",
                e.status_code,
                e.detail,
                exc_info=e,
            )
            return JSONResponse(
                status_code=e.status_code,
                content={"detail": "Internal server error"},
            )
        return JSONResponse(
            status_code=e.status_code,
            content={"detail": str(e.detail)}
        )

CORS_EASSYMO_ORIGINS = [
    "https://www.eassymo.mx",
    "https://eassymo.mx",
    "https://www.eassymo.com",
    "https://eassymo.com",
]
CORS_DEV_ORIGINS = [
    "https://eassymo-2-0-client.vercel.app",
    "https://eassymo-2-0-client-git-dev-eassymos-projects.vercel.app",
]

CORS_LOCALHOST_REGEX = r"https?://(localhost|127\.0\.0\.1)(:\d+)?$"
CORS_EASSYMO_REGEX = r"https://(www\.)?eassymo\.(mx|com)$"


def _cors_config(is_prod: bool):
    if is_prod:
        return list(CORS_EASSYMO_ORIGINS), CORS_EASSYMO_REGEX
    return (
        list(CORS_EASSYMO_ORIGINS) + list(CORS_DEV_ORIGINS),
        rf"({CORS_LOCALHOST_REGEX})|({CORS_EASSYMO_REGEX})",
    )


CORS_ALLOW_ORIGINS, CORS_ORIGIN_REGEX = _cors_config(_IS_PROD)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for key, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response

# Railway terminates TLS and connects over HTTP. Trust X-Forwarded-Proto so
# slash redirects keep https instead of dropping to http. Added last so it
# runs before CORS and routing.
app.add_middleware(
    ProxyHeadersMiddleware,
    trusted_hosts=os.getenv("FORWARDED_ALLOW_IPS", "*"),
)

app.include_router(userRouter.userRouter)
app.include_router(rolesRouter.rolesRouter)
app.include_router(censusRouter.censusRouter)
app.include_router(networkRouter.networkRouter)
app.include_router(groupRouter.groupRouter)
app.include_router(whatsappLinksRouter.whatsappLinksRouter)
app.include_router(whatsappUsageRouter.whatsappUsageRouter)
app.include_router(adminWhatsappUsageRouter.adminWhatsappUsageRouter)
app.include_router(sellerReachRouter.sellerReachRouter)
app.include_router(adminSellerReachRouter.adminSellerReachRouter)
app.include_router(listRouter.listRouter)
app.include_router(groupCarRouter.groupCarRouter)
app.include_router(partRequestRouter.partRequestRouter)
app.include_router(offerRouter.offerRouter)
app.include_router(brandRouter.brandRouter)
app.include_router(guaranteeRouter.guaranteeRouter)
app.include_router(photoRouter.photoRouter)
app.include_router(orderRouter.orderRouter)
app.include_router(chatRouter.chatRouter)
app.include_router(whatsAppRouter.whatsAppRouter)
app.include_router(inviteRouter.inviteRouter)
app.include_router(partRequestInviteRouter.partRequestInviteRouter)
app.include_router(teamMemberInviteRouter.teamMemberInviteRouter)
app.include_router(userRolesRouter.userRolesRouter)
app.include_router(callCenterConnectionRouter.callCenterConnectionRouter)
app.include_router(callCenterRouter.callCenterRouter)
app.include_router(callCenterManagementListRouter.callCenterManagementListRouter)
app.include_router(commissionerRoutes.commissionerRouter)
app.include_router(commissionerInviteRoutes.commissionerInviteRouter)
app.include_router(commissionerFilterRoutes.commisionerFilterRouter)
app.include_router(acesVehiclesRoutes.AcesVehiclesRouter)
app.include_router(preloadedFiltersRoutes.preloadedFiltersRouter)
app.include_router(RequestStatusByGroupRoutes.requestStatusByGroupRouter)
app.include_router(vehiculoRouter.vehiculoRouter)
app.include_router(estandarizadorRouter.estandarizadorRouter)
app.include_router(groupConfigRouter.groupConfigRouter)
app.include_router(categoriasRouter.categoriasRouter)
app.include_router(pendingCartRouter.pendingCartRouter)
app.include_router(deliveryRouter.deliveryRouter)
app.include_router(adminRouter.adminRouter)
app.include_router(relationshipRouter.relationshipRouter)
app.include_router(mostradorFolioRouter.mostradorRouter)
app.include_router(pushRouter.pushRouter)
app.include_router(notificationRouter.notificationRouter)
app.include_router(activityRouter.activityRouter)
app.include_router(adminActivityRouter.adminActivityRouter)
app.include_router(meRouter.meRouter)