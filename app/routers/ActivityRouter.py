"""Read API router for Actividad (/actividad/*)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.dependencies import group_auth  # noqa: F401 - top-level authz import
from app.dependencies.activity_scope import (
    ActivityScope,
    resolve_activity_scope,
    validate_vista,
)
from app.services import authz  # noqa: F401 - top-level authz import
from app.services.activity.read_service import ActivityReadService
from app.utils.ResponseUtils import get_successful_response

activityRouter = APIRouter(prefix="/actividad", tags=["Actividad"])


def _encode_dt(value: datetime) -> str:
    dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _ok(body) -> JSONResponse:
    content = jsonable_encoder(
        get_successful_response(body),
        custom_encoder={datetime: _encode_dt},
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=content)


@activityRouter.get("/status")
def get_status(scope: ActivityScope = Depends(resolve_activity_scope)):
    return _ok(ActivityReadService.get_status(scope))


@activityRouter.get("/resumen")
def get_resumen(
    vista: str = Query(...),
    days: int = Query(30),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    valid_vista = validate_vista(scope, vista)
    return _ok(ActivityReadService.get_resumen(scope, valid_vista, days))


@activityRouter.get("/historial")
def get_historial(
    vista: str = Query(...),
    outcome: Optional[str] = Query(None),
    days: Optional[int] = Query(None),
    q: Optional[str] = Query(None),
    counterpart: Optional[str] = Query(None),
    store: Optional[str] = Query(None),
    supplier: Optional[str] = Query(None),
    week: Optional[str] = Query(None),
    categoria: Optional[int] = Query(None),
    cursor: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    valid_vista = validate_vista(scope, vista)
    return _ok(
        ActivityReadService.get_historial(
            scope,
            valid_vista,
            outcome=outcome,
            days=days,
            q=q,
            counterpart=counterpart,
            store=store,
            supplier=supplier,
            week=week,
            categoria=categoria,
            cursor=cursor,
            limit=limit,
        )
    )


@activityRouter.get("/records/{record_id}")
def get_record_detail(
    record_id: str,
    vista: str = Query(...),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    valid_vista = validate_vista(scope, vista)
    return _ok(ActivityReadService.get_record_detail(scope, valid_vista, record_id))


@activityRouter.get("/mercado")
def get_mercado(
    vista: str = Query(...),
    days: int = Query(30),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    if vista not in ("compra", "venta"):
        if vista not in ("comision", "callcenter"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Vista no válida.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mercado solo está disponible para Comprando y Vendiendo.",
        )
    if not scope.market:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para ver la comparación con el mercado.",
        )
    valid_vista = validate_vista(scope, vista)
    return _ok(ActivityReadService.get_mercado(scope, valid_vista, days))


@activityRouter.get("/red")
def get_red(
    vista: str = Query("comision"),
    kind: str = Query("talleres"),
    days: int = Query(30),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    if vista != "comision":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="vista debe ser comision.")
    valid_vista = validate_vista(scope, vista)
    return _ok(ActivityReadService.get_red(scope, kind, days))


@activityRouter.get("/tiendas")
def get_tiendas(
    vista: str = Query("callcenter"),
    days: int = Query(30),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    if vista != "callcenter":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="vista debe ser callcenter.")
    valid_vista = validate_vista(scope, vista)
    return _ok(ActivityReadService.get_tiendas(scope, days))


@activityRouter.get("/equipo")
def get_equipo(
    vista: str = Query("callcenter"),
    days: int = Query(30),
    scope: ActivityScope = Depends(resolve_activity_scope),
):
    if vista != "callcenter":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="vista debe ser callcenter.")
    valid_vista = validate_vista(scope, vista)
    if not scope.all_records:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Necesitas permiso para ver la actividad de todo el equipo.",
        )
    return _ok(ActivityReadService.get_equipo(scope, days))
