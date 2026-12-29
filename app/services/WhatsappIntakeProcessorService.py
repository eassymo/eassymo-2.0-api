import contextvars
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import HTTPException

from app.config.database import MySQLSessionLocal
from app.repositories import GroupRepository as groupRepository
from app.repositories import WhatsappAudioTranscriptCacheRepository as cache_repo
from app.repositories import WhatsappInboundRepository as inbound_repo
from app.repositories import WhatsappIntakeSessionRepository as session_repo
from app.repositories import WhatsappModerationRepository as mod_repo
from app.repositories import WhatsappPendingAssociationRepository as pending_repo
from app.repositories import WhatsappTranscriptShadowRepository as shadow_repo
from app.repositories.WhatsappIntakeSessionRepository import (
    STATUS_COLLECTING,
    STATUS_FLUSHING,
)
from app.schemas.WhatsappExtraction import (
    ExtractionIntent,
    ExtractionUncertainty,
    ExtractionVehicle,
    WhatsappExtractionProposal,
)
from app.services import MostradorFolioService as folio_service
from app.services.MostradorFolioService import _quote_sent
from app.services.LlmExtractionService import LlmExtractionService, LlmRateLimitError
from app.services.WhatsappCatalogMapper import (
    VEHICLE_CORRECTED,
    VEHICLE_MATCHED,
    VEHICLE_SUGGESTED,
    VEHICLE_UNCHECKED,
    VEHICLE_UNRECOGNIZED,
    _normalize_text as _normalize_catalog_text,
    WhatsappCatalogMapper,
    year_from_bodies,
)
from app.services.WhatsappIntakeCommands import (
    CANCEL_COMMANDS,
    FLUSH_COMMANDS,
    START_BURST_COMMANDS,
    classify_body,
    normalize_command,
)
from app.services.WhatsappSellerIdentityService import (
    CHANGE_STORE_COMMANDS,
    NO_ACCESS_MESSAGE,
    WhatsappSellerIdentityService,
)
from app.services.WhatsappBotConfig import bot_config, set_global_bot_config
from app.services.WhatsappModerationService import WhatsappModerationService
from app.services.WhatsappService import MediaDownloadError, WhatsappService
from app.services.WhatsappVoiceMessages import (
    AUDIO_ABUSE_REJECTED,
    AUDIO_BOT_BLOCKED,
    AUDIO_FAILURE,
    AUDIO_LIMIT_REACHED,
    AUDIO_MUTED,
    AUDIO_NON_SPEECH,
    audio_burst_cap_notice,
    heard_lines,
)
from app.services.transcription import (
    Transcriber,
    TranscriptResult,
    TranscriptionError,
    get_transcriber,
)
from app.services.WhatsappUsageMessages import (
    GUARD_NOTICE,
    block_message,
    warning_message,
)
from app.services.WhatsappUsageNotifier import WhatsappUsageNotifier
from app.services.WhatsappUsageService import (
    UsageContext,
    UsageLimitReached,
    WhatsappUsageService,
)
from app.services import WhatsappClarificationService as clarify
from app.utils.phone_normalize import normalize_phone_e164

logger = logging.getLogger(__name__)

# A live model call should finish well under this. Older flushing sessions
# belong to a worker that died after the "Procesando" ack.
STALE_FLUSH_SECONDS = 180
_FLUSH_FAILURE_MESSAGE = (
    "No pudimos terminar tu solicitud. Reenvía auto y piezas en un mensaje."
)
_flush_reply_state: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "whatsapp_flush_reply",
    default=None,
)
_draft_timing: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "whatsapp_draft_timing",
    default=None,
)
# Usage metering for the burst being flushed (None outside a flush).
_usage_ctx_var: contextvars.ContextVar[Optional[UsageContext]] = contextvars.ContextVar(
    "whatsapp_usage_ctx",
    default=None,
)
_flush_heard_state: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "whatsapp_flush_heard",
    default=None,
)
USAGE_PAGE_PATH = "/user-configuration/whatsapp-pos"
_DEFAULT_NOTICE_COOLDOWN_SECONDS = 1800
_BOT_BLOCK_NOTIFY_SECONDS = 3600


def _mask_phone_local(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) >= 4:
        return f"***{digits[-4:]}"
    return "***"


def _audio_metadata_of(message: dict) -> Tuple[str, Optional[bool]]:
    meta = (message or {}).get("channel_metadata")
    if isinstance(meta, str) and meta.strip():
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = None
    if not isinstance(meta, dict):
        return "", None
    audio = meta.get("audio")
    if not isinstance(audio, dict):
        return "", None
    sha256 = str(audio.get("sha256") or "").strip()
    voice = audio.get("voice") if isinstance(audio.get("voice"), bool) else None
    return sha256, voice


def _format_duration_label(seconds: int) -> str:
    secs = max(1, int(seconds))
    if secs >= 3600 and secs % 3600 == 0:
        return f"{secs // 3600} h"
    if secs >= 60:
        return f"{max(1, round(secs / 60))} min"
    return f"{secs} s"


def _aware_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _usage_burst_id(session: dict) -> Optional[str]:
    """Stable id for metering: a re-flush of the same messages reuses the reservation.

    Ledger events are keyed by it too, so a retried model call's tokens are not
    recorded twice (accepted under-count)."""
    sids = sorted(
        str(message.get("message_sid"))
        for message in (session.get("messages") or [])
        if message.get("message_sid")
    )
    if not sids:
        return None
    return "b-" + hashlib.sha1("|".join(sids).encode("utf-8")).hexdigest()


def _collect_wait_ms(session: dict) -> int:
    """Milliseconds from the first buffered bubble until this flush starts."""
    started = (session or {}).get("started_at")
    if not isinstance(started, datetime):
        return 0
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    return max(0, int(elapsed * 1000))


def _record_stage(stage: str, started: float) -> None:
    state = _draft_timing.get()
    if state is None:
        return
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    state[stage] = int(state.get(stage) or 0) + max(0, elapsed_ms)


class _FlushSuperseded(Exception):
    """Another worker took this flush. Do not send or delete the session."""

_ZW_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"), None)
_DRAFT_TOKEN_RE = re.compile(
    r"whatsapp-draft[\s/]+(?P<token>[a-f0-9]{32})",
    re.IGNORECASE,
)
_BORRADOR_BOILERPLATE_RE = re.compile(
    r"Borrador (?:listo|actualizado|ya existe) en Eassymo POS\.?\s*"
    r"(?:Revisa veh[ií]culo y piezas aqu[ií]:\s*)?",
    re.IGNORECASE,
)


def _normalize_body_for_token(text: str) -> str:
    return (text or "").translate(_ZW_CHARS).replace("\r", " ").replace("\n", " ")


def _extract_draft_tokens(bodies: List[str]) -> List[str]:
    tokens: List[str] = []
    for body in bodies:
        for match in _DRAFT_TOKEN_RE.finditer(_normalize_body_for_token(body)):
            token = match.group("token").lower()
            if token not in tokens:
                tokens.append(token)
    return tokens


def _extract_draft_token(bodies: List[str]) -> Optional[str]:
    token: Optional[str] = None
    for body in bodies:
        for match in _DRAFT_TOKEN_RE.finditer(_normalize_body_for_token(body)):
            token = match.group("token").lower()
    return token


def _has_draft_pointer(bodies: List[str]) -> bool:
    blob = " ".join(_normalize_body_for_token(body) for body in bodies).lower()
    return "whatsapp-draft" in blob or "borrador listo" in blob or "borrador actualizado" in blob or "borrador ya existe" in blob


def _strip_draft_boilerplate(bodies: List[str]) -> List[str]:
    cleaned: List[str] = []
    for body in bodies:
        text = _normalize_body_for_token(body)
        text = _DRAFT_TOKEN_RE.sub("", text)
        text = _BORRADOR_BOILERPLATE_RE.sub("", text)
        text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            cleaned.append(text)
    return cleaned


def _store_confirmation_message(store_name: str) -> str:
    return (
        f"Tienda confirmada: {store_name}.\n"
        "Las siguientes solicitudes van a esta tienda.\n\n"
        "Envía auto y piezas en un solo mensaje,\n"
        "o escribe PEDIDO para reenviar varios mensajes del cliente.\n"
        "Cuando termines escribe LISTO, o espera unos segundos.\n"
        "Si te equivocaste, escribe CAMBIAR, MENU o ATRAS para volver a la lista de tiendas."
    )


def _collect_burst_message() -> str:
    return (
        "Listo. Reenvía los mensajes del cliente (auto y piezas).\n"
        "Escribe LISTO al terminar, o espera unos segundos."
    )


def _processing_ack_message() -> str:
    return "Procesando tu solicitud…"


