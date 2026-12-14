import math
from typing import Dict, Any, List

from sqlalchemy.orm import Session

from app.repositories.VehiculoPartesRepository import VehiculoPartesRepository
from app.utils.search_partes import build_search_regex, prepare_fulltext_variant_groups
from app.schemas.VehiculoPartesSearch import (
    SearchPartesPaginatorRequest,
    ParteItemOut,
    TagOut,
    CategoriaOut,
    SubCategoriaOut,
    DetailPartesOut,
    HistoricoBusquedaOutput,
)


def _parte_to_item(tipo_parte) -> Dict[str, Any]:
    cat = tipo_parte.subcategorias.categorias
    subcat = tipo_parte.subcategorias
    tags = [
        TagOut(tipoParteTagDescripcion=t.TipoParteTagDescripcion or "")
        for t in (tipo_parte.tipospartetag or [])
    ]
    return ParteItemOut(
        tipoParteId=tipo_parte.TipoParteId,
        tipoParteDescripcion=tipo_parte.TipoParteDescripcion or "",
        tipoParteSensibleMotor=bool(tipo_parte.TipoParteSensibleMotor),
        tipoParteSensiblePosicion=bool(tipo_parte.TipoParteSensiblePosicion),
        tipoParteSensibleRin=bool(tipo_parte.TipoParteSensibleRin),
        tipoSensibleAnillosMotor=bool(tipo_parte.TipoSensibleAnillosMotor),
        categoriaId=tipo_parte.CategoriaId,
        subCategoriaId=tipo_parte.SubCategoriaId,
        tags=tags,
        categoria=CategoriaOut(categoriaId=cat.CategoriaId, categoriaDescripcion=cat.CategoriaDescripcion or ""),
        subCategoria=SubCategoriaOut(
            subCategoriaId=subcat.SubCategoriaId,
            subCategoriaDescripcion=subcat.SubCategoriaDescripcion or "",
        ),
        countVehiclesCompat=0,
    )


def _normalize_part_rank_text(value: Any) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKD", str(value or ""))
    stripped = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(stripped.lower().split())


def _rerank_partes_for_query(partes: List[Any], query: str) -> List[Any]:
    """Boost exact matches, then prefix matches, preserving DB order within each tier."""
    norm_q = _normalize_part_rank_text(query)
    if not norm_q:
        return partes

    def tier(item: Any) -> int:
        raw_desc = (
            item.get("tipoParteDescripcion", "")
            if isinstance(item, dict)
            else getattr(item, "tipoParteDescripcion", "")
        )
        desc = _normalize_part_rank_text(raw_desc)
        if desc == norm_q:
            return 0
        if desc.startswith(norm_q):
            return 1
        return 2

    return sorted(partes, key=tier)


def search_partes_paginator(
    mysql_db: Session, payload: SearchPartesPaginatorRequest
) -> Dict[str, Any]:
    variant_groups = prepare_fulltext_variant_groups(payload.historicoBusqueda.criterio)
    regex = build_search_regex(payload.historicoBusqueda.criterio)
    offset = payload.page * payload.itemsPerPage

    total = 0
    rows: List[Any] = []
    if variant_groups:
        total = VehiculoPartesRepository.count_by_fulltext_variants(
            mysql_db, variant_groups
        )
        if total:
            rows = VehiculoPartesRepository.find_partes_paginated_fulltext_variants(
                mysql_db,
                variant_groups,
                offset,
                payload.itemsPerPage,
                query=payload.historicoBusqueda.criterio,
            )

    if not rows and regex:
        total = VehiculoPartesRepository.count_by_regex(mysql_db, regex)
        rows = VehiculoPartesRepository.find_partes_paginated(
            mysql_db,
            regex,
            offset,
            payload.itemsPerPage,
            query=payload.historicoBusqueda.criterio,
        )

    partes = [_parte_to_item(r) for r in rows]
    if payload.page == 0 and partes:
        partes = _rerank_partes_for_query(partes, payload.historicoBusqueda.criterio)

    pages = math.ceil(total / payload.itemsPerPage) if total else 0
    historico = HistoricoBusquedaOutput(
        criterio=payload.historicoBusqueda.criterio,
        usuario=payload.historicoBusqueda.usuario,
        details=[DetailPartesOut(partes=partes)],
    )
    return {
        "success": True,
        "historicoBusqueda": historico.model_dump(),
        "pages": pages,
        "count": total,
    }
