"""Super-admin API router for Actividad settings, store overrides, job runs, and manual recalculation."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.dependencies.activity_scope import validate_object_id_param
from app.dependencies.super_admin import require_super_admin
from app.repositories import ActivityRepository as repo
from app.repositories import GroupRepository as group_repo
from app.schemas.Activity import ActivitySettingsPatch, ActivityStoreOverridePatch
from app.services import authz
from app.services.activity import projector
from app.utils.ResponseUtils import get_successful_response

logger = logging.getLogger(__name__)

adminActivityRouter = APIRouter(
    prefix="/admin/actividad",
    tags=["Admin Actividad"],
    dependencies=[Depends(require_super_admin)],
)


def _encode_dt(value: datetime) -> str:
    dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _ok(body: Any, status_code: int = status.HTTP_200_OK) -> JSONResponse:
    content = jsonable_encoder(
        get_successful_response(body),
        custom_encoder={datetime: _encode_dt},
    )
    return JSONResponse(status_code=status_code, content=content)


def _lag_summary() -> Dict[str, Any]:
    last_projected_at = repo.get_last_projected_at()
    lag_seconds: Optional[float] = None
    if last_projected_at is not None:
        now_utc = datetime.now(timezone.utc)
        ref = last_projected_at if last_projected_at.tzinfo else last_projected_at.replace(tzinfo=timezone.utc)
        lag_seconds = max(0.0, round((now_utc - ref).total_seconds(), 1))
    return {
        "lag_seconds": lag_seconds,
        "last_projected_at": last_projected_at,
    }


def _store_names_map(group_ids: List[str]) -> Dict[str, str]:
    if not group_ids:
        return {}
    try:
        return group_repo.find_names_by_ids(group_ids)
    except Exception:
        return {}


@adminActivityRouter.get("/settings")
def get_settings():
    settings_obj = repo.get_settings()
    data = settings_obj.model_dump()
    data.pop("id", None)
    overrides = repo.list_store_overrides()
    enabled_overrides_count = sum(1 for item in overrides if item.get("enabled") is True)
    return _ok(
        {
            **data,
            **_lag_summary(),
            "enabled_overrides_count": enabled_overrides_count,
        }
    )


@adminActivityRouter.put("/settings")
def update_settings(request: Request, patch: ActivitySettingsPatch):
    uid = authz.caller_uid(request)
    fields = patch.model_dump(exclude_none=True)
    updated = repo.update_settings(fields, uid)
    data = updated.model_dump()
    data.pop("id", None)
    overrides = repo.list_store_overrides()
    enabled_overrides_count = sum(1 for item in overrides if item.get("enabled") is True)
    return _ok(
        {
            **data,
            **_lag_summary(),
            "enabled_overrides_count": enabled_overrides_count,
        }
    )


@adminActivityRouter.get("/stores")
def list_stores():
    overrides = repo.list_store_overrides()
    names = _store_names_map([str(o.get("group_id") or "") for o in overrides])
    items = []
    for ov in overrides:
        gid = str(ov.get("group_id") or "")
        items.append(
            {
                "group_id": gid,
                "store_name": names.get(gid) or None,
                "enabled": ov.get("enabled"),
                "market_enabled": ov.get("market_enabled"),
                "updated_at": ov.get("updated_at"),
                "updated_by": ov.get("updated_by"),
            }
        )
    return _ok({"items": items})


@adminActivityRouter.put("/stores/{group_id}")
def put_store_override(request: Request, group_id: str, patch: ActivityStoreOverridePatch):
    gid = validate_object_id_param(group_id, "group_id")
    uid = authz.caller_uid(request)
    fields = patch.model_dump(exclude_unset=True)
    try:
        updated = repo.set_store_override(gid, fields, uid)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    names = _store_names_map([gid])
    return _ok(
        {
            "group_id": updated.group_id,
            "store_name": names.get(gid) or None,
            "enabled": updated.enabled,
            "market_enabled": updated.market_enabled,
            "updated_at": updated.updated_at,
            "updated_by": updated.updated_by,
        }
    )


@adminActivityRouter.delete("/stores/{group_id}")
def delete_store_override(request: Request, group_id: str):
    gid = validate_object_id_param(group_id, "group_id")
    uid = authz.caller_uid(request)
    repo.clear_store_override(gid, uid)
    return _ok({"group_id": gid})


@adminActivityRouter.get("/runs")
def list_runs(limit: int = Query(20, ge=1, le=100)):
    raw_runs = repo.list_job_runs(limit=limit)
    runs_out: List[Dict[str, Any]] = []
    for run in raw_runs:
        started = run.get("started_at")
        finished = run.get("finished_at")
        duration_seconds: Optional[float] = None
        if isinstance(started, datetime) and isinstance(finished, datetime):
            duration_seconds = max(0.0, round((finished - started).total_seconds(), 2))
        runs_out.append({**run, "duration_seconds": duration_seconds})

    lease = repo.get_lease()
    if lease is not None:
        lease_until = lease.get("lease_until")
        if isinstance(lease_until, datetime):
            ref = lease_until if lease_until.tzinfo else lease_until.replace(tzinfo=timezone.utc)
            if ref <= datetime.now(timezone.utc):
                lease = None

    return _ok(
        {
            "runs": runs_out,
            "lease": lease,
            **_lag_summary(),
        }
    )


@adminActivityRouter.post("/recalculate/{group_id}")
def recalculate_group(request: Request, group_id: str):
    gid = validate_object_id_param(group_id, "group_id")
    uid = authz.caller_uid(request)
    result = projector.recalculate_group(gid)
    repo._log_admin_action(
        uid,
        "recalculate_activity_group",
        "activity_group",
        gid,
        {"run_id": result.get("run_id"), "status": result.get("status")},
    )
    return _ok(
        {
            "group_id": gid,
            "run_id": result.get("run_id"),
            "records_upserted": result.get("records_upserted", 0),
            "records_deleted": result.get("records_deleted", 0),
            "status": result.get("status", "ok"),
        }
    )


@adminActivityRouter.post("/recalculate-all")
def recalculate_all(request: Request):
    uid = authz.caller_uid(request)
    lease = repo.get_lease()
    now_utc = datetime.now(timezone.utc)
    if lease is not None:
        lease_until = lease.get("lease_until")
        if isinstance(lease_until, datetime):
            ref = lease_until if lease_until.tzinfo else lease_until.replace(tzinfo=timezone.utc)
            if ref > now_utc:
                return _ok(
                    {
                        "run_id": str(lease.get("holder") or "active"),
                        "status": "already_running",
                    },
                    status_code=status.HTTP_202_ACCEPTED,
                )

    run_id = str(uuid4())
    repo._log_admin_action(
        uid,
        "recalculate_activity_all",
        "activity_projector",
        run_id,
        {"run_id": run_id},
    )

    def _run_bg() -> None:
        try:
            projector.run_full(run_id=run_id)
        except Exception as exc:
            logger.exception("Background activity full recalculation %s failed: %s", run_id, exc)

    thread = threading.Thread(
        target=_run_bg,
        name=f"activity-full-{run_id[:8]}",
        daemon=True,
    )
    thread.start()

    return _ok(
        {"run_id": run_id, "status": "started"},
        status_code=status.HTTP_202_ACCEPTED,
    )
