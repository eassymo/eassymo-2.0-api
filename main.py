import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import HTTPException
from app.config.api_surface import (
    ApiSurface,
    is_production_env,
    mounts_admin_routers,
    mounts_public_routers,
    resolve_api_surface,
    runs_background_workers,
)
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

_IS_PROD = is_production_env()
logger = logging.getLogger(__name__)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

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


def _cors_config(is_prod: bool, surface: Optional[ApiSurface] = None):
    if surface == "admin":
        admin_origin = (
            os.getenv("ADMIN_APP_ORIGIN", "https://ops.eassymo.mx").strip().rstrip("/")
            or "https://ops.eassymo.mx"
        )
        if is_prod:
            return [admin_origin], None
        return [admin_origin], CORS_LOCALHOST_REGEX
    if is_prod:
        return list(CORS_EASSYMO_ORIGINS), CORS_EASSYMO_REGEX
    return (
        list(CORS_EASSYMO_ORIGINS) + list(CORS_DEV_ORIGINS),
        rf"({CORS_LOCALHOST_REGEX})|({CORS_EASSYMO_REGEX})",
    )


CORS_ALLOW_ORIGINS, CORS_ORIGIN_REGEX = _cors_config(_IS_PROD)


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


def _make_lifespan(surface: ApiSurface):
    @asynccontextmanager
    async def app_lifespan(_app: FastAPI):
        inbound_service = None
        notification_dispatcher = None
        if runs_background_workers(surface):
            from app.routers.WhatsappRouter import inbound_service as _inbound_service
            from app.services import notification_dispatcher as _notification_dispatcher

            inbound_service = _inbound_service
            notification_dispatcher = _notification_dispatcher
            inbound_service.start_intake_recovery()
            _init_notification_outbox()
            notification_dispatcher.start()
        _log_missing_grant_keys()
        _init_whatsapp_usage()
        _init_pickup_codes()
        try:
            yield
        finally:
            if inbound_service is not None:
                inbound_service.stop_intake_recovery()
            if notification_dispatcher is not None:
                notification_dispatcher.stop()

    return app_lifespan


app_lifespan = _make_lifespan(resolve_api_surface())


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


