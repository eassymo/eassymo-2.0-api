from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request, status

from app.repositories import CensusRepository as censusRepository
from app.repositories import CommissionerInviteRepository as commissionerInviteRepository
from app.repositories import GroupRepository as groupRepository
from app.schemas.CommissionerInvite import (
    CommissionerInviteSchema,
    CommissionerInviteStatus,
    CommissionerInviteStatusHistoryEntry,
)
from app.schemas.Groups import GroupSchema
from app.schemas.Notification import NotificationType
from app.services import ListsService as listsService
from app.services import CommissionerInviteListsSync as commissionerInviteListsSync
from app.factories.NotificationsCreator import structured_notification
from app.services import NotificationService
from app.utils.display_text import display_name
from app.utils.notifications import send_notification


def _token_from_request(request: Request) -> str:
    authorization = request.headers.get("Authorization")
    if authorization and authorization.startswith("Bearer "):
        return authorization.replace("Bearer ", "")
    user = getattr(getattr(request, "state", None), "user", None)
    if isinstance(user, dict) and user.get("uid"):
        return ""
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authorization token missing",
    )


def _extract_user_ids(users_doc: Optional[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for uid in (users_doc or {}).get("users") or []:
        owner_id = uid
        if isinstance(uid, dict):
            owner_id = uid.get("_id") or uid.get("uid") or uid.get("id")
        if owner_id:
            clean = str(owner_id).strip()
            if clean and clean not in seen:
                seen.add(clean)
                out.append(clean)
    return out


def create_invite(request: Request, census_id: str):
    token = _token_from_request(request)
    user = request.state._state.get("user")
    group_selected = request.state._state.get("groupSelected")

    if not user or not user.get("uid"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not authenticated")
    if not group_selected:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Missing groupSelected header context"
        )

    cg_raw = groupRepository.find_by_id(group_selected)
    if not cg_raw:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Commissioner group not found")

    commissioner_group = GroupSchema(**cg_raw)

    if not commissioner_group.is_commissioner:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Solo grupos tipo comisionado pueden enviar esta invitación",
        )

    try:
        census_doc = censusRepository.find_by_id(census_id)
    except Exception:
        census_doc = None

    if not census_doc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Census record not found")

    invited_gid = census_doc.get("group_reference_id")
    if not invited_gid:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Este registro de censo no está enlazado a un grupo registrado",
        )

    if str(invited_gid) == str(group_selected):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "No puedes enviarte una invitación de comisionado a tu propio grupo",
        )

    invited_raw = groupRepository.find_by_id(str(invited_gid))
    invited_name = ""
    if invited_raw:
        ig = GroupSchema(**invited_raw)
        invited_name = ig.name or ""

    recent = commissionerInviteRepository.find_recent_pair_any_status(
        group_selected, str(invited_gid)
    )
    if recent:
        st = str(recent.get("status") or "").strip().upper()
        if st == CommissionerInviteStatus.PENDING.value:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Ya existe una solicitud pendiente para este grupo",
            )
        if st == CommissionerInviteStatus.ACCEPTED.value:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Este taller ya está en tus comisionables",
            )

    recipients = groupRepository.find_users_by_group_id(str(invited_gid))
    recipient_uids = _extract_user_ids(recipients)
    if not recipient_uids:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "El grupo destino no tiene usuarios para notificar",
        )

    now_hist = CommissionerInviteStatusHistoryEntry(
        status=CommissionerInviteStatus.PENDING
    )

    invite = CommissionerInviteSchema(
        commissioner_group_id=str(group_selected),
        commissioner_group_name=commissioner_group.name or "",
        initiating_user_uid=str(user["uid"]),
        invited_group_id=str(invited_gid),
        invited_group_name=invited_name,
        census_id=str(census_id),
        status=CommissionerInviteStatus.PENDING,
        status_history=[now_hist],
    )

    inserted = commissionerInviteRepository.insert(invite.to_insert_document())
    invite.id = str(inserted.inserted_id)

    navigate = f"/commissioner-invite/{invite.id}"

    invitation_meta: Dict[str, Any] = {
        "inviteId": invite.id,
        "commissionerGroupId": invite.commissioner_group_id,
        "commissionerGroupName": invite.commissioner_group_name,
        "invitedGroupId": invite.invited_group_id,
        "invitedGroupName": invite.invited_group_name,
    }

    for owner_id in recipient_uids:
        who = display_name(invite.commissioner_group_name) or "Un comisionado"
        notification = structured_notification(
            type=NotificationType.COMMISSIONER_INVITE,
            title=f"{who} te invita como comisionado",
            body="Comprarías piezas en su nombre.",
            side=None,
            action={"label": "Ver invitación", "href": navigate},
            decision_key=f"commissioner_invite:{invite.id}",
            owner=owner_id, owner_group=str(invited_gid), visible_roles=[],
            navigate_to_url=navigate, meta_data={**invitation_meta},
        )
        notification.visibleRoles = None

        send_notification(notification, token)

    return invitation_meta


