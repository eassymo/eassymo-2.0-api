from copy import deepcopy
from threading import Lock
from cachetools import TTLCache
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config.database import get_mysql_db
from app.services.EstandarizadorService import (
    get_unidades_medida_by_parte,
    get_all_ensambladoras,
    get_all_unidades_medida,
    get_all_posiciones,
    get_posiciones_by_parte,
)
from app.utils.ResponseUtils import error_json_response

estandarizadorRouter = APIRouter(prefix="/estandarizador", tags=["Estandarizador"])
_ENSAMBLADORAS_CACHE: TTLCache = TTLCache(maxsize=4, ttl=1800)
_ENSAMBLADORAS_LOCK = Lock()


def clear_ensambladoras_cache() -> None:
    with _ENSAMBLADORAS_LOCK:
        _ENSAMBLADORAS_CACHE.clear()


@estandarizadorRouter.get("/findUnidadesMedidaByParte")
def find_unidades_medida_by_parte(
    idTipoParte: int | None = Query(None, description="Part type ID"),
    mysql_db: Session = Depends(get_mysql_db),
):
    if idTipoParte is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="INVALID_REQUEST")
    try:
        result = get_unidades_medida_by_parte(mysql_db, idTipoParte)
        return JSONResponse(status_code=status.HTTP_200_OK, content=result)
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@estandarizadorRouter.get("/findAllEnsambladoras")
def find_all_ensambladoras(
    mysql_db: Session = Depends(get_mysql_db),
):
    try:
        with _ENSAMBLADORAS_LOCK:
            cached = _ENSAMBLADORAS_CACHE.get("all")
        if cached is not None:
            return JSONResponse(status_code=status.HTTP_200_OK, content=deepcopy(cached))
        result = get_all_ensambladoras(mysql_db)
        if isinstance(result, dict) and result.get("lstEnsambladoras"):
            with _ENSAMBLADORAS_LOCK:
                _ENSAMBLADORAS_CACHE["all"] = deepcopy(result)
        return JSONResponse(status_code=status.HTTP_200_OK, content=result)
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@estandarizadorRouter.get("/findAllUnidadesMedida")
def find_all_unidades_medida(
    mysql_db: Session = Depends(get_mysql_db),
):
    try:
        result = get_all_unidades_medida(mysql_db)
        return JSONResponse(status_code=status.HTTP_200_OK, content=result)
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@estandarizadorRouter.get("/findAllPosiciones")
def find_all_posiciones(
    mysql_db: Session = Depends(get_mysql_db),
):
    try:
        result = get_all_posiciones(mysql_db)
        return JSONResponse(status_code=status.HTTP_200_OK, content=result)
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)


@estandarizadorRouter.get("/findPosicionesByParte")
def find_posiciones_by_parte(
    idTipoParte: int | None = Query(None, description="Part type ID"),
    mysql_db: Session = Depends(get_mysql_db),
):
    if idTipoParte is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="INVALID_REQUEST")
    try:
        result = get_posiciones_by_parte(mysql_db, idTipoParte)
        return JSONResponse(status_code=status.HTTP_200_OK, content=result)
    except HTTPException:
        raise
    except Exception as e:
        return error_json_response(e)