def _resolve_whatsapp_public_base_url() -> str:
    whatsapp_base = (os.getenv("WHATSAPP_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if whatsapp_base:
        return whatsapp_base
    client_base = folio_service._resolve_client_base_url()
    return client_base if isinstance(client_base, str) else ""


def _cache_bust_version(value: Optional[str]) -> Optional[str]:
    """Return a WhatsApp-safe cache-bust token (digits only, no colons)."""
    if not value:
        return None
    text = str(value).strip()
    if text.isdigit():
        return text
    try:
        normalized = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return str(int(dt.timestamp()))
    except (ValueError, TypeError, OverflowError):
        digits = "".join(ch for ch in text if ch.isdigit())
        return digits or None


class WhatsappIntakeProcessorService:
    def __init__(self, *, transcriber: Optional[Transcriber] = None) -> None:
        self.identity_service = WhatsappSellerIdentityService()
        self.llm_service = LlmExtractionService()
        self.catalog_mapper = WhatsappCatalogMapper()
        self.whatsapp_service = WhatsappService()
        self.transcriber: Transcriber = transcriber or get_transcriber()
        self.moderation_service = WhatsappModerationService()
        self.usage = WhatsappUsageService()
        self.usage_notifier = WhatsappUsageNotifier()
        self.client_base_url = folio_service._resolve_client_base_url()
        self.whatsapp_public_base_url = _resolve_whatsapp_public_base_url()
        self.extract_enabled = os.getenv(
            "WHATSAPP_INTAKE_EXTRACT", "true"
        ).lower() in ("1", "true", "yes")
        self.quiet_seconds = max(
            1, int(os.getenv("WHATSAPP_INTAKE_QUIET_SECONDS", "3"))
        )
        self.max_collect_seconds = max(
            self.quiet_seconds,
            int(os.getenv("WHATSAPP_INTAKE_MAX_COLLECT_SECONDS", "45")),
        )

    def _group_name(self, group_id: str) -> str:
        group = groupRepository.find_by_id(group_id, {"name": 1})
        return (group or {}).get("name") or "Tienda"

    def _proposal_has_content(self, proposal: WhatsappExtractionProposal) -> bool:
        vehicle = proposal.vehicle
        has_vehicle = bool(
            vehicle
            and any(
                getattr(vehicle, field, None)
                for field in ("make", "model", "year", "engine", "vin")
            )
        )
        return has_vehicle or len(proposal.lines) > 0

    def _folio_vehicle_label(self, folio: Optional[dict]) -> Optional[str]:
        vehicle = (folio or {}).get("vehicle") or {}
        parts = [
            str(vehicle.get(key)).strip()
            for key in ("year", "maker", "model")
            if vehicle.get(key)
        ]
        return " ".join(parts) if parts else None

    def _identity(self, value: Any) -> str:
        return str(value or "").strip().lower()

    def _proposal_vehicle_label(
        self, proposal: WhatsappExtractionProposal
    ) -> Optional[str]:
        vehicle = proposal.vehicle
        if not vehicle:
            return None
        parts = [
            str(getattr(vehicle, key)).strip()
            for key in ("year", "make", "model")
            if getattr(vehicle, key)
        ]
        return " ".join(parts) if parts else None

    def _proposal_names_different_vehicle(
        self,
        existing: Optional[dict],
        proposal: WhatsappExtractionProposal,
    ) -> bool:
        """True when the message names another car, not a fill-in for this draft.

        "Se me olvidó, también para un Tsuru" is a second vehicle. A year or
        part with no model stays on the open draft.
        """
        extracted = proposal.vehicle
        if not existing or not extracted:
            return False
        new_model = self._identity(extracted.model)
        if not new_model:
            return False
        existing_model = self._identity(existing.get("model"))
        if existing_model and existing_model != new_model:
            return True
        if not existing_model or existing_model != new_model:
            return False
        existing_year = self._identity(existing.get("year"))
        new_year = self._identity(extracted.year)
        if existing_year and new_year and existing_year != new_year:
            return True
        existing_maker = self._identity(existing.get("maker"))
        new_maker = self._identity(extracted.make)
        if existing_maker and new_maker and existing_maker != new_maker:
            return True
        return False

    def _split_lines_by_named_vehicle(self, proposal: WhatsappExtractionProposal):
        vehicle = proposal.vehicle
        model = self._identity(getattr(vehicle, "model", None))
        make = self._identity(getattr(vehicle, "make", None))
        mentioned = []
        rest = []
        for line in proposal.lines or []:
            blob = self._identity(
                " ".join(part for part in (line.raw, line.part_name) if part)
            )
            if (model and model in blob) or (make and make in blob):
                mentioned.append(line)
            else:
                rest.append(line)
        return mentioned, rest

    def _partition_resume_proposal(
        self,
        folio: Optional[dict],
        proposal: WhatsappExtractionProposal,
    ) -> Tuple[list, list]:
        """Split a follow-up into parts for the open draft and other vehicles.

        A burst can add brake lights to the Koleos and rear pads for a Tsuru.
        Parts that name the new car leave with it. Parts that do not stay here.
        """
        existing = (folio or {}).get("vehicle")
        current_lines = list(proposal.lines or [])
        siblings: list[WhatsappExtractionProposal] = []
        for extra in proposal.additional_requests or []:
            if not extra.lines:
                continue
            sibling = WhatsappExtractionProposal(
                intent=proposal.intent,
                vehicle=extra.vehicle,
                lines=list(extra.lines),
                uncertainties=list(proposal.uncertainties or []),
                evidence=list(proposal.evidence or []),
                warnings=list(proposal.warnings or []),
            )
            if self._proposal_names_different_vehicle(existing, sibling):
                siblings.append(sibling)
            else:
                current_lines.extend(extra.lines)

        if siblings:
            return current_lines, siblings

        if not self._proposal_names_different_vehicle(existing, proposal):
            return current_lines, []

        mentioned, rest = self._split_lines_by_named_vehicle(proposal)
        if mentioned and rest:
            sibling = proposal.model_copy(
                update={"lines": mentioned, "additional_requests": []}
            )
            return rest, [sibling]
        if proposal.lines:
            return [], [proposal]
        return [], []

    def _drop_known_vehicle_uncertainties(
        self, proposal: WhatsappExtractionProposal, folio: Optional[dict]
    ) -> WhatsappExtractionProposal:
        if not self._folio_vehicle_label(folio):
            return proposal
        proposal.uncertainties = [
            item
            for item in (proposal.uncertainties or [])
            if not (item.path or "").startswith("vehicle")
        ]
        return proposal

    def _map_catalog_vehicle(self, mysql_db, proposal, bodies, ground_year=True):
        catalog_started = time.perf_counter()
        try:
            kwargs = {} if ground_year else {"ground_year": False}
            return self.catalog_mapper.map_vehicle_result(mysql_db, proposal, bodies, **kwargs)
        finally:
            _record_stage("catalog_ms", catalog_started)

    def _apply_resolved_vehicle(
        self,
        proposal: WhatsappExtractionProposal,
        resolved_vehicle,
        status: str,
    ) -> None:
        """Adopt the catalog's vehicle; flag a named car the catalog lacks; offer close matches."""
        if resolved_vehicle:
            suggestion = resolved_vehicle.suggestion
            corrected_from = resolved_vehicle.corrected_from
            # Mapper-only fields never travel with the vehicle once they have been turned into questions
            proposal.vehicle = resolved_vehicle.model_copy(update={"suggestion": None, "corrected_from": None})
            proposal.uncertainties = [
                item
                for item in (proposal.uncertainties or [])
                if item.path not in {"vehicle.make", "vehicle.model"}
                or not resolved_vehicle.make
                or not resolved_vehicle.model
            ]
            if resolved_vehicle.year:
                # The year was read (a two-digit "98" is 1998): the model's question about it is moot.
                proposal.uncertainties = [
                    item for item in (proposal.uncertainties or []) if item.path != "vehicle.year"
                ]
            car = " ".join(
                x for x in ((suggestion or {}).get("make"), (suggestion or {}).get("model")) if x
            )
            if status == VEHICLE_SUGGESTED and suggestion and car:
                year = suggestion.get("year") or ""
                path = "vehicle.model" if suggestion.get("model") else "vehicle.make"
                proposal.uncertainties = [
                    item for item in (proposal.uncertainties or []) if item.path not in {"vehicle.make", "vehicle.model"}
                ]
                proposal.uncertainties.append(
                    ExtractionUncertainty(
                        path=path,
                        reason=f"¿Es un {car} {year}?".replace("  ", " ").strip() if year else f"¿Es un {car}?",
                        suggestion={k: v for k, v in suggestion.items() if k in {"make", "model", "year"}},
                    )
                )
            elif status == VEHICLE_CORRECTED and corrected_from:
                shown = " ".join(x for x in (resolved_vehicle.make, resolved_vehicle.model) if x)
                proposal.uncertainties = [
                    *(proposal.uncertainties or []),
                    ExtractionUncertainty(
                        path="note.vehicle_corrected",
                        reason=f"Entendimos «{corrected_from}» como {shown}.",
                    ),
                ]
            elif suggestion and suggestion.get("year") and not resolved_vehicle.year:
                guess = suggestion["year"]
                label = " ".join(x for x in (resolved_vehicle.make, resolved_vehicle.model) if x) or "vehículo"
                proposal.uncertainties = [
                    *(proposal.uncertainties or []),
                    ExtractionUncertainty(
                        path="vehicle.year",
                        reason=f"¿El {label} es {guess}?",
                        suggestion={"year": guess},
                    ),
                ]
        if status == VEHICLE_UNRECOGNIZED:
            proposal.uncertainties = [
                *(proposal.uncertainties or []),
                ExtractionUncertainty(
                    path=clarify.VEHICLE_TYPE_PATH,
                    reason="Vehículo no reconocido en el catálogo",
                ),
            ]

    def _lines_to_pieces(
        self,
        mysql_db,
        proposal: WhatsappExtractionProposal,
        *,
        known_vehicle: Optional[dict] = None,
    ) -> List[dict]:
        pieces: List[dict] = []
        has_known_vehicle = bool(self._folio_vehicle_label({"vehicle": known_vehicle} if known_vehicle else None))
        uncertainty_notes = [
            f"{u.path}: {u.reason}"
            for u in (proposal.uncertainties or [])
            if not (has_known_vehicle and (u.path or "").startswith("vehicle"))
        ]
        catalog_started = time.perf_counter()
        try:
            mapped_lines = self.catalog_mapper.map_lines(mysql_db, proposal.lines)
        finally:
            _record_stage("catalog_ms", catalog_started)
        for line, mapped in zip(proposal.lines, mapped_lines):
            comments_parts: List[str] = []
            if line.raw:
                comments_parts.append(line.raw)
            if not mapped.catalog_matched and not mapped.suggestions:
                comments_parts.append("Sin match de catálogo automático")
            if uncertainty_notes:
                comments_parts.extend(uncertainty_notes[:2])

            piece = {
                "piece_id": uuid4().hex,
                "tipoParteId": mapped.tipo_parte_id,
                "tipoParteDescripcion": mapped.tipo_parte_descripcion or mapped.name,
                "categoriaId": mapped.categoria_id,
                "subCategoriaId": mapped.sub_categoria_id,
                "name": mapped.name,
                "qty": mapped.qty,
                "unitOfMeasure": mapped.unit_of_measure,
                "position": mapped.position,
                "position_suggested": mapped.position_suggested,
                "position_required": mapped.position_required,
                "position_standardized": mapped.position_standardized,
                "unit_standardized": mapped.unit_standardized,
                "catalog_suggestions": mapped.suggestions or None,
                "catalog_corrected_from": mapped.corrected_from,
                "comments": " · ".join(comments_parts) if comments_parts else None,
                "status": "pendiente",
                "options": [],
            }
            pieces.append(piece)
        return pieces

    def _vehicle_from_proposal(
        self, proposal: WhatsappExtractionProposal
    ) -> Optional[dict]:
        if not proposal.vehicle:
            return None
        v = proposal.vehicle
        vehicle_info = {
            "year": v.year,
            "maker": v.make,
            "model": v.model,
            "engine": v.engine,
            "vin": v.vin,
        }
        return folio_service._normalize_vehicle(vehicle_info)

    def _warn_if_preview_unreachable(self, base_url: str) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            return
        parsed = urlparse(base_url.strip())
        host = (parsed.hostname or "").lower()
        if host in ("localhost", "127.0.0.1") or parsed.scheme != "https":
            logger.warning(
                "WhatsApp draft preview base %s is not publicly reachable over HTTPS; "
                "Meta link previews will not load. Set WHATSAPP_PUBLIC_BASE_URL to a "
                "tunnel or production host that shares the same API/DB as this intake.",
                base_url,
            )

    def _draft_preview_link(
        self, share_token: str, folio_id: str, *, version: Optional[str] = None
    ) -> str:
        path = f"/whatsapp-draft/{share_token}" if share_token else f"/pos-v2?folioId={folio_id}"
        version_token = _cache_bust_version(version)
        if version_token:
            path = f"{path}?v={version_token}"
        base = self.whatsapp_public_base_url or self.client_base_url or ""
        if isinstance(base, str):
            base = base.rstrip("/")
        else:
            base = ""
        if base:
            self._warn_if_preview_unreachable(base)
            return f"{base}{path}"
        return path

    def _draft_card_image_url(
        self, share_token: str, *, version: Optional[str] = None
    ) -> Optional[str]:
        """Public PNG Meta downloads for the image message. Empty when the host is not public HTTPS."""
        if not share_token:
            return None
        base = self.whatsapp_public_base_url or ""
        if not isinstance(base, str):
            return None
        base = base.rstrip("/")
        parsed = urlparse(base)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host in ("localhost", "127.0.0.1"):
            return None
        path = f"/api/og/whatsapp-draft?token={share_token}"
        version_token = _cache_bust_version(version)
        if version_token:
            path = f"{path}&v={version_token}"
        return f"{base}{path}"

    def _inbound_doc(self, message_sid: str) -> dict:
        return inbound_repo.find_by_message_sid(message_sid) or {}

    def _is_inbound_reaction_target(self, doc: dict) -> bool:
        if not doc:
            return False
        if doc.get("direction") == "outbound":
            return False
        kind = str(doc.get("kind") or "")
        if kind == "command":
            return False
        if kind.startswith("bot_"):
            return False
        return True

    def _filter_inbound_reaction_sids(self, message_sids: List[str]) -> List[str]:
        filtered: List[str] = []
        for sid in message_sids:
            if not sid:
                continue
            doc = self._inbound_doc(sid)
            if self._is_inbound_reaction_target(doc):
                filtered.append(sid)
        return filtered

    def _enum_value(self, value: Any) -> Any:
        if value is None:
            return None
        return value.value if hasattr(value, "value") and not isinstance(value, str) else value

    def _can_resume_folio(
        self,
        folio: dict,
        *,
        group_id: str,
        creator_uid: Optional[str],
    ) -> Tuple[bool, Optional[str]]:
        if self._enum_value(folio.get("source")) != "whatsapp":
            return False, (
                "Este folio no se creó por WhatsApp y no se puede editar aquí. "
                "Ábrelo en Eassymo POS."
            )

        if str(folio.get("origin_group_id") or "") != str(group_id or ""):
            return False, (
                "Este borrador pertenece a otra tienda. "
                "Ábrelo en POS o escribe CAMBIAR para cambiar de tienda."
            )

        creator = folio.get("creator_user")
        if creator and creator_uid and str(creator) != str(creator_uid):
            return False, (
                "Este borrador pertenece a otro vendedor. Ábrelo en Eassymo POS."
            )

        if self._enum_value(folio.get("status")) != "draft" or _quote_sent(folio):
            return False, (
                "Este borrador ya fue compartido o confirmado y ya no se puede editar "
                "por WhatsApp. Ábrelo en Eassymo POS."
            )

        if folio_service._is_assigned_to_buyer(folio):
            return False, (
                "Este borrador ya fue asignado a un comprador y ya no se puede editar "
                "por WhatsApp. Ábrelo en Eassymo POS."
            )

        if folio_service._has_ordered_pieces(folio):
            return False, (
                "Este borrador ya tiene piezas ordenadas y ya no se puede editar "
                "por WhatsApp. Ábrelo en Eassymo POS."
            )

        return True, None

    def _normalize_piece_key(self, piece: dict) -> Optional[str]:
        name = piece.get("name") or piece.get("tipoParteDescripcion") or ""
        normalized = name.strip().lower()
        return normalized or None

    def _merge_vehicle(
        self,
        existing: Optional[dict],
        new: Optional[dict],
    ) -> Optional[dict]:
        if not new:
            return existing
        if not existing:
            return new

        merged = dict(existing)
        new_has_model = bool(new.get("model"))
        new_has_maker = bool(new.get("maker"))
        new_has_year = bool(new.get("year"))

        for field in (
            "maker",
            "model",
            "year",
            "engine",
            "vin",
            "version",
            "licensePlate",
            "serviceOrder",
            "vehicle_type",
        ):
            if not merged.get(field) and new.get(field):
                merged[field] = new[field]

        if new_has_year and new_has_model:
            merged["year"] = new["year"]
            merged["model"] = new["model"]
            if new_has_maker:
                merged["maker"] = new["maker"]

        return merged

    def _merge_pieces(
        self,
        existing_pieces: List[dict],
        new_pieces: List[dict],
    ) -> List[dict]:
        merged_list = [dict(piece) for piece in existing_pieces]
        by_tipo: Dict[str, dict] = {}
        by_name: Dict[str, dict] = {}
        for piece in merged_list:
            tipo_id = piece.get("tipoParteId")
            if tipo_id:
                by_tipo[str(tipo_id)] = piece
            name_key = self._normalize_piece_key(piece)
            if name_key:
                by_name[name_key] = piece

        for new_piece in new_pieces:
            matched = None
            tipo_id = new_piece.get("tipoParteId")
            if tipo_id and str(tipo_id) in by_tipo:
                matched = by_tipo[str(tipo_id)]
            else:
                name_key = self._normalize_piece_key(new_piece)
                if name_key and name_key in by_name:
                    matched = by_name[name_key]

            if matched:
                if new_piece.get("qty") is not None:
                    matched["qty"] = new_piece["qty"]
                if new_piece.get("unitOfMeasure"):
                    matched["unitOfMeasure"] = new_piece["unitOfMeasure"]
                if new_piece.get("position"):
                    matched["position"] = new_piece["position"]
                if new_piece.get("position_suggested") is not None:
                    matched["position_suggested"] = new_piece["position_suggested"]
                for flag in (
                    "position_required",
                    "position_standardized",
                    "unit_standardized",
                ):
                    if flag in new_piece:
                        matched[flag] = new_piece[flag]
                if new_piece.get("comments"):
                    old_comments = (matched.get("comments") or "").strip()
                    new_comment = new_piece["comments"].strip()
                    if new_comment and new_comment not in old_comments:
                        matched["comments"] = (
                            f"{old_comments} · {new_comment}" if old_comments else new_comment
                        )
                for field in (
                    "tipoParteId",
                    "tipoParteDescripcion",
                    "categoriaId",
                    "subCategoriaId",
                ):
                    if new_piece.get(field) and not matched.get(field):
                        matched[field] = new_piece[field]
            else:
                merged_list.append(new_piece)
                if tipo_id:
                    by_tipo[str(tipo_id)] = new_piece
                name_key = self._normalize_piece_key(new_piece)
                if name_key:
                    by_name[name_key] = new_piece

        return merged_list

    def _proposal_has_vehicle(self, proposal: WhatsappExtractionProposal) -> bool:
        vehicle = proposal.vehicle
        return bool(
            vehicle
            and any(
                getattr(vehicle, field, None)
                for field in ("make", "model", "year")
            )
        )

    def _inbound_kind(self, body: str) -> str:
        cmd = normalize_command(body)
        if cmd in FLUSH_COMMANDS | START_BURST_COMMANDS | CANCEL_COMMANDS:
            return "command"
        return "content"

    def _outbound_kind(self, body: str) -> str:
        lower = (body or "").lower()
        if "borrador" in lower and "eassymo pos" in lower:
            return "bot_draft"
        if (body or "").startswith("Procesando"):
            return "bot_ack"
        if lower.startswith("🔗 - ") and "vinculado" in lower:
            return "bot_link"
        if "?" in (body or ""):
            return "bot_clarify"
        return "bot_error"

    def _stamp_burst_messages(
        self,
        session: dict,
        *,
        burst_id: str,
        from_number: str,
    ) -> None:
        for message in session.get("messages") or []:
            sid = message.get("message_sid")
            if not sid:
                continue
            inbound_repo.update_fields(
                sid,
                {
                    "burst_id": burst_id,
                    "kind": self._inbound_kind(message.get("body") or ""),
                    "from_number": from_number,
                },
            )

    def _send_text_best_effort(self, from_number: str, body: str) -> None:
        """Send a courtesy reply; a Meta error is logged, never fatal to intake."""
        try:
            self.whatsapp_service.send_text_message(from_number, body)
        except HTTPException as exc:
            logger.error("WhatsApp reply to %s failed: %s", from_number, exc.detail)

    def _send_bot_message(
        self,
        from_number: str,
        body: str,
        *,
        burst_id: Optional[str] = None,
        kind: Optional[str] = None,
        folio_id: Optional[str] = None,
        media_url: Optional[str] = None,
    ) -> str:
        state = _flush_reply_state.get()
        if state is not None and state.get("token"):
            if not self._flush_still_owned(from_number, str(state["token"])):
                raise _FlushSuperseded()
        resolved_kind = kind or self._outbound_kind(body)
        heard_state = _flush_heard_state.get()
        if (
            heard_state is not None
            and heard_state.get("block")
            and not heard_state.get("sent")
            and body != AUDIO_FAILURE
            and resolved_kind not in ("bot_ack", "bot_notice")
        ):
            body = f"{heard_state['block']}\n\n{body}"
            heard_state["sent"] = True
        send_started = time.perf_counter()
        try:
            result = self.whatsapp_service.send_text_message(
                from_number,
                body,
                media_url=media_url,
            )
        finally:
            _record_stage("send_ms", send_started)
        message_sid = result.get("message_sid") or f"out-{uuid4().hex}"
        outbound: Dict[str, Any] = {
            "message_sid": message_sid,
            "from_number": from_number,
            "body": body,
            "direction": "outbound",
            "kind": resolved_kind,
            "burst_id": burst_id,
            "status": "sent",
        }
        if folio_id:
            outbound["folio_id"] = folio_id
        inbound_repo.insert_outbound(outbound)
        if state is not None:
            state["replied"] = True
        return message_sid

    def _remember_share_token(
        self,
        from_number: str,
        share_token: str,
        message_sids: List[str],
        folio_id: str,
        *,
        processing_status: str,
        proposal: Optional[WhatsappExtractionProposal] = None,
        burst_id: Optional[str] = None,
    ) -> None:
        proposal_payload = (
            proposal.model_dump(mode="json") if proposal is not None else None
        )
        if burst_id:
            inbound_repo.link_burst_to_folio(
                burst_id,
                folio_id,
                share_token,
                processing_status=processing_status,
                extraction_proposal=proposal_payload,
            )
        if burst_id and folio_id:
            try:
                shadow_repo.attach_folio(burst_id, folio_id)
            except Exception:
                logger.exception("Failed to attach folio to WhatsApp shadow transcripts")
        update_fields: Dict[str, Any] = {
            "folio_id": folio_id,
            "share_token": share_token,
            "processing_status": processing_status,
            "extraction_status": "ready",
        }
        if proposal_payload is not None:
            update_fields["extraction_proposal"] = proposal_payload
        if burst_id:
            update_fields["burst_id"] = burst_id
        for sid in message_sids:
            if sid:
                inbound_repo.update_fields(sid, update_fields)
        try:
            pending_repo.set_last_share_token(
                normalize_phone_e164(from_number), share_token
            )
        except Exception:
            logger.exception("Failed to persist last WhatsApp share token")

    def _latest_share_token(self, from_number: str) -> Optional[str]:
        normalized = normalize_phone_e164(from_number)
        try:
            pending_token = pending_repo.get_last_share_token(normalized)
        except Exception:
            pending_token = None
        return (
            pending_token
            or inbound_repo.find_latest_share_token(from_number)
            or inbound_repo.find_latest_share_token(normalized)
        )

    def _load_folio_by_share_token(self, share_token: str) -> Optional[dict]:
        try:
            return folio_service.get_by_share_token(share_token)
        except HTTPException:
            return None
        except Exception:
            logger.exception("Failed to load folio for share token")
            return None

    def _resolve_resume_token(
        self,
        bodies: List[str],
        from_number: str,
        *,
        allow_last_draft: bool,
    ) -> Optional[str]:
        token = _extract_draft_token(bodies)
        if token:
            return token
        if _has_draft_pointer(bodies) or allow_last_draft:
            return self._latest_share_token(from_number)
        return None

    def _refuse_resume(
        self,
        from_number: str,
        message_sids: List[str],
        message: str,
        *,
        burst_id: Optional[str] = None,
    ) -> None:
        for sid in message_sids:
            if sid:
                inbound_repo.update_fields(
                    sid,
                    {
                        "processing_status": "draft_resume_refused",
                        "extraction_status": "ready",
                        **({"burst_id": burst_id} if burst_id else {}),
                    },
                )
        self._send_bot_message(from_number, message, burst_id=burst_id, kind="bot_error")

    def _meter(self, op: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a metering call; any fault except a block lets the burst go."""
        try:
            return fn(*args, **kwargs)
        except UsageLimitReached:
            raise
        except Exception:
            logger.warning("whatsapp_usage_error op=%s", op, exc_info=True)
            return None

    def _usage_sink(
        self, usage_ctx: Optional[UsageContext], kind: str, counted: bool
    ) -> Dict[str, Any]:
        """`usage_sink` kwarg for the model call, or nothing outside a metered burst."""
        if usage_ctx is None:
            return {}
        holds_solicitud = [counted]  # only the first model call carries the solicitud

        def sink(usage: Optional[dict]) -> None:
            is_counted, holds_solicitud[0] = holds_solicitud[0], False
            self._meter(
                "record_call", self.usage.record_call, usage_ctx, kind, usage, counted=is_counted
            )

        return {"usage_sink": sink}

    def _notice_cooldown_seconds(self) -> int:
        try:
            value = self.usage.repo.get_settings().get("notice_cooldown_seconds")
            return int(value or _DEFAULT_NOTICE_COOLDOWN_SECONDS)
        except Exception:
            logger.warning("whatsapp_usage_error op=notice_cooldown", exc_info=True)
            return _DEFAULT_NOTICE_COOLDOWN_SECONDS

    def _claim_usage_notice(self, group_id: str, field: str, now: datetime) -> bool:
        """True when this notice may go out (once per cooldown). Errors say yes."""
        try:
            return bool(
                self.usage.repo.claim_notice(
                    group_id, field, self._notice_cooldown_seconds(), now
                )
            )
        except Exception:
            logger.warning("whatsapp_usage_error op=claim_notice", exc_info=True)
            return True

    def _burst_guard_blocks(self, group_id: str, from_number: str) -> bool:
        """True when this phone is flooding: tell it once per cooldown, drop the message."""
        allowed = self._meter(
            "check_burst_guard", self.usage.check_burst_guard, group_id, from_number
        )
        if allowed is None or allowed:
            return False
        try:
            if self._claim_usage_notice(
                group_id, "guard_notified_at", datetime.now(timezone.utc)
            ):
                self._send_bot_message(from_number, GUARD_NOTICE, kind="bot_notice")
        except Exception:
            logger.warning("whatsapp_usage_error op=guard_notice", exc_info=True)
        return True

    def _send_usage_block(
        self,
        from_number: str,
        ctx: UsageContext,
        exc: UsageLimitReached,
        burst_id: str,
        store_name: Optional[str] = None,
    ) -> None:
        """The store is at its limit: tell the seller (once per cooldown) and drop the burst."""
        now = datetime.now(timezone.utc)
        try:
            if self._claim_usage_notice(ctx.group_id, "blocked_notified_at", now):
                is_manager = self.usage_notifier.is_manager(ctx.uid, ctx.group_id)
                link = f"{self.whatsapp_public_base_url}{USAGE_PAGE_PATH}"
                self._send_bot_message(
                    from_number,
                    block_message(exc.snapshot, is_manager=is_manager, link=link, now=now),
                    burst_id=burst_id,
                    kind="bot_notice",
                )
                self._push_usage_managers(ctx, store_name, exc.snapshot, "limit", now)
        except _FlushSuperseded:
            raise
        except Exception:
            logger.warning("whatsapp_usage_error op=block_notice", exc_info=True)
        self._clear_session(from_number)

    def _push_usage_managers(
        self, ctx: UsageContext, store_name: Optional[str], snapshot: Any, kind: str, now: datetime
    ) -> None:
        try:
            name = store_name or self._group_name(ctx.group_id)
            self.usage_notifier.push_managers(ctx.group_id, name, snapshot, kind, now)
        except Exception:
            logger.warning("whatsapp_usage_error op=push_managers kind=%s", kind, exc_info=True)

    def _send_usage_warning(
        self,
        from_number: str,
        ctx: UsageContext,
        burst_id: str,
        store_name: Optional[str] = None,
    ) -> None:
        """This burst crossed the warning threshold: tell the seller and the managers."""
        if not (ctx.reserved and ctx.crossed_warning and ctx.snapshot is not None):
            return
        now = datetime.now(timezone.utc)
        try:
            self._send_bot_message(
                from_number,
                warning_message(ctx.snapshot, now),
                burst_id=burst_id,
                kind="bot_notice",
            )
        except Exception:
            logger.warning("whatsapp_usage_error op=warning_notice", exc_info=True)
            return
        self._push_usage_managers(ctx, store_name, ctx.snapshot, "warning", now)

    def _create_burst_draft(
        self, pending_block: Optional[UsageLimitReached], **kwargs: Any
    ) -> bool:
        """A new draft from the flush: the store must have a solicitud for it."""
        if pending_block is not None:
            raise pending_block
        self._create_draft_from_proposal(**kwargs)
        return True

    def _may_be_follow_up(
        self, group_id: str, creator_uid: Optional[str], quoted_sid: Optional[str]
    ) -> bool:
        """Before the model: could this burst answer or extend an existing draft?"""
        try:
            if quoted_sid and (
                clarify.find_folio_by_clarify_sid(quoted_sid)
                or self._inbound_doc(quoted_sid).get("direction") == "outbound"
            ):
                return True
            drafts = clarify.find_drafts_with_open_questions(
                origin_group_id=group_id, creator_uid=creator_uid
            )
            return bool(self._answerable_drafts(drafts, None))
        except Exception:
            logger.warning("whatsapp_usage_error op=may_be_follow_up", exc_info=True)
            return True

    def _extract_proposal_or_fail(
        self,
        *,
        from_number: str,
        store_name: str,
        bodies: List[str],
        message_sids: List[str],
        known_vehicle: str = "",
        burst_id: Optional[str] = None,
        on_failure: Optional[Callable[[], bool]] = None,
        usage_ctx: Optional[UsageContext] = None,
        counted: bool = False,
    ) -> Optional[WhatsappExtractionProposal]:
        """on_failure: tried when the model's reply can't be read; True means it answered the seller.

        counted: this call holds the burst's solicitud, refunded if the model fails.
        """
        model_started = time.perf_counter()
        try:
            try:
                return self.llm_service.extract(
                    bodies,
                    store_name=store_name,
                    known_vehicle=known_vehicle,
                    **self._usage_sink(usage_ctx, "extract", counted),
                )
            finally:
                _record_stage("model_ms", model_started)
        except LlmRateLimitError as exc:
            logger.error("GLM rate limited during flush for %s: %s", from_number, exc)
            if counted and usage_ctx is not None:
                self._meter("refund", self.usage.refund, usage_ctx)
            self._send_extraction_failure(
                from_number,
                message_sids,
                status="rate_limited",
                error=str(exc),
                user_message=(
                    "El servicio de interpretación está ocupado por el momento. "
                    "Espera unos segundos y reenvía tu mensaje con auto y piezas."
                ),
                burst_id=burst_id,
            )
            return None
        except Exception as exc:
            logger.error("GLM extraction failed during flush for %s: %s", from_number, exc)
            if counted and usage_ctx is not None:
                self._meter("refund", self.usage.refund, usage_ctx)
            if on_failure is not None and self._handled_after_failed_extraction(
                on_failure, message_sids, error=str(exc), burst_id=burst_id
            ):
                return None
            self._send_extraction_failure(
                from_number,
                message_sids,
                status="failed",
                error=str(exc),
                user_message=(
                    "Recibimos tu mensaje pero no pudimos interpretarlo automáticamente. "
                    "Intenta incluir auto (marca, modelo, año) y las refacciones solicitadas."
                ),
                burst_id=burst_id,
            )
            return None

    def _quoted_folio(self, original_replied_message_sid: Optional[str]) -> Optional[dict]:
        """Draft a quoted bot message belongs to: a clarification question or the draft message."""
        if not original_replied_message_sid:
            return None
        folio = clarify.find_folio_by_clarify_sid(original_replied_message_sid)
        if folio:
            return folio
        doc = self._inbound_doc(original_replied_message_sid)
        folio_id = str(doc.get("folio_id") or "") if doc.get("direction") == "outbound" else ""
        if not folio_id:
            return None
        try:
            return folio_service.get(folio_id)
        except HTTPException:
            return None
        except Exception:
            logger.exception("Failed to load folio for quoted bot message")
            return None

    def _latest_original_reply_sid(self, message_sids: List[str]) -> Optional[str]:
        for sid in reversed(message_sids):
            doc = inbound_repo.find_by_message_sid(sid) or {}
            replied = doc.get("original_replied_message_sid")
            if replied:
                return str(replied)
        return None

    def _try_complement_before_resume(
        self,
        *,
        from_number: str,
        bodies: List[str],
        message_sids: List[str],
        group_id: str,
        creator_uid: Optional[str],
        burst_id: Optional[str],
        original_replied_message_sid: Optional[str] = None,
        proposal: Optional[WhatsappExtractionProposal] = None,
    ) -> bool:
        folio, question = self._resolve_complement_folio(
            from_number=from_number,
            bodies=bodies,
            group_id=group_id,
            creator_uid=creator_uid,
            original_replied_message_sid=original_replied_message_sid,
            proposal=proposal,
        )
        if not folio:
            return False
        answer_text = " ".join(_strip_draft_boilerplate(bodies)).strip() or (
            bodies[0].strip() if bodies else ""
        )
        return self._handle_complement_or_answer(
            from_number=from_number,
            folio=folio,
            question=question,
            answer_text=answer_text,
            message_sids=message_sids,
            burst_id=burst_id,
            group_id=group_id,
            creator_uid=creator_uid,
            quoted_sid=original_replied_message_sid,
        )

    def _try_fill_forwarded_answers(
        self,
        *,
        from_number: str,
        bodies: List[str],
        message_sids: List[str],
        group_id: str,
        creator_uid: Optional[str],
        burst_id: Optional[str],
    ) -> bool:
        """Fill open questions when the seller forwards the questions message and the reply."""
        tokens = _extract_draft_tokens(bodies)
        if not tokens:
            return False
        folios = []
        for token in tokens:
            folio = self._load_folio_by_share_token(token)
            if not folio:
                continue
            allowed, _reason = self._can_resume_folio(
                folio, group_id=group_id, creator_uid=creator_uid
            )
            if allowed:
                folios.append(folio)
        if not folios:
            return False
        answer = clarify.forwarded_answer_text(bodies, folios)
        if not clarify.answer_text_is_only_a_reply(answer):
            return False
        updated: List[Tuple[dict, List[str]]] = []
        for folio in folios:
            filled = clarify.fill_open_questions(folio, answer)
            if not filled:
                continue
            patch, details = filled
            folio_id = str(folio.get("_id") or folio.get("id") or "")
            saved = folio_service.update(folio_id, patch)
            updated.append((saved, details))
        if not updated:
            return False
        saved_by_id = {
            str(folio.get("_id") or folio.get("id") or ""): (folio, details)
            for folio, details in updated
        }
        lines = ["Listo."]
        for folio in folios:
            folio_id = str(folio.get("_id") or folio.get("id") or "")
            current, details = saved_by_id.get(folio_id, (folio, []))
            if folio_id not in saved_by_id and len(folios) > 1:
                continue
            label = self._folio_vehicle_label(current) or str(current.get("folio_code") or "Borrador")
            lines.append("")
            lines.append(label)
            lines.extend(details)
            lines.append(self._draft_link_for_folio(current))
            lines.extend(clarify.alert_lines(current))
        self._send_bot_message(
            from_number,
            "\n".join(lines).strip(),
            burst_id=burst_id,
            kind="bot_draft",
            folio_id=str(updated[0][0].get("_id") or updated[0][0].get("id") or ""),
        )
        for sid in message_sids:
            if sid:
                inbound_repo.update_fields(
                    sid,
                    {
                        "processing_status": "draft_resumed",
                        "extraction_status": "ready",
                        **({"burst_id": burst_id} if burst_id else {}),
                    },
                )
        return True

    def _handle_resume(
        self,
        *,
        from_number: str,
        resume_folio: dict,
        group_id: str,
        creator_uid: Optional[str],
        store_name: str,
        bodies: List[str],
        message_sids: List[str],
        burst_id: Optional[str] = None,
        original_replied_message_sid: Optional[str] = None,
    ) -> None:
        can_resume, refuse_message = self._can_resume_folio(
            resume_folio,
            group_id=group_id or "",
            creator_uid=creator_uid,
        )
        if not can_resume:
            self._refuse_resume(
                from_number, message_sids, refuse_message or "", burst_id=burst_id
            )
            return

        extra_bodies = _strip_draft_boilerplate(bodies)
        if not extra_bodies:
            self._send_existing_draft_link(
                from_number, resume_folio, message_sids, burst_id=burst_id
            )
            return

        # A follow-up never uses a solicitud but obeys the token ceiling.
        usage_ctx = _usage_ctx_var.get()
        if usage_ctx is not None:
            self._meter("ensure_tokens_available", self.usage.ensure_tokens_available, usage_ctx)
        proposal = self._extract_proposal_or_fail(
            from_number=from_number,
            store_name=store_name,
            bodies=extra_bodies,
            message_sids=message_sids,
            known_vehicle=self._folio_vehicle_label(resume_folio) or "",
            burst_id=burst_id,
            usage_ctx=usage_ctx,
            counted=False,
        )
        if proposal is None:
            return
        self._ensure_flush_owner(from_number)

        if not self._proposal_has_content(proposal):
            if self._try_complement_before_resume(
                from_number=from_number,
                bodies=extra_bodies or bodies,
                message_sids=message_sids,
                group_id=group_id,
                creator_uid=creator_uid,
                burst_id=burst_id,
                original_replied_message_sid=original_replied_message_sid,
            ):
                return
            self._send_existing_draft_link(
                from_number, resume_folio, message_sids, burst_id=burst_id
            )
            return

        current_lines, siblings = self._partition_resume_proposal(resume_folio, proposal)
        if siblings and current_lines:
            self._resume_with_siblings(
                from_number=from_number,
                resume_folio=resume_folio,
                proposal=proposal,
                current_lines=current_lines,
                siblings=siblings,
                group_id=group_id,
                creator_uid=creator_uid,
                store_name=store_name,
                bodies=extra_bodies,
                message_sids=message_sids,
                burst_id=burst_id,
            )
            return

        if siblings:
            self._create_draft_from_proposal(
                from_number=from_number,
                group_id=group_id,
                creator_uid=creator_uid,
                store_name=store_name,
                proposal=siblings[0],
                message_sids=message_sids,
                primary_intake_id=message_sids[0] if message_sids else None,
                bodies=extra_bodies,
                burst_id=burst_id,
                sibling_of=resume_folio,
            )
            return

        if self._proposal_names_different_vehicle(resume_folio.get("vehicle"), proposal):
            for sid in message_sids:
                if sid:
                    inbound_repo.update_fields(
                        sid,
                        {
                            "processing_status": "needs_part",
                            "extraction_status": "ready",
                            **({"burst_id": burst_id} if burst_id else {}),
                        },
                    )
            if self._vehicle_identity_is_open(resume_folio):
                # The draft is waiting on its car: this reply is a try at it,
                # not a second vehicle. The seller fixes it in the draft.
                self._send_vehicle_edit_pointer(
                    from_number,
                    resume_folio,
                    proposal,
                    burst_id=burst_id,
                )
                return
            current = self._folio_vehicle_label(resume_folio) or "el borrador actual"
            other = self._proposal_vehicle_label(proposal) or "el otro vehículo"
            self._send_bot_message(
                from_number,
                f"Se queda {current}. {other} es otro vehículo: "
                "reenvía ese auto con la pieza para abrir su borrador.",
                burst_id=burst_id,
                kind="bot_error",
                folio_id=str(resume_folio.get("_id") or resume_folio.get("id") or ""),
            )
            return

        self._resume_draft_from_proposal(
            from_number=from_number,
            folio=resume_folio,
            proposal=proposal,
            message_sids=message_sids,
            bodies=extra_bodies,
            burst_id=burst_id,
        )

    def _is_full_new_request(
        self, proposal: WhatsappExtractionProposal, bodies: List[str]
    ) -> bool:
        if _has_draft_pointer(bodies) or _extract_draft_token(bodies):
            return False
        vehicle = proposal.vehicle
        # The make is optional: a car the catalog does not know arrives with no
        # make, and that is still a request of its own, not an answer.
        has_vehicle = bool(vehicle and vehicle.model and vehicle.year)
        return has_vehicle and len(proposal.lines or []) > 0

    def _persist_pending_questions(
        self,
        folio: dict,
        proposal: WhatsappExtractionProposal,
        *,
        mysql_db,
    ) -> dict:
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        new_questions = clarify.derive_pending_questions(
            folio, proposal, mysql_db=mysql_db
        )
        merged = clarify.merge_pending_questions(
            folio.get("whatsapp_pending_questions") or [],
            new_questions,
        )
        if merged == (folio.get("whatsapp_pending_questions") or []):
            return folio
        return folio_service.update(folio_id, {"whatsapp_pending_questions": merged})

    def _send_pending_clarifications(
        self,
        *,
        from_number: str,
        folio: dict,
        burst_id: Optional[str],
        group_id: str,
        creator_uid: Optional[str],
    ) -> dict:
        del from_number, burst_id, group_id, creator_uid
        # Questions stay on the draft message under each URL. A separate
        # WhatsApp bubble per question is another paid message.
        return folio

    def _apply_chain_reactions(
        self,
        *,
        from_number: str,
        folio: dict,
        message_sids: List[str],
        burst_id: Optional[str],
    ) -> None:
        del burst_id
        folio_code = clarify.folio_code_of(folio) or "—"
        for sid in message_sids:
            if not sid:
                continue
            doc = self._inbound_doc(sid)
            if not self._is_inbound_reaction_target(doc):
                continue
            method = "unavailable"
            wamid = doc.get("whatsapp_message_id")
            if wamid and self.whatsapp_service.native_reactions_enabled:
                try:
                    result = self.whatsapp_service.react_to_message(
                        from_number, wamid, emoji="🔗"
                    )
                except Exception:
                    logger.exception("WhatsApp reaction failed for %s", sid)
                    result = {"success": False}
                if result.get("success"):
                    method = "native"
            inbound_repo.update_fields(
                sid,
                {
                    "linked_reaction": clarify.linked_reaction_stamp(
                        folio_code, method
                    ),
                    "evidence_paths": doc.get("evidence_paths") or [],
                },
            )

    def _parts_overlap(self, left: str, right: str) -> bool:
        left_norm = (left or "").strip().lower()
        right_norm = (right or "").strip().lower()
        if not left_norm or not right_norm:
            return False
        if left_norm in right_norm or right_norm in left_norm:
            return True
        left_tokens = set(_normalize_body_for_token(left_norm).split())
        right_tokens = set(_normalize_body_for_token(right_norm).split())
        return bool(left_tokens & right_tokens)

    def _proposal_matches_open_draft(
        self,
        proposal: WhatsappExtractionProposal,
        folio: dict,
    ) -> bool:
        vehicle = folio.get("vehicle") or {}
        extracted = proposal.vehicle
        if not extracted or not extracted.model or not extracted.year:
            return False
        draft_make = str(vehicle.get("maker") or "").strip().lower()
        new_make = str(extracted.make or "").strip().lower()
        if draft_make and new_make and draft_make != new_make:
            return False
        if str(vehicle.get("model") or "").strip().lower() != str(extracted.model).strip().lower():
            return False
        if str(vehicle.get("year") or "").strip() != str(extracted.year).strip():
            return False

        folio_parts = [
            clarify.piece_label(piece).lower()
            for piece in (folio.get("pieces") or [])
        ]
        proposal_parts = [
            (line.part_name or "").strip().lower()
            for line in (proposal.lines or [])
            if (line.part_name or "").strip()
        ]
        if not folio_parts or not proposal_parts:
            return False
        return any(
            self._parts_overlap(proposal_part, folio_part)
            for proposal_part in proposal_parts
            for folio_part in folio_parts
        )

    def _find_resend_match_folio(
        self,
        *,
        from_number: str,
        proposal: WhatsappExtractionProposal,
        group_id: str,
        creator_uid: Optional[str],
    ) -> Optional[dict]:
        drafts = clarify.find_drafts_with_open_questions(
            origin_group_id=group_id,
            creator_uid=creator_uid,
        )
        if len(drafts) == 1:
            candidate = drafts[0]
            if self._proposal_matches_open_draft(proposal, candidate):
                return candidate
            return None
        if len(drafts) > 1:
            last_token = self._latest_share_token(from_number)
            if last_token:
                folio = self._load_folio_by_share_token(last_token)
                if folio and clarify.open_questions(folio):
                    if self._proposal_matches_open_draft(proposal, folio):
                        return folio
            return None
        last_token = self._latest_share_token(from_number)
        if not last_token:
            return None
        folio = self._load_folio_by_share_token(last_token)
        if not folio:
            return None
        can_resume, _ = self._can_resume_folio(
            folio,
            group_id=group_id,
            creator_uid=creator_uid,
        )
        if not can_resume:
            return None
        if self._enum_value(folio.get("source")) != "whatsapp":
            return None
        if self._enum_value(folio.get("status")) != "draft" or _quote_sent(folio):
            return None
        if self._proposal_matches_open_draft(proposal, folio):
            return folio
        return None

    def _resend_open_clarification(
        self,
        *,
        from_number: str,
        folio: dict,
        question: dict,
        burst_id: Optional[str],
        folio_id: str,
    ) -> dict:
        body = clarify.format_clarify_message(folio, question)
        sid = self._send_bot_message(
            from_number,
            body,
            burst_id=burst_id,
            kind="bot_clarify",
            folio_id=folio_id,
        )
        questions = clarify.attach_asked_sid(
            folio.get("whatsapp_pending_questions") or [],
            question.get("id"),
            sid,
        )
        return folio_service.update(
            folio_id, {"whatsapp_pending_questions": questions}
        )

    def _link_resend_to_existing_draft(
        self,
        *,
        from_number: str,
        folio: dict,
        message_sids: List[str],
        burst_id: Optional[str],
        group_id: str,
        creator_uid: Optional[str],
    ) -> None:
        self._ensure_flush_owner(from_number)
        can_resume, refuse_message = self._can_resume_folio(
            folio,
            group_id=group_id or "",
            creator_uid=creator_uid,
        )
        if not can_resume:
            self._refuse_resume(
                from_number, message_sids, refuse_message or "", burst_id=burst_id
            )
            return

        folio_id = str(folio.get("_id") or folio.get("id") or "")
        share_token = str(folio.get("share_token") or "")
        self._remember_share_token(
            from_number,
            share_token,
            message_sids,
            folio_id,
            processing_status="draft_resumed",
            burst_id=burst_id,
        )
        react_sids = self._filter_inbound_reaction_sids(message_sids)
        self._apply_chain_reactions(
            from_number=from_number,
            folio=folio,
            message_sids=react_sids,
            burst_id=burst_id,
        )
        for sid in message_sids:
            if not sid:
                continue
            inbound_repo.update_fields(
                sid,
                {
                    "folio_id": folio_id,
                    "processing_status": "draft_resumed",
                    "extraction_status": "ready",
                    "burst_id": burst_id,
                },
            )
        # Linking alone only adds a reaction; without a reply the flush
        # fallback tells the seller the request failed. The open questions
        # already sit on the original draft message, so only the link goes out.
        version = str(folio.get("updated_at") or "")
        link = self._draft_preview_link(share_token, folio_id, version=version or None)
        self._send_bot_message(
            from_number,
            f"Ya tienes este borrador en Eassymo POS.\nRevisa vehículo y piezas aquí:\n{link}",
            burst_id=burst_id,
            kind="bot_draft",
            folio_id=folio_id or None,
        )

    def _stamp_evidence_paths(
        self,
        session: dict,
        proposal: WhatsappExtractionProposal,
        bodies: List[str],
    ) -> List[str]:
        evidence_map = clarify.map_evidence_sids(
            session.get("messages") or [], proposal, bodies
        )
        evidence_sids: List[str] = []
        for sid, paths in evidence_map.items():
            inbound_repo.update_fields(sid, {"evidence_paths": paths})
            evidence_sids.append(sid)
        return evidence_sids

    def _finalize_linked_draft(
        self,
        *,
        from_number: str,
        folio: dict,
        proposal: WhatsappExtractionProposal,
        message_sids: List[str],
        burst_id: Optional[str],
        group_id: str,
        creator_uid: Optional[str],
        mysql_db,
        session: Optional[dict] = None,
        bodies: Optional[List[str]] = None,
        processing_status: str,
        headline: str,
        reaction_sids: Optional[List[str]] = None,
        message_body: Optional[str] = None,
        send_message: bool = True,
        apply_reactions: bool = True,
    ) -> dict:
        folio = self._persist_pending_questions(folio, proposal, mysql_db=mysql_db)
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        share_token = str(folio.get("share_token") or "")
        self._remember_share_token(
            from_number,
            share_token,
            message_sids,
            folio_id,
            processing_status=processing_status,
            proposal=proposal,
            burst_id=burst_id,
        )
        react_targets = reaction_sids or message_sids
        if session and bodies is not None:
            react_targets = self._stamp_evidence_paths(session, proposal, bodies)
        react_targets = self._filter_inbound_reaction_sids(react_targets)
        if apply_reactions:
            self._apply_chain_reactions(
                from_number=from_number,
                folio=folio,
                message_sids=react_targets,
                burst_id=burst_id,
            )
        version = str(folio.get("updated_at") or "")
        link = self._draft_preview_link(share_token, folio_id, version=version or None)
        sibling_uid = str(folio.get("sibling_uid") or "").strip()
        sibling_folios = None
        if message_body and sibling_uid:
            try:
                sibling_folios = folio_service.list_sibling_folios(sibling_uid)
            except Exception:
                logger.exception("Failed to reload sibling drafts for alert lines")
                sibling_folios = None
        if isinstance(sibling_folios, list) and sibling_folios:
            body = self._sibling_drafts_message(sibling_folios)
        else:
            base = message_body or f"{headline}\nRevisa vehículo y piezas aquí:\n{link}"
            body = clarify.append_alert_lines(base, folio)
        if send_message:
            self._send_bot_message(
                from_number,
                body,
                burst_id=burst_id,
                kind="bot_draft",
                folio_id=folio_id,
                media_url=self._draft_card_image_url(share_token, version=version or None),
            )
        folio = self._send_pending_clarifications(
            from_number=from_number,
            folio=folio,
            burst_id=burst_id,
            group_id=group_id,
            creator_uid=creator_uid,
        )
        return folio

    def _vehicle_identity_is_open(self, folio: dict) -> bool:
        """True while the draft still asks for its make, model or vehicle type."""
        return any(
            question.get("path") in clarify.VEHICLE_IDENTITY_PATHS
            for question in clarify.open_questions(folio)
        )

    def _send_vehicle_edit_pointer(
        self,
        from_number: str,
        folio: dict,
        proposal: WhatsappExtractionProposal,
        *,
        burst_id: Optional[str],
    ) -> None:
        vehicle = proposal.vehicle
        written = " ".join(
            str(part).strip()
            for part in (getattr(vehicle, "make", None), getattr(vehicle, "model", None))
            if part
        )
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        link = self._draft_preview_link(
            str(folio.get("share_token") or ""),
            folio_id,
            version=str(folio.get("updated_at") or "") or None,
        )
        subject = f"«{written}»" if written else "ese vehículo"
        self._send_bot_message(
            from_number,
            f"No reconocemos {subject}. Entra al borrador para editar el "
            f"vehículo manualmente:\n{link}",
            burst_id=burst_id,
            kind="bot_error",
            folio_id=folio_id,
        )

    def _bodies_name_other_year(self, folio: dict, bodies: List[str]) -> bool:
        year = year_from_bodies(bodies)
        folio_year = self._identity((folio.get("vehicle") or {}).get("year"))
        return bool(year and folio_year and year != folio_year)

    def _is_new_vehicle_request(
        self, proposal: Optional[WhatsappExtractionProposal], folio: dict
    ) -> bool:
        """Parts for a car other than the draft are a new request, not an answer."""
        return bool(
            proposal
            and proposal.lines
            and self._proposal_names_different_vehicle(
                folio.get("vehicle"), proposal
            )
        )

    def _answerable_drafts(
        self, drafts: List[dict], proposal: Optional[WhatsappExtractionProposal]
    ) -> List[dict]:
        """Drafts a loose message could answer.

        Info alerts (catalog miss) have no answer to give, so a draft that only
        has those is not waiting on the seller.
        """
        return [
            draft
            for draft in drafts
            if any(
                clarify.question_severity(question) in clarify._BLOCKING_SEVERITIES
                for question in clarify.open_questions(draft)
            )
            and not self._is_new_vehicle_request(proposal, draft)
        ]

    def _resolve_complement_folio(
        self,
        *,
        from_number: str,
        bodies: List[str],
        group_id: str,
        creator_uid: Optional[str],
        original_replied_message_sid: Optional[str] = None,
        proposal: Optional[WhatsappExtractionProposal] = None,
    ) -> Tuple[Optional[dict], Optional[dict]]:
        if original_replied_message_sid:
            folio = clarify.find_folio_by_clarify_sid(original_replied_message_sid)
            if folio:
                for question in clarify.open_questions(folio):
                    if question.get("asked_message_sid") == original_replied_message_sid:
                        return folio, question
                return folio, None
            quoted = self._quoted_folio(original_replied_message_sid)
            if (
                quoted
                and clarify.open_questions(quoted)
                and not self._is_new_vehicle_request(proposal, quoted)
            ):
                open_q = clarify.open_questions(quoted)
                return quoted, open_q[0] if len(open_q) == 1 else None

        token = _extract_draft_token(bodies)
        if token:
            folio = self._load_folio_by_share_token(token)
            if folio:
                open_q = clarify.open_questions(folio)
                return folio, open_q[0] if len(open_q) == 1 else None

        drafts = self._answerable_drafts(
            clarify.find_drafts_with_open_questions(
                origin_group_id=group_id,
                creator_uid=creator_uid,
            ),
            proposal,
        )
        if len(drafts) == 1:
            open_q = clarify.open_questions(drafts[0])
            return drafts[0], open_q[0] if len(open_q) == 1 else None
        if len(drafts) > 1:
            last_token = self._latest_share_token(from_number)
            if last_token:
                folio = self._load_folio_by_share_token(last_token)
                if (
                    folio
                    and clarify.open_questions(folio)
                    and not self._is_new_vehicle_request(proposal, folio)
                ):
                    open_q = clarify.open_questions(folio)
                    return folio, open_q[0] if len(open_q) == 1 else None
        return None, None

    def _handle_complement_or_answer(
        self,
        *,
        from_number: str,
        folio: dict,
        question: Optional[dict],
        answer_text: str,
        message_sids: List[str],
        burst_id: Optional[str],
        group_id: str,
        creator_uid: Optional[str],
        quoted_sid: Optional[str] = None,
    ) -> bool:
        can_resume, refuse_message = self._can_resume_folio(
            folio,
            group_id=group_id or "",
            creator_uid=creator_uid,
        )
        if not can_resume:
            self._refuse_resume(
                from_number, message_sids, refuse_message or "", burst_id=burst_id
            )
            return True

        folio_id = str(folio.get("_id") or folio.get("id") or "")
        share_token = str(folio.get("share_token") or "")
        self._remember_share_token(
            from_number,
            share_token,
            message_sids,
            folio_id,
            processing_status="draft_resumed",
            burst_id=burst_id,
        )
        react_sids = self._filter_inbound_reaction_sids(message_sids)
        self._apply_chain_reactions(
            from_number=from_number,
            folio=folio,
            message_sids=react_sids,
            burst_id=burst_id,
        )

        if not question:
            open_items = clarify.open_questions(folio)
            # One reply can answer several of the questions asked together
            if len(open_items) > 1 and self._apply_reasoned_answers(
                from_number=from_number,
                folio=folio,
                answer_text=answer_text,
                quoted_sid=quoted_sid,
                burst_id=burst_id,
            ):
                return True
            if len(open_items) > 1 and not _extract_draft_token([answer_text]):
                self._send_bot_message(
                    from_number,
                    "Tienes varias aclaraciones abiertas. Responde con el enlace "
                    "del borrador, la pregunta y tu respuesta.",
                    burst_id=burst_id,
                    kind="bot_error",
                    folio_id=folio_id,
                )
                return True
            question = open_items[0] if len(open_items) == 1 else None

        if not question:
            self._send_draft_link_message(
                from_number,
                folio,
                headline="Borrador ya existe en Eassymo POS.",
                burst_id=burst_id,
            )
            return True

        if str(question.get("path") or "") in clarify.FREE_TEXT_VEHICLE_PATHS:
            # Brand and model never take the raw reply; the model and the catalog decide
            if self._apply_reasoned_answers(
                from_number=from_number,
                folio=folio,
                answer_text=answer_text,
                quoted_sid=quoted_sid,
                burst_id=burst_id,
            ):
                return True
            patch, ok, detail = folio, False, None
        else:
            patch, ok, detail = clarify.apply_answer_to_folio(folio, question, answer_text)
        if ok:
            updated = folio_service.update(
                folio_id,
                {
                    **patch,
                    "whatsapp_pending_questions": clarify.mark_question_answered(
                        folio, question.get("id")
                    ),
                },
            )
            code = clarify.folio_code_of(updated)
            version = str(updated.get("updated_at") or "")
            link = self._draft_preview_link(
                share_token, folio_id, version=version or None
            )
            self._send_bot_message(
                from_number,
                f"Listo · {code} · {detail or 'actualizado'}.\n{link}",
                burst_id=burst_id,
                kind="bot_draft",
                folio_id=folio_id,
                media_url=self._draft_card_image_url(
                    share_token, version=version or None
                ),
            )
            return True

        material_patch, stored_material = clarify.apply_material_note_to_folio(
            folio, question, answer_text
        )
        if stored_material:
            folio = folio_service.update(folio_id, material_patch)

        self._send_bot_message(
            from_number,
            f"Vinculado a {clarify.folio_code_of(folio)}. "
            f"No pude aplicar: {question.get('prompt')}.",
            burst_id=burst_id,
            kind="bot_error",
            folio_id=folio_id,
        )
        if stored_material:
            self._resend_open_clarification(
                from_number=from_number,
                folio=folio,
                question=question,
                burst_id=burst_id,
                folio_id=folio_id,
            )
        return True

    def _apply_reasoned_answers(
        self,
        *,
        from_number: str,
        folio: dict,
        answer_text: str,
        quoted_sid: Optional[str],
        burst_id: Optional[str],
    ) -> bool:
        """Let the model work out which open questions the reply answers, then save the ones that check out.

        Every proposed answer must be backed by the seller's own words. Brand and
        model are saved only when the catalog recognizes the car; the brand may then
        come from the catalog even if the seller only named the model.
        """
        questions = [
            item
            for item in clarify.open_questions(folio)
            if not str(item.get("path") or "").endswith(".catalog")
        ]
        if not questions or not (answer_text or "").strip():
            return False

        quoted_doc = self._inbound_doc(quoted_sid) if quoted_sid else {}
        quoted_text = str(quoted_doc.get("body") or "") if quoted_doc.get("direction") == "outbound" else ""
        usage_ctx = _usage_ctx_var.get()
        if usage_ctx is not None:
            self._meter("ensure_tokens_available", self.usage.ensure_tokens_available, usage_ctx)
        try:
            proposed = self.llm_service.match_answers(
                [answer_text],
                [
                    {
                        "id": item.get("id"),
                        "prompt": clarify.question_copy_text(item) or item.get("prompt"),
                    }
                    for item in questions
                ],
                quoted_text=quoted_text,
                **self._usage_sink(usage_ctx, "match_answers", False),
            )
        except Exception:
            logger.exception("Answer matching failed for %s", from_number)
            return False

        by_id = {str(item.get("id")): item for item in questions}
        normalized_reply = f" {_normalize_catalog_text(answer_text)} "
        identity: Dict[str, str] = {}
        others: List[Tuple[dict, str]] = []
        for answer in proposed.answers:
            question = by_id.get(answer.question_id)
            evidence = _normalize_catalog_text(answer.evidence)
            if not question or not answer.value or not evidence:
                continue
            if f" {evidence} " not in normalized_reply:
                continue
            path = str(question.get("path") or "")
            if path in clarify.FREE_TEXT_VEHICLE_PATHS:
                identity[path] = answer.value
            else:
                others.append((question, answer.value))

        pieces = [dict(piece) for piece in (folio.get("pieces") or [])]
        vehicle = dict(folio.get("vehicle") or {})
        answered_ids: List[str] = []
        details: List[str] = []
        for question, value in others:
            trial = {**folio, "pieces": pieces, "vehicle": vehicle}
            patch, ok, detail = clarify.apply_answer_to_folio(trial, question, value)
            if not ok:
                continue
            pieces = patch.get("pieces", pieces)
            vehicle = patch.get("vehicle", vehicle)
            answered_ids.append(str(question.get("id")))
            if detail:
                details.append(detail)

        if identity:
            status, matched = self._catalog_identity(
                make=identity.get("vehicle.make") or vehicle.get("maker"),
                model=identity.get("vehicle.model") or vehicle.get("model"),
                year=vehicle.get("year"),
                answer_text=answer_text,
            )
            if matched:
                vehicle["maker"], vehicle["model"] = matched
                answered_ids.extend(
                    str(item.get("id"))
                    for item in questions
                    if item.get("path") in clarify.FREE_TEXT_VEHICLE_PATHS
                )
                details.insert(0, f"{matched[0]} {matched[1]}")
            elif status == VEHICLE_UNCHECKED:
                # No year or no catalog yet, so nothing can confirm the car. Keep what the
                # seller actually wrote; an inferred brand waits for the catalog.
                stated: List[str] = []
                for item in questions:
                    path = str(item.get("path") or "")
                    value = identity.get(path)
                    if not value or f" {_normalize_catalog_text(value)} " not in normalized_reply:
                        continue
                    vehicle["maker" if path == "vehicle.make" else "model"] = value
                    answered_ids.append(str(item.get("id")))
                    stated.append(value)
                if stated:
                    details.insert(0, " ".join(stated))

        if not answered_ids:
            return False

        pending = [dict(item) for item in (folio.get("whatsapp_pending_questions") or [])]
        for row in pending:
            if str(row.get("id")) in answered_ids and row.get("status") == "open":
                row["status"] = "answered"
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        updated = folio_service.update(
            folio_id,
            {"pieces": pieces, "vehicle": vehicle, "whatsapp_pending_questions": pending},
        )
        share_token = str(updated.get("share_token") or folio.get("share_token") or "")
        version = str(updated.get("updated_at") or "")
        link = self._draft_preview_link(share_token, folio_id, version=version or None)
        self._send_bot_message(
            from_number,
            clarify.append_alert_lines(
                f"Listo · {clarify.folio_code_of(updated)} · {' · '.join(details) or 'actualizado'}.\n{link}",
                updated,
            ),
            burst_id=burst_id,
            kind="bot_draft",
            folio_id=folio_id,
            media_url=self._draft_card_image_url(share_token, version=version or None),
        )
        return True

    def _catalog_identity(
        self,
        *,
        make: Optional[str],
        model: Optional[str],
        year: Optional[str],
        answer_text: str,
    ) -> Tuple[str, Optional[Tuple[str, str]]]:
        """Catalog status, plus (make, model) only when it recognizes exactly one car."""
        if not model and not make:
            return VEHICLE_UNCHECKED, None
        mysql_db = MySQLSessionLocal() if MySQLSessionLocal is not None else None
        try:
            proposal = WhatsappExtractionProposal(
                intent=ExtractionIntent.NEW_REQUEST,
                vehicle=ExtractionVehicle(make=make or None, model=model or None, year=year or None),
            )
            resolved, status = self._map_catalog_vehicle(mysql_db, proposal, [answer_text], ground_year=False)
        except Exception:
            logger.exception("Catalog lookup failed while applying answers")
            return VEHICLE_UNCHECKED, None
        finally:
            if mysql_db is not None:
                mysql_db.close()
        if status not in (VEHICLE_MATCHED, VEHICLE_CORRECTED) or not resolved or not resolved.make or not resolved.model:
            return status, None
        return status, (resolved.make, resolved.model)

    def _send_draft_link_message(
        self,
        from_number: str,
        folio: dict,
        *,
        headline: str,
        burst_id: Optional[str] = None,
    ) -> None:
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        share_token = str(folio.get("share_token") or "")
        version = str(folio.get("updated_at") or "")
        link = self._draft_preview_link(share_token, folio_id, version=version or None)
        self._send_bot_message(
            from_number,
            clarify.append_alert_lines(
                f"{headline}\nRevisa vehículo y piezas aquí:\n{link}",
                folio,
            ),
            burst_id=burst_id,
            kind="bot_draft",
            folio_id=folio_id or None,
            media_url=self._draft_card_image_url(share_token, version=version or None),
        )
        if share_token:
            try:
                pending_repo.set_last_share_token(
                    normalize_phone_e164(from_number), share_token
                )
            except Exception:
                logger.exception("Failed to persist last WhatsApp share token")

    def _resume_with_siblings(
        self,
        *,
        from_number: str,
        resume_folio: dict,
        proposal: WhatsappExtractionProposal,
        current_lines: list,
        siblings: list,
        group_id: str,
        creator_uid: Optional[str],
        store_name: str,
        bodies: List[str],
        message_sids: List[str],
        burst_id: Optional[str] = None,
    ) -> None:
        current_proposal = proposal.model_copy(
            update={
                "lines": list(current_lines),
                "vehicle": None,
                "additional_requests": [],
            }
        )
        current_bodies = [
            line.raw for line in current_lines if (line.raw or "").strip()
        ] or bodies
        updated = self._resume_draft_from_proposal(
            from_number=from_number,
            folio=resume_folio,
            proposal=current_proposal,
            message_sids=message_sids,
            bodies=current_bodies,
            burst_id=burst_id,
            send_message=False,
        )
        created_last = None
        for sibling in siblings:
            sibling_bodies = [
                line.raw for line in sibling.lines if (line.raw or "").strip()
            ] or bodies
            created_last = self._create_draft_from_proposal(
                from_number=from_number,
                group_id=group_id,
                creator_uid=creator_uid,
                store_name=store_name,
                proposal=sibling,
                message_sids=message_sids,
                primary_intake_id=message_sids[0] if message_sids else None,
                bodies=sibling_bodies,
                burst_id=burst_id,
                sibling_of=updated or resume_folio,
                send_message=False,
                apply_reactions=False,
            )
        anchor = updated or resume_folio
        created = created_last or anchor
        share_token = str(created.get("share_token") or "")
        version = str(created.get("updated_at") or "")
        self._send_bot_message(
            from_number,
            self._sibling_drafts_message(
                self._folios_for_sibling_message(anchor, created)
            ),
            burst_id=burst_id,
            kind="bot_draft",
            folio_id=str(created.get("_id") or created.get("id") or ""),
            media_url=self._draft_card_image_url(share_token, version=version or None),
        )

    def _resume_draft_from_proposal(
        self,
        *,
        from_number: str,
        folio: dict,
        proposal: WhatsappExtractionProposal,
        message_sids: List[str],
        bodies: List[str],
        burst_id: Optional[str] = None,
        send_message: bool = True,
    ) -> dict:
        self._ensure_flush_owner(from_number)
        mysql_db = None
        if MySQLSessionLocal is not None:
            mysql_db = MySQLSessionLocal()
        try:
            proposal = self._drop_known_vehicle_uncertainties(proposal, folio)
            new_pieces = self._lines_to_pieces(
                mysql_db, proposal, known_vehicle=folio.get("vehicle")
            )
            resolved_vehicle, vehicle_status = self._map_catalog_vehicle(
                mysql_db, proposal, bodies
            )
            self._apply_resolved_vehicle(proposal, resolved_vehicle, vehicle_status)
            new_vehicle = self._vehicle_from_proposal(proposal)
            merged_vehicle = self._merge_vehicle(folio.get("vehicle"), new_vehicle)
            merged_pieces = self._merge_pieces(folio.get("pieces") or [], new_pieces)

            folio_id = str(folio.get("_id") or folio.get("id") or "")
            patch: Dict[str, Any] = {"pieces": merged_pieces}
            if merged_vehicle is not None:
                patch["vehicle"] = merged_vehicle
            updated = folio_service.update(folio_id, patch)
            return self._finalize_linked_draft(
                from_number=from_number,
                folio=updated,
                proposal=proposal,
                message_sids=message_sids,
                burst_id=burst_id,
                group_id=str(folio.get("origin_group_id") or ""),
                creator_uid=folio.get("creator_user"),
                mysql_db=mysql_db,
                session={"messages": [{"message_sid": sid} for sid in message_sids if sid]},
                bodies=bodies,
                processing_status="draft_resumed",
                headline="Borrador actualizado en Eassymo POS.",
                send_message=send_message,
            )
        finally:
            if mysql_db is not None:
                mysql_db.close()

    def _replay_linked_draft(
        self,
        from_number: str,
        message_sids: List[str],
        burst_id: str,
    ) -> bool:
        """If this burst already created a draft, send that link again.

        A flush can die after the folio exists and before WhatsApp gets the
        link. Recovery must not open a second draft.
        """
        for sid in message_sids:
            if not sid:
                continue
            doc = inbound_repo.find_by_message_sid(sid) or {}
            if not isinstance(doc, dict):
                continue
            folio_id = str(doc.get("folio_id") or "").strip()
            if not folio_id:
                continue
            folio = folio_service.get(folio_id)
            self._send_existing_draft_link(
                from_number,
                folio,
                message_sids,
                burst_id=burst_id,
            )
            return True
        return False

    def _send_existing_draft_link(
        self,
        from_number: str,
        folio: dict,
        message_sids: List[str],
        *,
        burst_id: Optional[str] = None,
    ) -> None:
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        share_token = str(folio.get("share_token") or "")
        self._remember_share_token(
            from_number,
            share_token,
            message_sids,
            folio_id,
            processing_status="draft_resumed",
            burst_id=burst_id,
        )
        self._send_draft_link_message(
            from_number,
            folio,
            headline="Borrador ya existe en Eassymo POS.",
            burst_id=burst_id,
        )

    @staticmethod
    def _message_type_of(message: dict) -> str:
        raw = str((message or {}).get("message_type") or "").strip().lower()
        if raw:
            return raw
        meta = (message or {}).get("channel_metadata")
        if isinstance(meta, str) and meta.strip():
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = None
        if isinstance(meta, dict):
            return str(meta.get("type") or "").strip().lower()
        return ""

    @classmethod
    def _is_audio_message(cls, message: dict) -> bool:
        return cls._message_type_of(message) == "audio"

    def _buffer_message(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "message_sid": payload.get("message_sid"),
            "body": payload.get("body") or "",
            "forwarded": bool(payload.get("forwarded")),
            "received_at": datetime.now(timezone.utc),
            "whatsapp_message_id": payload.get("whatsapp_message_id"),
            "original_replied_message_sid": payload.get(
                "original_replied_message_sid"
            ),
            "channel_metadata": payload.get("channel_metadata"),
            "message_type": self._message_type_of(payload),
            "media_urls": list(payload.get("media_urls") or []),
        }

    def _log_moderation_event(
        self,
        *,
        phone_e164: str,
        group_id: str,
        uid: str,
        burst_id: str,
        message_sid: str,
        category: str,
        action: str,
        snippet: str,
        mode: str,
        now: datetime,
    ) -> None:
        mod_repo.log_event(
            {
                "created_at": now,
                "phone_masked": _mask_phone_local(phone_e164),
                "phone_e164": phone_e164,
                "group_id": group_id,
                "uid": uid,
                "burst_id": burst_id,
                "message_sid": message_sid,
                "category": category,
                "action": action,
                "snippet": (snippet or "")[:160],
                "mode": mode,
            }
        )

    def _record_moderation_strike(
        self,
        *,
        phone: str,
        phone_e164: str,
        group_id: str,
        store_name: str,
        uid: str,
        burst_id: str,
        message_sid: str,
        category: str,
        snippet: str,
        cfg: Any,
        now: datetime,
    ) -> bool:
        if not phone_e164 or cfg.moderation_mode == "off":
            return False
        if cfg.moderation_mode == "shadow":
            self._log_moderation_event(
                phone_e164=phone_e164,
                group_id=group_id,
                uid=uid,
                burst_id=burst_id,
                message_sid=message_sid,
                category=category,
                action="would_mute",
                snippet=snippet,
                mode="shadow",
                now=now,
            )
            return False

        res = mod_repo.record_strike(
            phone_e164,
            group_id=group_id,
            uid=uid,
            reason=category,
            threshold=cfg.mute_strike_threshold,
            mute_first_seconds=cfg.mute_first_seconds,
            mute_repeat_seconds=cfg.mute_repeat_seconds,
            now=now,
        )
        action = str((res or {}).get("action") or "strike")
        muted_now = action in ("muted_30m", "muted_24h")
        should_notify = bool((res or {}).get("should_notify"))
        muted_until = _aware_utc((res or {}).get("muted_until"))
        self._log_moderation_event(
            phone_e164=phone_e164,
            group_id=group_id,
            uid=uid,
            burst_id=burst_id,
            message_sid=message_sid,
            category=category,
            action=action if muted_now else "rejected",
            snippet=snippet,
            mode="enforce",
            now=now,
        )
        if not should_notify:
            return muted_now
        resolved_store = store_name
        if not resolved_store and group_id:
            try:
                resolved_store = self._group_name(group_id)
            except Exception:
                resolved_store = "Tienda"
        masked = _mask_phone_local(phone_e164)
        try:
            self.usage_notifier.push_admins_moderation(
                group_id, resolved_store or "Tienda", masked, category, action
            )
        except Exception:
            logger.warning("whatsapp_moderation: push_admins_moderation failed", exc_info=True)
        if action == "muted_24h":
            try:
                self.usage_notifier.push_managers_audio_mute(
                    group_id,
                    resolved_store or "Tienda",
                    masked,
                    _format_duration_label(cfg.mute_repeat_seconds),
                )
            except Exception:
                logger.warning("whatsapp_moderation: push_managers_audio_mute failed", exc_info=True)
        if muted_until is not None and mod_repo.mark_mute_notified(phone_e164, muted_until):
            self._send_bot_message(
                phone or phone_e164,
                AUDIO_MUTED,
                burst_id=burst_id,
                kind="bot_notice",
            )
        return muted_now

    def _transcribe_burst(
        self,
        session: dict,
        *,
        group_id: Optional[str],
        burst_id: str,
        usage_ctx: Optional[UsageContext],
        from_number: str = "",
        original_replied_message_sid: Optional[str] = None,
    ) -> Tuple[List[str], str, bool, bool]:
        messages = session.get("messages") or []
        if not any(self._is_audio_message(msg) for msg in messages):
            return self._session_bodies(session), "", False, False

        cfg = bot_config(group_id)
        audio_started = time.perf_counter()
        bodies: List[str] = []
        quotes: List[Tuple[str, bool]] = []
        needs_audio_failure = False
        had_audio = False
        phone = from_number or str(session.get("from_number") or "")
        phone_e164 = normalize_phone_e164(phone) if phone else ""
        uid = str((usage_ctx.uid if usage_ctx else session.get("creator_uid")) or "")
        group_key = str(group_id or "")
        store_name = str(session.get("group_name") or "")
        heard_state = _flush_heard_state.get()
        sent_notices: set[str] = set()

        def _mark_audio_handled() -> None:
            if heard_state is not None:
                heard_state["audio_handled"] = True

        def _mark_silent_drop() -> None:
            reply_state = _flush_reply_state.get()
            if reply_state is not None:
                reply_state["replied"] = True

        def _send_notice_once(key: str, text: str) -> None:
            if key in sent_notices:
                return
            sent_notices.add(key)
            if phone:
                self._send_bot_message(phone, text, burst_id=burst_id, kind="bot_notice")
            else:
                _mark_silent_drop()

        text_bodies_only = [
            body
            for body in (
                (m.get("body") or "").strip()
                for m in messages
                if not self._is_audio_message(m)
            )
            if body and classify_body(body) == "content"
        ]

        try:
            rules: dict = {}
            non_lexical_tokens = None
            now = datetime.now(timezone.utc)

            if cfg.transcription_mode in ("shadow", "on"):
                rules = mod_repo.get_rules() or {}
                non_lexical_tokens = rules.get("non_lexical_tokens")

                # 1. Active per-phone audio mute (before download/Whisper).
                if phone_e164 and cfg.moderation_mode == "enforce":
                    phone_state = mod_repo.get_phone_state(phone_e164) or {}
                    muted_until = _aware_utc(phone_state.get("audio_muted_until"))
                    if muted_until is not None and muted_until > now:
                        if cfg.transcription_mode == "on":
                            _mark_audio_handled()
                            if mod_repo.mark_mute_notified(phone_e164, muted_until):
                                _send_notice_once("muted", AUDIO_MUTED)
                            elif not text_bodies_only:
                                _mark_silent_drop()
                        return text_bodies_only, "", False, True

                # 2. Global circuit breaker & store quota pre-flight.
                is_follow_up = self._may_be_follow_up(
                    group_key,
                    uid or None,
                    original_replied_message_sid,
                )
                preflight = self._meter(
                    "can_process_audio",
                    self.usage.can_process_audio,
                    group_key,
                    is_follow_up=is_follow_up,
                    now=now,
                )
                if isinstance(preflight, tuple) and len(preflight) == 2:
                    allowed, pf_reason = preflight
                    if not allowed:
                        if pf_reason == "circuit_breaker":
                            if mod_repo.mark_mute_notified(
                                "system:circuit_breaker",
                                now + timedelta(seconds=3600),
                            ):
                                try:
                                    if bot_config(None).transcription_mode != "off":
                                        set_global_bot_config(
                                            {"transcription_mode": "off"},
                                            "system:circuit_breaker",
                                        )
                                except Exception:
                                    logger.warning(
                                        "Failed to auto-trip transcription_mode on circuit breaker",
                                        exc_info=True,
                                    )
                                try:
                                    self.usage_notifier.push_admins_circuit_breaker(pf_reason)
                                except Exception:
                                    logger.warning(
                                        "Failed to notify admins on circuit breaker",
                                        exc_info=True,
                                    )
                                self._log_moderation_event(
                                    phone_e164=phone_e164,
                                    group_id=group_key,
                                    uid=uid,
                                    burst_id=burst_id,
                                    message_sid="",
                                    category="circuit_breaker",
                                    action="blocked",
                                    snippet="",
                                    mode="enforce",
                                    now=now,
                                )
                            return text_bodies_only, "", (cfg.transcription_mode == "on"), True
                        if pf_reason == "quota_audio":
                            self._log_moderation_event(
                                phone_e164=phone_e164,
                                group_id=group_key,
                                uid=uid,
                                burst_id=burst_id,
                                message_sid="",
                                category=pf_reason,
                                action="rejected",
                                snippet=pf_reason,
                                mode="enforce",
                                now=now,
                            )
                            if cfg.transcription_mode == "on":
                                _mark_audio_handled()
                                _send_notice_once("limit", AUDIO_LIMIT_REACHED)
                            return text_bodies_only, "", False, True
                        if pf_reason == "quota_store":
                            self._log_moderation_event(
                                phone_e164=phone_e164,
                                group_id=group_key,
                                uid=uid,
                                burst_id=burst_id,
                                message_sid="",
                                category=pf_reason,
                                action="rejected",
                                snippet=pf_reason,
                                mode="enforce",
                                now=now,
                            )
                            if cfg.transcription_mode == "on":
                                if text_bodies_only:
                                    return text_bodies_only, "", False, True
                                snap = (
                                    self._meter(
                                        "snapshot",
                                        self.usage.snapshot,
                                        group_key,
                                        uid=uid or None,
                                        now=now,
                                    )
                                    if usage_ctx is not None
                                    else None
                                )
                                if snap is not None and usage_ctx is not None:
                                    self._send_usage_block(
                                        phone,
                                        usage_ctx,
                                        UsageLimitReached("quota", snap),
                                        burst_id,
                                        store_name or None,
                                    )
                                _mark_silent_drop()
                                _mark_audio_handled()
                            return text_bodies_only, "", False, True

                # 3. Rolling per-phone limits (10 min & 24 h).
                if phone_e164 and cfg.moderation_mode != "off":
                    hits_10m = int(mod_repo.count_audio_in_window(phone_e164, 600, now) or 0)
                    hits_24h = int(mod_repo.count_audio_in_window(phone_e164, 86400, now) or 0)
                    if hits_10m >= cfg.max_audio_per_10min or hits_24h >= cfg.max_audio_per_day:
                        self._log_moderation_event(
                            phone_e164=phone_e164,
                            group_id=group_key,
                            uid=uid,
                            burst_id=burst_id,
                            message_sid="",
                            category="audio_flood",
                            action="rejected" if cfg.moderation_mode == "enforce" else "would_block",
                            snippet="",
                            mode=cfg.moderation_mode,
                            now=now,
                        )
                        if cfg.moderation_mode == "enforce":
                            if cfg.transcription_mode == "on":
                                _mark_audio_handled()
                                _send_notice_once("limit", AUDIO_LIMIT_REACHED)
                            return text_bodies_only, "", False, True

            audio_processed = 0
            burst_cap_hit = False
            muted_mid_burst = False

            for message in messages:
                if self._is_audio_message(message):
                    had_audio = True
                    sid = message.get("message_sid")
                    media_ids = message.get("media_ids") or message.get("media_urls") or []
                    media_id = str(media_ids[0]).strip() if media_ids else ""

                    if cfg.transcription_mode == "off":
                        needs_audio_failure = True
                        continue

                    if muted_mid_burst:
                        continue

                    if audio_processed >= cfg.max_audio_per_burst:
                        burst_cap_hit = True
                        continue

                    audio_sha256, audio_voice = _audio_metadata_of(message)
                    if cfg.reject_non_voice_audio and audio_voice is False:
                        if cfg.transcription_mode == "on":
                            if sid:
                                inbound_repo.update_fields(
                                    sid,
                                    {
                                        "message_type": "audio",
                                        "transcription_status": "failed:non_speech",
                                    },
                                )
                            _mark_audio_handled()
                            _send_notice_once("non_speech", AUDIO_NON_SPEECH)
                        continue

                    if not media_id:
                        if cfg.transcription_mode == "on":
                            if sid:
                                inbound_repo.update_fields(
                                    sid,
                                    {
                                        "message_type": "audio",
                                        "transcription_status": "failed:missing_media",
                                    },
                                )
                            needs_audio_failure = True
                        else:
                            logger.warning(
                                "WhatsApp shadow audio missing media_id sid=%s burst_id=%s",
                                sid,
                                burst_id,
                            )
                        continue

                    cached = (
                        cache_repo.get(group_key, audio_sha256)
                        if (audio_sha256 and group_key)
                        else None
                    )
                    cache_hit = False
                    if isinstance(cached, dict) and isinstance(cached.get("text"), str):
                        cache_hit = True
                        audio_processed += 1
                        result = TranscriptResult(
                            text=cached["text"],
                            seconds=float(cached.get("seconds") or 0.0),
                            cut=bool(cached.get("cut")),
                            provider=str(cached.get("provider") or ""),
                            model=str(cached.get("model") or ""),
                        )
                    else:
                        try:
                            audio_bytes, mime = self.whatsapp_service.download_media(
                                media_id, max_bytes=cfg.audio_max_bytes
                            )
                            audio_processed += 1
                            if phone_e164:
                                mod_repo.record_audio_hit(phone_e164, now)
                            result = self.transcriber.transcribe(
                                audio_bytes,
                                mime,
                                max_seconds=cfg.audio_max_seconds,
                                non_lexical_tokens=non_lexical_tokens,
                            )
                        except (MediaDownloadError, TranscriptionError) as exc:
                            reason = exc.reason
                            logger.warning(
                                "WhatsApp audio transcription failed mode=%s sid=%s reason=%s",
                                cfg.transcription_mode,
                                sid,
                                reason,
                            )
                            if cfg.transcription_mode == "on":
                                if sid:
                                    inbound_repo.update_fields(
                                        sid,
                                        {
                                            "message_type": "audio",
                                            "transcription_status": f"failed:{reason}",
                                        },
                                    )
                                if reason == "non_speech":
                                    _mark_audio_handled()
                                    _send_notice_once("non_speech", AUDIO_NON_SPEECH)
                                else:
                                    needs_audio_failure = True
                            if reason == "non_speech":
                                if self._record_moderation_strike(
                                    phone=phone,
                                    phone_e164=phone_e164,
                                    group_id=group_key,
                                    store_name=store_name,
                                    uid=uid,
                                    burst_id=burst_id,
                                    message_sid=str(sid or ""),
                                    category="non_speech",
                                    snippet="",
                                    cfg=cfg,
                                    now=now,
                                ):
                                    muted_mid_burst = True
                            continue
                        except Exception as exc:
                            logger.warning(
                                "WhatsApp audio transcription error mode=%s sid=%s err=%s",
                                cfg.transcription_mode,
                                sid,
                                exc,
                            )
                            if cfg.transcription_mode == "on":
                                if sid:
                                    inbound_repo.update_fields(
                                        sid,
                                        {
                                            "message_type": "audio",
                                            "transcription_status": "failed:error",
                                        },
                                    )
                                needs_audio_failure = True
                            continue

                    if not cache_hit and usage_ctx is not None:
                        self._meter(
                            "record_audio",
                            self.usage.record_audio,
                            usage_ctx,
                            media_id,
                            result.seconds,
                            status="ok",
                            provider=result.provider,
                            model=result.model,
                        )

                    if cfg.transcription_mode == "shadow":
                        try:
                            shadow_repo.insert(
                                {
                                    "message_sid": sid,
                                    "group_id": group_key,
                                    "burst_id": burst_id,
                                    "text": result.text,
                                    "seconds": result.seconds,
                                    "cut": result.cut,
                                    "provider": result.provider,
                                    "model": result.model,
                                    "created_at": datetime.now(timezone.utc),
                                }
                            )
                        except Exception:
                            logger.exception(
                                "Failed to persist WhatsApp shadow transcript"
                            )
                        continue

                    final_text = result.text
                    if cfg.moderation_mode != "off":
                        decision = self.moderation_service.check_text(
                            result.text, rules=rules
                        )
                        if decision.action in ("block_severe", "block_abuse_only"):
                            category = decision.category or (
                                "abuse_severe"
                                if decision.action == "block_severe"
                                else "abuse_only"
                            )
                            if cfg.moderation_mode == "enforce":
                                if sid:
                                    inbound_repo.update_fields(
                                        sid,
                                        {
                                            "message_type": "audio",
                                            "transcription_status": f"blocked:{category}",
                                        },
                                    )
                                _mark_audio_handled()
                                _send_notice_once("abuse", AUDIO_ABUSE_REJECTED)
                                if self._record_moderation_strike(
                                    phone=phone,
                                    phone_e164=phone_e164,
                                    group_id=group_key,
                                    store_name=store_name,
                                    uid=uid,
                                    burst_id=burst_id,
                                    message_sid=str(sid or ""),
                                    category=category,
                                    snippet=result.text[:160],
                                    cfg=cfg,
                                    now=now,
                                ):
                                    muted_mid_burst = True
                                continue
                            self._log_moderation_event(
                                phone_e164=phone_e164,
                                group_id=group_key,
                                uid=uid,
                                burst_id=burst_id,
                                message_sid=str(sid or ""),
                                category=category,
                                action="would_block",
                                snippet=result.text[:160],
                                mode="shadow",
                                now=now,
                            )
                        elif decision.action == "mask":
                            if cfg.moderation_mode == "enforce":
                                self._log_moderation_event(
                                    phone_e164=phone_e164,
                                    group_id=group_key,
                                    uid=uid,
                                    burst_id=burst_id,
                                    message_sid=str(sid or ""),
                                    category="profanity_masked",
                                    action="masked",
                                    snippet=result.text[:160],
                                    mode="enforce",
                                    now=now,
                                )
                                final_text = decision.cleaned_text
                            else:
                                self._log_moderation_event(
                                    phone_e164=phone_e164,
                                    group_id=group_key,
                                    uid=uid,
                                    burst_id=burst_id,
                                    message_sid=str(sid or ""),
                                    category="profanity_masked",
                                    action="would_mask",
                                    snippet=result.text[:160],
                                    mode="shadow",
                                    now=now,
                                )

                    if not cache_hit and audio_sha256 and group_key:
                        cache_repo.put(
                            group_key,
                            audio_sha256,
                            {
                                "text": final_text,
                                "seconds": result.seconds,
                                "cut": bool(result.cut),
                                "provider": result.provider,
                                "model": result.model,
                            },
                        )

                    if sid:
                        inbound_repo.update_fields(
                            sid,
                            {
                                "message_type": "audio",
                                "transcript_text": final_text,
                                "audio_seconds": result.seconds,
                                "audio_cut": result.cut,
                                "transcription_status": "ok",
                            },
                        )
                    bodies.append(final_text)
                    quotes.append((final_text, bool(result.cut)))
                else:
                    body = (message.get("body") or "").strip()
                    if body and classify_body(body) == "content":
                        bodies.append(body)

            if burst_cap_hit and cfg.transcription_mode == "on":
                _send_notice_once(
                    "burst_cap",
                    audio_burst_cap_notice(cfg.max_audio_per_burst),
                )
        finally:
            _record_stage("audio_ms", audio_started)

        heard_block = heard_lines(quotes, max_seconds=cfg.audio_max_seconds)
        return bodies, heard_block, needs_audio_failure, had_audio

    def _session_bodies(self, session: dict) -> List[str]:
        bodies: List[str] = []
        for message in session.get("messages") or []:
            body = (message.get("body") or "").strip()
            if not body:
                continue
            if classify_body(body) != "content":
                continue
            bodies.append(body)
        return bodies

    def _session_exceeded_max_wait(self, session: dict) -> bool:
        started_at = session.get("started_at")
        if not started_at:
            return False
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
        return elapsed >= self.max_collect_seconds

    def _clear_session(self, from_number: str) -> None:
        session_repo.delete_session(from_number)

    def _open_collect_session(
        self,
        from_number: str,
        *,
        group_id: str,
        creator_uid: Optional[str],
        group_name: str,
    ) -> dict:
        return session_repo.open_session(
            from_number,
            group_id=group_id,
            creator_uid=creator_uid,
            group_name=group_name,
        )

    def _ensure_collect_session(
        self,
        from_number: str,
        *,
        group_id: str,
        creator_uid: Optional[str],
        group_name: str,
    ) -> dict:
        return session_repo.ensure_collecting_session(
            from_number,
            group_id=group_id,
            creator_uid=creator_uid,
            group_name=group_name,
        )

    def _flush_still_owned(self, from_number: str, flush_token: str) -> bool:
        if not flush_token:
            return True
        current = session_repo.get_by_phone(from_number)
        return bool(
            current
            and current.get("status") == STATUS_FLUSHING
            and str(current.get("flush_token") or "") == flush_token
        )

    def _ensure_flush_owner(self, from_number: str) -> None:
        state = _flush_reply_state.get()
        if not state or not state.get("token"):
            return
        if not self._flush_still_owned(from_number, str(state["token"])):
            raise _FlushSuperseded()

    def _finish_flush_if_owned(
        self, from_number: str, flush_token: str, state: dict
    ) -> None:
        if not self._flush_still_owned(from_number, flush_token):
            return
        if not state.get("replied"):
            try:
                self._send_bot_message(
                    from_number,
                    _FLUSH_FAILURE_MESSAGE,
                    kind="bot_error",
                )
            except Exception:
                logger.exception(
                    "Failed to send flush failure notice to %s", from_number
                )
                return
        try:
            session_repo.finish_session(from_number)
        except Exception:
            logger.exception("Failed to clear intake session for %s", from_number)

    def recover_stuck_sessions(self, *, abandon_all_flushing: bool = False) -> None:
        """Finish bursts whose debounce thread died after the processing ack."""
        now = datetime.now(timezone.utc)
        session_repo.reclaim_abandoned_flushes(
            now,
            min_age_seconds=None if abandon_all_flushing else STALE_FLUSH_SECONDS,
        )
        for session in session_repo.find_due_collecting(now):
            phone = session.get("from_number")
            if not phone:
                continue
            try:
                self.flush_if_ready(phone, int(session.get("generation") or 0))
            except Exception:
                logger.exception("Recovery flush failed for %s", phone)

    def _schedule_debounce_result(
        self, from_number: str, generation: int, flush_at
    ) -> Dict[str, Any]:
        return {
            "schedule_debounce": True,
            "from_number": from_number,
            "generation": generation,
            "flush_at": flush_at,
        }

    def _draft_link_for_folio(self, folio: dict) -> str:
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        share_token = str(folio.get("share_token") or "")
        version = str(folio.get("updated_at") or "")
        return self._draft_preview_link(share_token, folio_id, version=version or None)

    def _ensure_sibling_uid(self, folio: dict) -> Tuple[dict, str]:
        current = str(folio.get("sibling_uid") or "").strip()
        if current:
            return folio, current
        sibling_uid = str(folio.get("specific_order_uid") or "").strip() or uuid4().hex
        folio_id = str(folio.get("_id") or folio.get("id") or "")
        updated = folio_service.update(folio_id, {"sibling_uid": sibling_uid})
        return updated, sibling_uid

    def _folios_for_sibling_message(self, anchor: dict, created: dict) -> List[dict]:
        uid = str(created.get("sibling_uid") or anchor.get("sibling_uid") or "").strip()
        found = None
        if uid:
            try:
                found = folio_service.list_sibling_folios(uid)
            except Exception:
                logger.exception("Failed to list sibling drafts")
                found = None
        if isinstance(found, list) and len(found) >= 2:
            return found
        return [anchor, created]

    def _sibling_drafts_message(self, folios: List[dict]) -> str:
        lines = [
            "Borrador listo en Eassymo POS.",
            f"Son {len(folios)} vehículos, así que quedó un borrador por cada uno:",
            "",
        ]
        for folio in folios:
            label = self._folio_vehicle_label(folio) or str(folio.get("folio_code") or "Borrador")
            lines.append(label)
            lines.append(self._draft_link_for_folio(folio))
            lines.extend(clarify.alert_lines(folio))
            lines.append("")
        return "\n".join(lines).strip()

    def _create_draft_from_proposal(
        self,
        *,
        from_number: str,
        group_id: str,
        creator_uid: Optional[str],
        store_name: str,
        proposal: WhatsappExtractionProposal,
        message_sids: List[str],
        primary_intake_id: Optional[str],
        bodies: Optional[List[str]] = None,
        burst_id: Optional[str] = None,
        session: Optional[dict] = None,
        sibling_of: Optional[dict] = None,
        send_message: bool = True,
        apply_reactions: bool = True,
    ) -> dict:
        self._ensure_flush_owner(from_number)
        mysql_db = None
        if MySQLSessionLocal is not None:
            mysql_db = MySQLSessionLocal()
        try:
            pieces = self._lines_to_pieces(mysql_db, proposal)
            resolved_vehicle, vehicle_status = self._map_catalog_vehicle(
                mysql_db, proposal, bodies or []
            )
            self._apply_resolved_vehicle(proposal, resolved_vehicle, vehicle_status)
            vehicle = self._vehicle_from_proposal(proposal)
            sibling_anchor = None
            sibling_uid = None
            if sibling_of is not None:
                sibling_anchor, sibling_uid = self._ensure_sibling_uid(sibling_of)
            folio_payload: Dict[str, Any] = {
                "origin_group_id": group_id,
                "source": "whatsapp",
                "whatsapp_intake_id": primary_intake_id or (message_sids[0] if message_sids else None),
                "vehicle": vehicle,
                "pieces": pieces,
                "customer": {"type": "guest"},
            }
            if sibling_uid:
                folio_payload["sibling_uid"] = sibling_uid
            created = folio_service.create(
                folio_payload,
                creator_uid=creator_uid,
                group_id=group_id,
            )
            message_body = None
            if sibling_anchor is not None and sibling_uid:
                created_with_uid = {**created, "sibling_uid": created.get("sibling_uid") or sibling_uid}
                message_body = self._sibling_drafts_message(
                    self._folios_for_sibling_message(sibling_anchor, created_with_uid)
                )
            return self._finalize_linked_draft(
                from_number=from_number,
                folio=created,
                proposal=proposal,
                message_sids=message_sids,
                burst_id=burst_id,
                group_id=group_id,
                creator_uid=creator_uid,
                mysql_db=mysql_db,
                session=session,
                bodies=bodies or [],
                processing_status="draft_created",
                headline="Borrador listo en Eassymo POS.",
                message_body=message_body,
                send_message=send_message,
                apply_reactions=apply_reactions,
            )
        finally:
            if mysql_db is not None:
                mysql_db.close()

    def _send_extraction_failure(
        self,
        from_number: str,
        message_sids: List[str],
        *,
        status: str,
        error: str,
        user_message: str,
        burst_id: Optional[str] = None,
    ) -> None:
        fields: Dict[str, Any] = {
            "extraction_status": status,
            "extraction_error": error[:500],
        }
        if burst_id:
            fields["burst_id"] = burst_id
        for sid in message_sids:
            if sid:
                inbound_repo.update_fields(sid, fields)
        self._send_bot_message(
            from_number, user_message, burst_id=burst_id, kind="bot_error"
        )

    def _handled_after_failed_extraction(
        self,
        on_failure: Callable[[], bool],
        message_sids: List[str],
        *,
        error: str,
        burst_id: Optional[str],
    ) -> bool:
        fields: Dict[str, Any] = {"extraction_status": "failed", "extraction_error": error[:500]}
        if burst_id:
            fields["burst_id"] = burst_id
        for sid in message_sids:
            if sid:
                inbound_repo.update_fields(sid, fields)
        try:
            return bool(on_failure())
        except (_FlushSuperseded, UsageLimitReached):
            raise
        except Exception:
            logger.exception("Fallback after failed extraction also failed")
            return False

    def _answer_quoted_draft(
        self,
        *,
        from_number: str,
        bodies: List[str],
        message_sids: List[str],
        group_id: str,
        creator_uid: Optional[str],
        burst_id: Optional[str],
        quoted_sid: Optional[str],
    ) -> bool:
        """A reply quoting one of our draft messages answers that draft's open questions.

        Only for a quote of our own message: a loose message could be a new request.
        """
        quoted = self._inbound_doc(quoted_sid) if quoted_sid else {}
        folio_id = str(quoted.get("folio_id") or "") if quoted.get("direction") == "outbound" else ""
        if not folio_id:
            return False
        try:
            folio = folio_service.get(folio_id)
        except Exception:
            return False
        open_items = clarify.open_questions(folio or {})
        if not open_items:
            return False
        answer_text = " ".join(_strip_draft_boilerplate(bodies)).strip() or " ".join(bodies).strip()
        return self._handle_complement_or_answer(
            from_number=from_number,
            folio=folio,
            question=open_items[0] if len(open_items) == 1 else None,
            answer_text=answer_text,
            message_sids=message_sids,
            burst_id=burst_id,
            group_id=group_id,
            creator_uid=creator_uid,
            quoted_sid=quoted_sid,
        )

    def _flush_session(self, from_number: str, session: dict) -> None:
        token = str(session.get("flush_token") or "")
        state = {"replied": False, "token": token}
        timing = {
            "collect_ms": _collect_wait_ms(session),
            "audio_ms": 0,
            "model_ms": 0,
            "catalog_ms": 0,
            "send_ms": 0,
        }
        ctx = _flush_reply_state.set(state)
        timing_ctx = _draft_timing.set(timing)
        try:
            self._flush_session_body(from_number, session)
        except _FlushSuperseded:
            logger.info("WhatsApp flush superseded for %s", from_number)
        except Exception:
            logger.exception("WhatsApp flush failed for %s", from_number)
        finally:
            _flush_reply_state.reset(ctx)
            try:
                self._finish_flush_if_owned(from_number, token, state)
            finally:
                logger.info(
                    "WhatsApp draft timing from=%s collect_ms=%s audio_ms=%s model_ms=%s catalog_ms=%s send_ms=%s",
                    from_number,
                    timing["collect_ms"],
                    timing["audio_ms"],
                    timing["model_ms"],
                    timing["catalog_ms"],
                    timing["send_ms"],
                )
                _draft_timing.reset(timing_ctx)

    def _flush_session_body(self, from_number: str, session: dict) -> None:
        burst_id = uuid4().hex
        group_id = session.get("group_id")
        usage_ctx = (
            UsageContext(
                group_id=str(group_id),
                uid=str(session.get("creator_uid") or ""),
                burst_id=_usage_burst_id(session) or burst_id,
            )
            if group_id
            else None
        )
        heard_token = _flush_heard_state.set({"block": "", "sent": False, "audio_handled": False})
        usage_token = _usage_ctx_var.set(usage_ctx)
        try:
            created_draft = self._flush_burst(from_number, session, burst_id, usage_ctx)
        except UsageLimitReached as exc:
            if usage_ctx is not None:
                if usage_ctx.reserved:  # token ceiling hit after the reserve
                    self._meter("refund", self.usage.refund, usage_ctx)
                self._send_usage_block(
                    from_number, usage_ctx, exc, burst_id, session.get("group_name")
                )
            return
        except _FlushSuperseded:
            raise  # a successor flush with the same sids reuses the reservation
        except Exception:
            if usage_ctx is not None and usage_ctx.reserved:
                self._meter("refund", self.usage.refund, usage_ctx)
            raise
        finally:
            _usage_ctx_var.reset(usage_token)
            _flush_heard_state.reset(heard_token)
        if usage_ctx is None:
            return
        if usage_ctx.reserved and not created_draft:
            # Follow-ups, resends and replies with no request are free.
            self._meter("refund", self.usage.refund, usage_ctx)
        self._send_usage_warning(
            from_number, usage_ctx, burst_id, session.get("group_name")
        )

    def _flush_burst(
        self,
        from_number: str,
        session: dict,
        burst_id: str,
        usage_ctx: Optional[UsageContext],
    ) -> bool:
        """Run one burst. True only when it created a new draft (the solicitud is kept)."""
        self._stamp_burst_messages(session, burst_id=burst_id, from_number=from_number)
        message_sids = [
            message.get("message_sid")
            for message in (session.get("messages") or [])
            if message.get("message_sid")
        ]
        bodies = self._session_bodies(session)
        group_id = session.get("group_id")
        creator_uid = session.get("creator_uid")
        store_name = session.get("group_name") or self._group_name(group_id or "")
        primary_intake_id = None
        original_replied_message_sid = self._latest_original_reply_sid(message_sids)
        if session.get("messages"):
            first_sid = session["messages"][0].get("message_sid")
            if first_sid:
                existing = inbound_repo.find_by_message_sid(first_sid)
                if existing and existing.get("_id"):
                    primary_intake_id = str(existing["_id"])
                else:
                    primary_intake_id = first_sid

        self._ensure_flush_owner(from_number)
        # Access may have been revoked while the burst was buffering.
        if not self.identity_service.is_entitled(creator_uid, group_id):
            self._send_bot_message(
                from_number,
                NO_ACCESS_MESSAGE,
                burst_id=burst_id,
                kind="bot_error",
            )
            self._clear_session(from_number)
            return
        if self._replay_linked_draft(from_number, message_sids, burst_id):
            return

        phone_e164 = normalize_phone_e164(from_number)
        phone_state = mod_repo.get_phone_state(phone_e164) or {}
        if phone_state.get("bot_blocked"):
            cfg = bot_config(group_id)
            if cfg.moderation_mode == "enforce":
                now = datetime.now(timezone.utc)
                notified_until = _aware_utc(phone_state.get("bot_block_notified_until"))
                should_notify = notified_until is None or notified_until <= now
                if should_notify and mod_repo.mark_bot_block_notified(
                    phone_e164,
                    now + timedelta(seconds=_BOT_BLOCK_NOTIFY_SECONDS),
                ):
                    self._send_bot_message(
                        from_number,
                        AUDIO_BOT_BLOCKED,
                        burst_id=burst_id,
                        kind="bot_notice",
                    )
                else:
                    reply_state = _flush_reply_state.get()
                    if reply_state is not None:
                        reply_state["replied"] = True
                return False

        bodies, heard_block, needs_audio_failure, had_audio = self._transcribe_burst(
            session,
            group_id=group_id,
            burst_id=burst_id,
            usage_ctx=usage_ctx,
            from_number=from_number,
            original_replied_message_sid=original_replied_message_sid,
        )
        heard_state = _flush_heard_state.get()
        if heard_state is not None:
            heard_state["block"] = heard_block
        if needs_audio_failure:
            self._send_bot_message(
                from_number,
                AUDIO_FAILURE,
                burst_id=burst_id,
                kind="bot_error",
            )

        if not bodies:
            if had_audio and (
                needs_audio_failure or (heard_state and heard_state.get("audio_handled"))
            ):
                return False
            self._send_bot_message(
                from_number,
                "No recibimos mensajes para interpretar. "
                "Envía auto y piezas, o escribe PEDIDO para reenviar varios mensajes.",
                burst_id=burst_id,
                kind="bot_error",
            )
            return

        draft_token = self._resolve_resume_token(
            bodies, from_number, allow_last_draft=False
        )
        if draft_token or _has_draft_pointer(bodies):
            if self._try_fill_forwarded_answers(
                from_number=from_number,
                bodies=bodies,
                message_sids=message_sids,
                group_id=group_id or "",
                creator_uid=creator_uid,
                burst_id=burst_id,
            ):
                return
            token = draft_token or self._latest_share_token(from_number)
            resume_folio = self._load_folio_by_share_token(token) if token else None
            if not resume_folio:
                self._refuse_resume(
                    from_number,
                    message_sids,
                    "No encontramos ese borrador. Ábrelo en Eassymo POS "
                    "o envía auto y piezas para crear uno nuevo.",
                    burst_id=burst_id,
                )
                return
            self._handle_resume(
                from_number=from_number,
                resume_folio=resume_folio,
                group_id=group_id or "",
                creator_uid=creator_uid,
                store_name=store_name,
                bodies=bodies,
                message_sids=message_sids,
                burst_id=burst_id,
                original_replied_message_sid=original_replied_message_sid,
            )
            return

        extract_bodies = bodies
        if not extract_bodies:
            self._send_bot_message(
                from_number,
                "No recibimos mensajes para interpretar. "
                "Envía auto y piezas, o escribe PEDIDO para reenviar varios mensajes.",
                burst_id=burst_id,
                kind="bot_error",
            )
            return

        # A new request uses one solicitud. At the limit, a burst that may be a
        # follow-up still reaches the model (free, under the token ceiling); the
        # block stands only if it turns out to be a new draft.
        pending_block: Optional[UsageLimitReached] = None
        if usage_ctx is not None:
            try:
                self._meter("reserve", self.usage.reserve, usage_ctx)
            except UsageLimitReached as exc:
                if not self._may_be_follow_up(
                    group_id or "", creator_uid, original_replied_message_sid
                ):
                    raise
                pending_block = exc
                self._meter("ensure_tokens_available", self.usage.ensure_tokens_available, usage_ctx)
        proposal = self._extract_proposal_or_fail(
            from_number=from_number,
            store_name=store_name,
            bodies=extract_bodies,
            message_sids=message_sids,
            burst_id=burst_id,
            usage_ctx=usage_ctx,
            counted=usage_ctx is not None and pending_block is None,
            on_failure=lambda: self._answer_quoted_draft(
                from_number=from_number,
                bodies=extract_bodies,
                message_sids=message_sids,
                group_id=group_id or "",
                creator_uid=creator_uid,
                burst_id=burst_id,
                quoted_sid=original_replied_message_sid,
            ),
        )
        if proposal is None:
            return
        self._ensure_flush_owner(from_number)

        if not self._proposal_has_content(proposal):
            if self._try_complement_before_resume(
                from_number=from_number,
                bodies=extract_bodies,
                message_sids=message_sids,
                group_id=group_id or "",
                creator_uid=creator_uid,
                burst_id=burst_id,
                original_replied_message_sid=original_replied_message_sid,
                proposal=proposal,
            ):
                return
            clarification = next(
                (item.reason for item in (proposal.uncertainties or []) if item.reason),
                None,
            )
            fields: Dict[str, Any] = {
                "extraction_status": "ready",
                "extraction_proposal": proposal.model_dump(mode="json"),
                "burst_id": burst_id,
            }
            for sid in message_sids:
                if sid:
                    inbound_repo.update_fields(sid, fields)
            if clarification:
                self._send_bot_message(
                    from_number, clarification, burst_id=burst_id, kind="bot_error"
                )
            else:
                self._send_bot_message(
                    from_number,
                    "Recibido. No detectamos una solicitud de refacciones clara. "
                    "Reenvía auto y piezas (ej: Jetta 2015, filtro de aire).",
                    burst_id=burst_id,
                    kind="bot_error",
                )
            return

        if self._is_full_new_request(proposal, extract_bodies):
            quoted = self._quoted_folio(original_replied_message_sid)
            if quoted and self._is_new_vehicle_request(proposal, quoted):
                can_resume, _refuse = self._can_resume_folio(
                    quoted, group_id=group_id or "", creator_uid=creator_uid
                )
                if can_resume:
                    return self._create_burst_draft(
                        pending_block,
                        from_number=from_number,
                        group_id=group_id,
                        creator_uid=creator_uid,
                        store_name=store_name,
                        proposal=proposal,
                        message_sids=message_sids,
                        primary_intake_id=primary_intake_id,
                        bodies=extract_bodies,
                        burst_id=burst_id,
                        session=session,
                        sibling_of=quoted,
                    )
            matched = self._find_resend_match_folio(
                from_number=from_number,
                proposal=proposal,
                group_id=group_id or "",
                creator_uid=creator_uid,
            )
            if matched:
                self._link_resend_to_existing_draft(
                    from_number=from_number,
                    folio=matched,
                    message_sids=message_sids,
                    burst_id=burst_id,
                    group_id=group_id or "",
                    creator_uid=creator_uid,
                )
                return
            return self._create_burst_draft(
                pending_block,
                from_number=from_number,
                group_id=group_id,
                creator_uid=creator_uid,
                store_name=store_name,
                proposal=proposal,
                message_sids=message_sids,
                primary_intake_id=primary_intake_id,
                bodies=extract_bodies,
                burst_id=burst_id,
                session=session,
            )

        if self._try_complement_before_resume(
            from_number=from_number,
            bodies=extract_bodies,
            message_sids=message_sids,
            group_id=group_id or "",
            creator_uid=creator_uid,
            burst_id=burst_id,
            original_replied_message_sid=original_replied_message_sid,
            proposal=proposal,
        ):
            return

        if not self._proposal_has_vehicle(proposal):
            resume_folio = self._quoted_folio(original_replied_message_sid)
            from_quote = resume_folio is not None
            if not resume_folio:
                last_token = self._latest_share_token(from_number)
                resume_folio = (
                    self._load_folio_by_share_token(last_token) if last_token else None
                )
            if resume_folio and self._bodies_name_other_year(
                resume_folio, extract_bodies
            ):
                # A year the draft does not have means another car, even when
                # the model never named it. Parts for it are a new request.
                return self._create_burst_draft(
                    pending_block,
                    from_number=from_number,
                    group_id=group_id,
                    creator_uid=creator_uid,
                    store_name=store_name,
                    proposal=proposal,
                    message_sids=message_sids,
                    primary_intake_id=primary_intake_id,
                    bodies=extract_bodies,
                    burst_id=burst_id,
                    session=session,
                    sibling_of=resume_folio if from_quote else None,
                )
            if resume_folio:
                can_resume, refuse_message = self._can_resume_folio(
                    resume_folio,
                    group_id=group_id or "",
                    creator_uid=creator_uid,
                )
                if can_resume:
                    self._resume_draft_from_proposal(
                        from_number=from_number,
                        folio=resume_folio,
                        proposal=proposal,
                        message_sids=message_sids,
                        bodies=extract_bodies,
                        burst_id=burst_id,
                    )
                    return
                self._refuse_resume(
                    from_number, message_sids, refuse_message or "", burst_id=burst_id
                )
                return
            self._refuse_resume(
                from_number,
                message_sids,
                "Falta el auto (marca, modelo, año). "
                "Reenvía esos datos con las piezas, o reenvía el enlace del borrador.",
                burst_id=burst_id,
            )
            return

        return self._create_burst_draft(
            pending_block,
            from_number=from_number,
            group_id=group_id,
            creator_uid=creator_uid,
            store_name=store_name,
            proposal=proposal,
            message_sids=message_sids,
            primary_intake_id=primary_intake_id,
            bodies=extract_bodies,
            burst_id=burst_id,
            session=session,
        )

    def flush_if_ready(self, from_number: str, generation: int) -> None:
        session = session_repo.get_by_phone(from_number)
        if not session or session.get("status") != STATUS_COLLECTING:
            return
        if not session.get("group_id"):
            return
        if int(session.get("generation") or 0) != generation:
            return
        acquired = session_repo.try_acquire_flush(from_number, generation)
        if not acquired:
            return
        self._flush_session(from_number, acquired)

    def _attempt_flush(self, from_number: str, generation: int) -> None:
        acquired = session_repo.try_acquire_flush(from_number, generation)
        if acquired:
            self._flush_session(from_number, acquired)

    def _should_suppress_processing_ack(
        self, group_id: str, from_number: str, payload: Dict[str, Any]
    ) -> bool:
        try:
            if bot_config(group_id).moderation_mode != "enforce":
                return False
            phone_e164 = normalize_phone_e164(from_number)
            if not phone_e164:
                return False
            phone_state = mod_repo.get_phone_state(phone_e164) or {}
            if phone_state.get("bot_blocked"):
                return True
            if self._is_audio_message(payload):
                muted_until = _aware_utc(phone_state.get("audio_muted_until"))
                if muted_until is not None and muted_until > datetime.now(timezone.utc):
                    return True
            return False
        except Exception:
            logger.warning(
                "whatsapp_moderation: ack suppression check failed (fail-open)",
                exc_info=True,
            )
            return False

    def _append_and_maybe_flush(
        self,
        *,
        from_number: str,
        payload: Dict[str, Any],
        group_id: str,
        creator_uid: Optional[str],
        group_name: str,
    ) -> Optional[Dict[str, Any]]:
        session = session_repo.get_by_phone(from_number)
        stranded_without_store = bool(
            group_id
            and session
            and session.get("status") == STATUS_COLLECTING
            and not session.get("group_id")
        )
        is_new_burst = (
            not session
            or session.get("status") != STATUS_COLLECTING
            or not session.get("messages")
            or stranded_without_store
        )
        if (
            not session
            or session.get("status") != STATUS_COLLECTING
            or stranded_without_store
        ):
            session = self._ensure_collect_session(
                from_number,
                group_id=group_id,
                creator_uid=creator_uid,
                group_name=group_name,
            )

        if is_new_burst and group_id and not self._should_suppress_processing_ack(
            group_id, from_number, payload
        ):
            self._send_bot_message(
                from_number,
                _processing_ack_message(),
                kind="bot_ack",
            )

        session, should_auto_flush, schedule_debounce = session_repo.append_message(
            from_number,
            self._buffer_message(payload),
            quiet_seconds=self.quiet_seconds,
        )
        if not session:
            return None

        if not session.get("group_id"):
            return None

        generation = int(session.get("generation") or 0)
        if should_auto_flush or self._session_exceeded_max_wait(session):
            self._attempt_flush(from_number, generation)
            return None

        if schedule_debounce:
            return self._schedule_debounce_result(
                from_number,
                generation,
                session.get("flush_at"),
            )
        return None

    def _buffer_pending_store_selection(
        self,
        *,
        from_number: str,
        payload: Dict[str, Any],
        creator_uid: Optional[str],
        reset_session: bool,
    ) -> None:
        if reset_session:
            self._clear_session(from_number)
        self._append_and_maybe_flush(
            from_number=from_number,
            payload=payload,
            group_id="",
            creator_uid=creator_uid,
            group_name="",
        )

    def process_inbound(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self.extract_enabled:
            return None

        inbound_id = payload.get("mongo_id")
        message_sid = payload.get("message_sid")
        from_number = payload.get("from_number")
        body = payload.get("body") or ""

        if not from_number or not message_sid:
            return None

        existing = inbound_repo.find_by_message_sid(message_sid)
        if existing and existing.get("folio_id"):
            logger.info("Inbound %s already linked to folio", message_sid)
            return None

        identity = self.identity_service.resolve(from_number, body, inbound_id)
        inbound_repo.update_fields(
            message_sid,
            {
                "identity_status": identity.status,
                "resolved_group_id": identity.group_id,
                "resolved_creator_uid": identity.creator_uid,
            },
        )

        if identity.status != "resolved" or not identity.group_id:
            if identity.message:
                self.whatsapp_service.send_text_message(from_number, identity.message)
            is_change_store = normalize_command(body) in CHANGE_STORE_COMMANDS
            if (
                identity.status == "pending_selection"
                and classify_body(body) == "content"
                and not is_change_store
            ):
                self._buffer_pending_store_selection(
                    from_number=from_number,
                    payload=payload,
                    creator_uid=identity.creator_uid,
                    reset_session=bool(identity.message),
                )
                return None
            self._clear_session(from_number)
            return None

        if identity.just_selected:
            store_name = identity.group_name or self._group_name(identity.group_id)
            session = session_repo.get_by_phone(from_number)
            has_buffered = bool(
                session
                and session.get("status") == STATUS_COLLECTING
                and session.get("messages")
            )
            if has_buffered:
                # Attach the store before any send: a failed send must not
                # leave the burst stranded in a store-less session.
                session = self._ensure_collect_session(
                    from_number,
                    group_id=identity.group_id,
                    creator_uid=identity.creator_uid,
                    group_name=store_name,
                )
            self._send_text_best_effort(
                from_number,
                _store_confirmation_message(store_name),
            )
            if has_buffered:
                self._send_bot_message(
                    from_number,
                    _processing_ack_message(),
                    kind="bot_ack",
                )
                generation = int(session.get("generation") or 0)
                self._attempt_flush(from_number, generation)
                return None
            self._clear_session(from_number)
            return None

        store_name = identity.group_name or self._group_name(identity.group_id)
        body_kind = classify_body(body)

        if body_kind == "start":
            self._open_collect_session(
                from_number,
                group_id=identity.group_id,
                creator_uid=identity.creator_uid,
                group_name=store_name,
            )
            self.whatsapp_service.send_text_message(from_number, _collect_burst_message())
            return None

        if body_kind == "cancel":
            session_repo.bump_generation(from_number)
            self._clear_session(from_number)
            self.whatsapp_service.send_text_message(
                from_number,
                "Solicitud cancelada. Escribe PEDIDO o envía auto y piezas cuando quieras crear un borrador.",
            )
            return None

        session = session_repo.get_by_phone(from_number)
        if body_kind == "flush":
            if not session or session.get("status") != STATUS_COLLECTING:
                self.whatsapp_service.send_text_message(
                    from_number,
                    "No hay mensajes en cola. Envía auto y piezas, o escribe PEDIDO para reenviar varios mensajes.",
                )
                return None
            session_repo.append_message(
                from_number,
                self._buffer_message(payload),
                quiet_seconds=self.quiet_seconds,
            )
            session_repo.bump_generation(from_number)
            session = session_repo.get_by_phone(from_number)
            if not session:
                return None
            generation = int(session.get("generation") or 0)
            self._attempt_flush(from_number, generation)
            return None

        if body_kind == "content":
            if self._burst_guard_blocks(identity.group_id, from_number):
                return None
            return self._append_and_maybe_flush(
                from_number=from_number,
                payload=payload,
                group_id=identity.group_id,
                creator_uid=identity.creator_uid,
                group_name=store_name,
            )

        return None