def list_invites(
    commissioner_group_id: Optional[str],
    invited_group_id: Optional[str],
    status_filter: Optional[str],
) -> List[Dict[str, Any]]:
    filters: Dict[str, Any] = {}
    if commissioner_group_id:
        filters["commissioner_group_id"] = commissioner_group_id
    if invited_group_id:
        filters["invited_group_id"] = invited_group_id
    if status_filter:
        filters["status"] = status_filter

    out: List[Dict[str, Any]] = []
    for doc in commissionerInviteRepository.find(filters):
        out.append(CommissionerInviteSchema.from_mongo(doc).toJson())

    return out


def find_by_id_public(
    invite_id: str,
    request_group_id: Optional[str] = None,
    *,
    bypass_group_check: bool = False,
):
    raw = commissionerInviteRepository.find_by_id(invite_id)
    if not raw:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitación no encontrada")

    inv = CommissionerInviteSchema.from_mongo(raw)

    if not bypass_group_check:
        if not request_group_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Se requiere grupo seleccionado para ver esta invitación",
            )

        if request_group_id not in (
            inv.commissioner_group_id,
            inv.invited_group_id,
        ):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "No tienes permiso para ver esta invitación",
            )

    return inv.toJson()


def respond_invite(
    request: Request,
    invite_id: str,
    new_status_raw: str,
):
    token = _token_from_request(request)
    user = request.state._state.get("user")
    group_selected = request.state._state.get("groupSelected")

    if not group_selected:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Missing groupSelected header context"
        )

    upper = str(new_status_raw).upper()
    try:
        new_status = CommissionerInviteStatus[upper]
    except KeyError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            'status debe ser "ACCEPTED" o "REJECTED"',
        )

    if new_status not in (
        CommissionerInviteStatus.ACCEPTED,
        CommissionerInviteStatus.REJECTED,
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Estado de respuesta no válido",
        )

    raw = commissionerInviteRepository.find_by_id(invite_id)
    if not raw:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitación no encontrada")

    inv = CommissionerInviteSchema.from_mongo(raw)

    if str(group_selected) != str(inv.invited_group_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Solo el grupo invitado puede responder",
        )

    if inv.status != CommissionerInviteStatus.PENDING:
        return inv.toJson()

    inv.append_status(new_status)

    commissionerInviteRepository.update_by_id(invite_id, inv.to_update_document())
    try:
        NotificationService.resolve_decisions(f"commissioner_invite:{invite_id}")
    except Exception:
        pass

    if new_status == CommissionerInviteStatus.ACCEPTED:
        comm_users = groupRepository.find_users_by_group_id(inv.commissioner_group_id)
        comm_user_uids = _extract_user_ids(comm_users)
        sync_uids: List[str] = list(comm_user_uids)
        if inv.initiating_user_uid and str(inv.initiating_user_uid).strip() not in sync_uids:
            sync_uids.append(str(inv.initiating_user_uid).strip())

        for comm_uid in sync_uids:
            listsService.add_comisionado_group_to_commissionables_list(
                inviting_user_uid=comm_uid,
                commissioner_group_id=inv.commissioner_group_id,
                invited_group_id=inv.invited_group_id,
            )

        responder_uid = (user or {}).get("uid")
        listsService.add_commissioner_group_to_comisionistas_lists_for_invited_group(
            invited_group_id=inv.invited_group_id,
            commissioner_group_id=inv.commissioner_group_id,
            responding_user_uid=responder_uid,
        )

        for owner_id in comm_user_uids:
            notification = structured_notification(
                type=NotificationType.COMMISSIONER_INVITE_ACCEPTED,
                title=f"{display_name(inv.invited_group_name) or 'El taller'} aceptó ser tu comisionado",
                body="Ya puede pedir piezas por ti.",
                side=None,
                owner=owner_id, owner_group=inv.commissioner_group_id, visible_roles=[],
                navigate_to_url="/commissioner/comisionados",
                meta_data={
                    "inviteId": invite_id,
                    "invitedGroupId": inv.invited_group_id,
                    "commissionerGroupId": inv.commissioner_group_id,
                },
            )
            notification.visibleRoles = None
            send_notification(notification, token)

    else:
        comm_users = groupRepository.find_users_by_group_id(inv.commissioner_group_id)
        for owner_id in _extract_user_ids(comm_users):
            notification = structured_notification(
                type=NotificationType.COMMISSIONER_INVITE_REJECTED,
                title=f"{display_name(inv.invited_group_name) or 'El grupo'} no aceptó ser tu comisionado",
                body="",
                side=None,
                owner=owner_id, owner_group=inv.commissioner_group_id, visible_roles=[],
                navigate_to_url="/commissioner/comisionados",
                meta_data={
                    "inviteId": invite_id,
                    "invitedGroupId": inv.invited_group_id,
                    "commissionerGroupId": inv.commissioner_group_id,
                },
            )
            notification.visibleRoles = None
            send_notification(notification, token)

    return inv.toJson()