def build_app(surface: Optional[ApiSurface] = None) -> FastAPI:
    resolved_surface: ApiSurface = (
        resolve_api_surface() if surface is None else surface
    )
    if resolved_surface not in ("public", "admin", "all"):
        raise RuntimeError(
            f"Invalid API_SURFACE={resolved_surface!r}. Expected one of: public, admin, all."
        )
    is_prod = is_production_env()
    if is_prod and resolved_surface == "all":
        raise RuntimeError(
            "API_SURFACE=all is forbidden in production. Set API_SURFACE=public or API_SURFACE=admin."
        )

    application = FastAPI(
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
        lifespan=_make_lifespan(resolved_surface),
    )

    @application.get("/health", tags=["Health"])
    async def healthcheck():
        return {"status": "ok"}

    application.add_exception_handler(HTTPException, http_exception_handler)

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception):
        logger.exception("Unhandled exception: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
            headers=_SECURITY_HEADERS,
        )

    @application.exception_handler(RequestValidationError)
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

    @application.middleware("http")
    async def auth_middleware(request: Request, call_next):
        public_paths = ["/health"]
        if not is_prod:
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

        # On admin surface, verify X-Admin-Internal-Token before calling Firebase verify_token
        # so unauthenticated probes are rejected immediately without touching Firebase Auth.
        if resolved_surface == "admin":
            import hmac as _hmac

            expected_token = os.getenv("ADMIN_INTERNAL_TOKEN", "").strip()
            if is_prod and not expected_token:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Admin internal token not configured"},
                    headers=_SECURITY_HEADERS,
                )
            if expected_token:
                provided_token = (request.headers.get("X-Admin-Internal-Token") or "").strip()
                if not provided_token or not _hmac.compare_digest(provided_token, expected_token):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Invalid or missing admin internal token"},
                        headers=_SECURITY_HEADERS,
                    )

        try:
            await verify_token(request)
            response = await call_next(request)
            return response
        except HTTPException as e:
            if e.status_code >= 500 and is_prod:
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
                content={"detail": str(e.detail)},
            )

    allow_origins, origin_regex = _cors_config(is_prod, resolved_surface)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_origin_regex=origin_regex,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        for key, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response

    # Railway terminates TLS and connects over HTTP. Trust X-Forwarded-Proto so
    # slash redirects keep https instead of dropping to http. Added last so it
    # runs before CORS and routing.
    application.add_middleware(
        ProxyHeadersMiddleware,
        trusted_hosts=os.getenv("FORWARDED_ALLOW_IPS", "*"),
    )

    if mounts_public_routers(resolved_surface):
        application.include_router(userRouter.userRouter)
        application.include_router(rolesRouter.rolesRouter)
        application.include_router(censusRouter.censusRouter)
        application.include_router(networkRouter.networkRouter)
        application.include_router(groupRouter.groupRouter)
        application.include_router(whatsappLinksRouter.whatsappLinksRouter)
        application.include_router(whatsappUsageRouter.whatsappUsageRouter)
        application.include_router(sellerReachRouter.sellerReachRouter)
        application.include_router(listRouter.listRouter)
        application.include_router(groupCarRouter.groupCarRouter)
        application.include_router(partRequestRouter.partRequestRouter)
        application.include_router(offerRouter.offerRouter)
        application.include_router(brandRouter.brandRouter)
        application.include_router(guaranteeRouter.guaranteeRouter)
        application.include_router(photoRouter.photoRouter)
        application.include_router(orderRouter.orderRouter)
        application.include_router(chatRouter.chatRouter)
        application.include_router(whatsAppRouter.whatsAppRouter)
        application.include_router(inviteRouter.inviteRouter)
        application.include_router(partRequestInviteRouter.partRequestInviteRouter)
        application.include_router(teamMemberInviteRouter.teamMemberInviteRouter)
        application.include_router(userRolesRouter.userRolesRouter)
        application.include_router(callCenterConnectionRouter.callCenterConnectionRouter)
        application.include_router(callCenterRouter.callCenterRouter)
        application.include_router(callCenterManagementListRouter.callCenterManagementListRouter)
        application.include_router(commissionerRoutes.commissionerRouter)
        application.include_router(commissionerInviteRoutes.commissionerInviteRouter)
        application.include_router(commissionerFilterRoutes.commisionerFilterRouter)
        application.include_router(acesVehiclesRoutes.AcesVehiclesRouter)
        application.include_router(preloadedFiltersRoutes.preloadedFiltersRouter)
        application.include_router(RequestStatusByGroupRoutes.requestStatusByGroupRouter)
        application.include_router(vehiculoRouter.vehiculoRouter)
        application.include_router(estandarizadorRouter.estandarizadorRouter)
        application.include_router(groupConfigRouter.groupConfigRouter)
        application.include_router(categoriasRouter.categoriasRouter)
        application.include_router(pendingCartRouter.pendingCartRouter)
        application.include_router(deliveryRouter.deliveryRouter)
        application.include_router(relationshipRouter.relationshipRouter)
        application.include_router(mostradorFolioRouter.mostradorRouter)
        application.include_router(pushRouter.pushRouter)
        application.include_router(notificationRouter.notificationRouter)
        application.include_router(activityRouter.activityRouter)
        application.include_router(meRouter.meRouter)

    if mounts_admin_routers(resolved_surface):
        application.include_router(adminRouter.adminRouter)
        application.include_router(adminWhatsappUsageRouter.adminWhatsappUsageRouter)
        application.include_router(adminSellerReachRouter.adminSellerReachRouter)
        application.include_router(adminActivityRouter.adminActivityRouter)

    return application


app = build_app()