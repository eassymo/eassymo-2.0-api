from copy import deepcopy
from fastapi.responses import JSONResponse
from fastapi import APIRouter, status, Query, HTTPException, Depends
from threading import Lock
from typing import Optional
from cachetools import TTLCache
from sqlalchemy.orm import Session
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response
from app.services.AcesVehiclesService import AcesVehiclesService
from app.config.database import get_mysql_db

AcesVehiclesRouter = APIRouter(prefix="/AcesVehicles")
_ACES_SEARCH_CACHE: TTLCache = TTLCache(maxsize=512, ttl=600)
_ACES_CACHE_LOCK = Lock()


def clear_aces_cache() -> None:
    with _ACES_CACHE_LOCK:
        _ACES_SEARCH_CACHE.clear()


@AcesVehiclesRouter.get("", tags=["Aces Vehicles"])
@AcesVehiclesRouter.get("/", include_in_schema=False)
def find(
    search_argument: Optional[str] = Query(None, title="search_argument"),
    year: Optional[str] = Query(None, title="year"),
    skip: int = Query(0, ge=0, title="skip", description="Results to skip (infinite scroll)"),
    limit: int = Query(20, ge=1, le=50, title="limit", description="Page size"),
    mysql_db: Session = Depends(get_mysql_db)
) -> JSONResponse:
    try:
        clean_search = (search_argument or "").strip()
        if not clean_search:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please provide a search argument",
            )

        clean_year = (year or "").strip()
        cache_key = (clean_search.lower(), clean_year, skip, limit)
        with _ACES_CACHE_LOCK:
            cached = _ACES_SEARCH_CACHE.get(cache_key)
        if cached is not None:
            return deepcopy(cached)

        result = AcesVehiclesService.search_vehicles(
            mysql_db, clean_search, clean_year or None, skip, limit)
        vehicles = result.vehicles

        vehicles_data = []
        for vehicle in vehicles:
            vehicle_dict = {
                "VehiculoInternalId": vehicle.VehiculoInternalId,
                "VehicleId": vehicle.VehicleId,
                "BaseId": vehicle.BaseId,
                "VehiculoDescripcion": vehicle.VehiculoDescripcion,
                "VehiculoFabricante": vehicle.VehiculoFabricante,
                "VehiculoModelo": vehicle.VehiculoModelo,
                "VehiculoSubModelo": vehicle.VehiculoSubModelo,
                "VehiculoAno": vehicle.VehiculoAno,
                "VehiculoTipo": vehicle.VehiculoTipo,
                "VehiculoComentarios": vehicle.VehiculoComentarios,
            }
            vehicles_data.append(vehicle_dict)

        # `body` stays a plain list (older clients); paging and typo hints live in `meta`.
        payload = {**get_successful_response(vehicles_data), "meta": result.meta()}
        if vehicles_data:
            with _ACES_CACHE_LOCK:
                _ACES_SEARCH_CACHE[cache_key] = deepcopy(payload)
        return payload

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unexpected error: {str(e)}"
        )


@AcesVehiclesRouter.get("/engines", tags=["Non Aces Vehicles"])
def find_engines(
    vehicle_model: str = Query(None, title="vehicle_model"),
    vehicle_maker: str = Query(None, title="vehicle_maker"),
    vehicle_year: str = Query(None, title="vehicle_year")
):
    try:
        engines = AcesVehiclesService.find_non_aces_engines(
            vehicle_model, vehicle_maker, vehicle_year)

        return get_successful_response(engines)

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unexpected error: {str(e)}"
        )