def revoke_accepted_relationship(
    request: Request,
    commissioner_group_id: Optional[str] = None,
    invited_group_id: Optional[str] = None,
):
    """
    Either side of an active ACCEPTED commissioner relationship may end it:
    - Workshop revoking commissioner: `commissioner_group_id` passed, `groupSelected` is `invited_group_id`.
    - Commissioner revoking workshop: `invited_group_id` passed, `groupSelected` is `commissioner_group_id`.
    Revokes the invite, strips lists on both sides (all Comisionables + all Comisionistas),
    and sends a structured notification to the counterparty group.
    """
    token = _token_from_request(request)
    group_selected = getattr(request.state, "groupSelected", None)
    if not group_selected and hasattr(request.state, "_state"):
        group_selected = request.state._state.get("groupSelected")
    if not group_selected:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Missing groupSelected header context",
        )
    gs = str(group_selected).strip()

    cg = str(commissioner_group_id).strip() if commissioner_group_id else ""
    ig = str(invited_group_id).strip() if invited_group_id else ""

    if not cg and not ig:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "commissioner_group_id o invited_group_id requerido",
        )

    if cg and (not ig or ig == gs) and cg != gs:
        resolved_cg = cg
        resolved_ig = gs
        revoked_by = "workshop"
    elif ig and (not cg or cg == gs) and ig != gs:
        resolved_cg = gs
        resolved_ig = ig
        revoked_by = "commissioner"
    elif cg and ig and gs not in (cg, ig):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Solo una de las partes de la relación puede finalizarla",
        )
    else:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Debes indicar la otra tienda para finalizar la relación",
        )

    raw = commissionerInviteRepository.find_latest_accepted_invite(resolved_cg, resolved_ig)
    if not raw:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "No hay relación activa con esa tienda",
        )

    inv = CommissionerInviteSchema.from_mongo(raw)
    if gs not in (str(inv.commissioner_group_id), str(inv.invited_group_id)):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Solo una de las partes de la relación puede finalizarla",
        )
    invite_id_done = raw.get("_id")
    invite_id_str = str(invite_id_done) if invite_id_done is not None else ""

    inv.append_status(CommissionerInviteStatus.REVOKED)
    commissionerInviteRepository.update_by_id(invite_id_str, inv.to_update_document())

    commissionerInviteListsSync.strip_invited_from_commissionables_list(
        inv.commissioner_group_id,
        inv.invited_group_id,
    )
    commissionerInviteListsSync.strip_commissioner_from_all_comisionistas_lists(
        inv.invited_group_id,
        inv.commissioner_group_id,
    )

    if revoked_by == "workshop":
        target_group_id = inv.commissioner_group_id
        shop_label = display_name(inv.invited_group_name) or "El taller"
        title = f"{shop_label} dejó de ser tu comisionado"
        body = "Se quitó de tus talleres comisionables."
        navigate_to_url = "/commissioner/comisionados"
    else:
        target_group_id = inv.invited_group_id
        comm_label = display_name(inv.commissioner_group_name) or "El comisionado"
        title = f"{comm_label} finalizó la relación de comisionado"
        body = "Ya no está en tu lista de comisionistas."
        navigate_to_url = "/relaciones/inicio"

    target_users = groupRepository.find_users_by_group_id(target_group_id)
    for owner_id in _extract_user_ids(target_users):
        notification = structured_notification(
            type=NotificationType.COMMISSIONER_INVITE_REJECTED,
            title=title,
            body=body,
            side=None,
            owner=owner_id,
            owner_group=target_group_id,
            visible_roles=[],
            navigate_to_url=navigate_to_url,
            meta_data={
                "inviteId": invite_id_str,
                "invitedGroupId": inv.invited_group_id,
                "commissionerGroupId": inv.commissioner_group_id,
            },
        )
        notification.visibleRoles = None
        send_notification(notification, token)

    return inv.toJson()
