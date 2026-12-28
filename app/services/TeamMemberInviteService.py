from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Dict, Any, Optional
import os

from fastapi import HTTPException, status
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError
from bson import ObjectId

from app.config import database
from app.repositories import GroupRepository as groupRepository
from app.repositories import TeamMemberInviteRepository as teamMemberInviteRepository
from app.repositories import RolesRepository as rolesRepository
from app.repositories import UserRepository as userRepository
from app.schemas.Groups import GroupSchema
from app.schemas.Roles import RolesSchema
from app.schemas.Users import UserSchema
from app.schemas.TeamMemberInvite import TeamMemberInvite, TeamMemberInviteStatus, TeamMemberInviteStatusChange
from app.schemas.WhatasppMessage import WhatsappMessage, WhatsappTemplate
from app.services.WhatsappService import WhatsappService

from app.repositories import UserRolesRepository
from app.schemas.UserRoles import UserRoles

whatsapp_service = WhatsappService()


def _team_invite_template_name() -> str:
    return (
        os.getenv("WHATSAPP_TEMPLATE_TEAM_INVITE", "eassymo_team_invite").strip()
        or "eassymo_team_invite"
    )


def _team_invite_template(group_name: str, invite_id: str) -> WhatsappTemplate:
    return WhatsappTemplate(
        name=_team_invite_template_name(),
        language="es_MX",
        variables=[group_name, invite_id],
    )


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ZoneInfo('UTC'))
    return dt.astimezone(ZoneInfo('UTC'))


def _latest_invite_status(invite: TeamMemberInvite):
    if not invite.status_changes:
        return None
    return invite.status_changes[-1].status


def insert(team_member_invite: TeamMemberInvite):
    try:
        sender_group_info = groupRepository.find_by_id(
            team_member_invite.group)

        sender_group: GroupSchema = GroupSchema(**sender_group_info)

        now = datetime.now(ZoneInfo('UTC'))

        if team_member_invite.is_public == False:
            existing_doc = teamMemberInviteRepository.find_latest_for_inviter_and_role(
                team_member_invite.group,
                team_member_invite.inviter_user,
                team_member_invite.role,
            )

            eligible_existing = None
            if existing_doc:
                candidate = TeamMemberInvite(**existing_doc)
                latest = _latest_invite_status(candidate)
                if (
                    not candidate.is_public
                    and latest == TeamMemberInviteStatus.SENT
                ):
                    eligible_existing = existing_doc

            if eligible_existing:
                existing_invite = TeamMemberInvite(**eligible_existing)
                last_sent_at = existing_invite.last_sent or existing_invite.timestamp
                last_sent_at = _ensure_utc(last_sent_at)
                if now - last_sent_at < timedelta(hours=24):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail='Cant send team invite: please wait 24 hours since the last invite was sent',
                    )

                if team_member_invite.contact_method:
                    existing_invite.contact_method = team_member_invite.contact_method

                existing_invite.last_sent = now
                existing_invite.status_changes.append(
                    TeamMemberInviteStatusChange(
                        status=TeamMemberInviteStatus.SENT, timestamp=now)
                )

                invite_payload = existing_invite.toJson()
                invite_payload.pop('id', None)

                invite_oid = eligible_existing['_id']
                teamMemberInviteRepository.find_one_and_update(
                    str(invite_oid), invite_payload)

                whatsapp_message = WhatsappMessage(
                    to=existing_invite.contact_method,
                    template=_team_invite_template(sender_group.name, str(invite_oid)),
                )

                whatsapp_message_sent_data: Dict[str, Any]
                try:
                    whatsapp_message_sent_data = whatsapp_service.send_template_message(
                        whatsapp_message)
                except Exception:
                    raise Exception(
                        'Error while sending team invite whatsapp message')

                return {
                    "invite_id": str(invite_oid),
                    "whatsapp_message_sent_data": whatsapp_message_sent_data
                }

            team_member_invite.last_sent = now
            team_member_invite.status_changes.append(
                TeamMemberInviteStatusChange(
                    status=TeamMemberInviteStatus.SENT, timestamp=now)
            )
            inserted_invite = teamMemberInviteRepository.insert(
                team_member_invite).inserted_id

            whatsapp_message = WhatsappMessage(
                to=team_member_invite.contact_method,
                template=_team_invite_template(
                    sender_group.name, str(inserted_invite)
                ),
            )

            whatsapp_message_sent_data: Dict[str, Any]
            try:
                whatsapp_message_sent_data = whatsapp_service.send_template_message(
                    whatsapp_message)
            except Exception:
                raise Exception(
                    'Error while sending team invite whatsapp message')

            return {
                "invite_id": str(inserted_invite),
                "whatsapp_message_sent_data": whatsapp_message_sent_data
            }

        team_member_invite.last_sent = now
        team_member_invite.status_changes.append(
            TeamMemberInviteStatusChange(
                status=TeamMemberInviteStatus.SENT, timestamp=now)
        )
        inserted_invite = teamMemberInviteRepository.insert(
            team_member_invite).inserted_id

        return {
            "invite_id": str(inserted_invite),
        }

    except PyMongoError as err:
        raise Exception(f'Failed to insert team member invite{str(err)}')


INVITE_ALREADY_USED_DETAIL = "Esta invitación ya fue utilizada o cancelada."
_TERMINAL_INVITE_STATUSES = [
    TeamMemberInviteStatus.ACCEPTED.value,
    TeamMemberInviteStatus.REJECTED.value,
    "CANCELLED",
]


def _is_invite_terminal(invite_data: Dict[str, Any]) -> bool:
    top_status = invite_data.get("status")
    if top_status is not None:
        top_val = (top_status.value if hasattr(top_status, "value") else str(top_status)).strip().upper()
        if top_val and top_val not in ("PENDING", "SENT"):
            return True
    for ch in (invite_data.get("status_changes") or []):
        st = ch.get("status") if isinstance(ch, dict) else getattr(ch, "status", None)
        st_val = (st.value if hasattr(st, "value") else str(st or "")).strip().upper()
        if st_val in _TERMINAL_INVITE_STATUSES:
            return True
    return False


def _assert_invite_email_matches_caller(
    invite_data: Dict[str, Any],
    user_uid: str,
    caller_email: Optional[str] = None,
) -> None:
    if invite_data.get("is_public"):
        return
    invite_email = str(invite_data.get("email") or "").strip().lower()
    if not invite_email:
        return
    resolved_caller_email = str(caller_email or "").strip().lower()
    if not resolved_caller_email:
        user_info = list(userRepository.find_by_uid(user_uid) or [])
        if user_info:
            resolved_caller_email = str((user_info[0] or {}).get("email") or "").strip().lower()
    if not resolved_caller_email or resolved_caller_email != invite_email:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Esta invitación pertenece a otro correo electrónico.",
        )


def _claim_invite_atomically(
    invite_oid: ObjectId,
    invite_data: Dict[str, Any],
    new_status: TeamMemberInviteStatus,
) -> Dict[str, Any]:
    now = datetime.now(ZoneInfo("UTC"))
    status_entry = TeamMemberInviteStatusChange(status=new_status, timestamp=now).toJson()
    claim_filter = {
        "_id": invite_oid,
        "status": {"$nin": _TERMINAL_INVITE_STATUSES},
        "status_changes.status": {"$nin": _TERMINAL_INVITE_STATUSES},
    }
    if isinstance(invite_data.get("status_changes"), list):
        update_doc = {
            "$set": {"status": new_status.value},
            "$push": {"status_changes": status_entry},
        }
    else:
        update_doc = {
            "$set": {"status": new_status.value, "status_changes": [status_entry]},
        }
    claimed = database.db["TeamMemberInvite"].find_one_and_update(
        claim_filter,
        update_doc,
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=INVITE_ALREADY_USED_DETAIL,
        )
    return claimed


def change_invite_status(
    invite_id: str,
    new_status: TeamMemberInviteStatus,
    user_uid: str,
    caller_email: Optional[str] = None,
):
    try:
        match new_status:
            case TeamMemberInviteStatus.ACCEPTED:
                return _accept_invite(invite_id, user_uid, caller_email=caller_email)
            case TeamMemberInviteStatus.REJECTED:
                return _reject_invite(invite_id, user_uid, caller_email=caller_email)
    except HTTPException:
        raise
    except PyMongoError as err:
        raise Exception(f'Failed to verify if invite can be sent {str(err)}')


def _accept_invite(invite_id: str, user_uid: str, caller_email: Optional[str] = None):
    try:
        invite_oid = ObjectId(invite_id)
        invite_data = teamMemberInviteRepository.find_by_id(str(invite_oid))
        if invite_data is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'Invitación {invite_oid} no encontrada.',
            )

        if _is_invite_terminal(invite_data):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=INVITE_ALREADY_USED_DETAIL,
            )

        _assert_invite_email_matches_caller(invite_data, user_uid, caller_email=caller_email)

        # Atomically claim the invite BEFORE mutating roles/group/user so concurrent replays cannot duplicate UserRoles.
        modified_invite = _claim_invite_atomically(
            invite_oid, invite_data, TeamMemberInviteStatus.ACCEPTED
        )

        invite = TeamMemberInvite(**modified_invite)
        role_data = rolesRepository.find_by_id(invite.role)
        if role_data is not None:
            role = RolesSchema(**role_data)
            _create_user_role(user_uid, role.value, invite.group)

        _add_user_to_group(invite, user_uid)
        _add_group_to_user(user_uid, invite.group)

        return invite.toJson()

    except HTTPException:
        raise
    except Exception as err:
        raise Exception(f'Error while changing invite status {err}')


def _add_user_to_group(invite: TeamMemberInvite, user_uid: str):
    try:
        group_data = groupRepository.find_by_id(invite.group)

        group = GroupSchema(**group_data)

        group.add_user_to_group(user_uid)

        group_payload = group.toJson()
        group_payload.pop('_id')

        groupRepository.edit_group(invite.group, group_payload)
    except Exception as err:
        raise Exception(
            f'Error while changing invite status adding user to group {err}')


def _add_group_to_user(user_uid: str, group_id: str):
    try:
        user_info = list(userRepository.find_by_uid(user_uid))

        if user_info != None and len(user_info) > 0:
            user = UserSchema(**user_info[0])
            user_groups = [group['_id'] for group in user_info[0]['groups']]
            user.groups = user_groups
            user.add_group_to_user(group_id)
            user_payload = user.toJson()
            user_payload.pop('_id')
            userRepository.update_user(user_uid, user_payload)
    except Exception as err:
        raise Exception(
            f'Error while changing invite status adding group to user {err}')

def _create_user_role(
        user_uid: str,
        role: str,
        group_id: str
):
    try:
        userRole = UserRoles(active=True, group= group_id, role= role, user_uid= user_uid)
        UserRolesRepository.insert(userRole)
    except PyMongoError as e:
        raise Exception('Error while creating the user role')


def _reject_invite(invite_id: str, user_uid: str | None = None, caller_email: Optional[str] = None):
    try:
        invite_oid = ObjectId(invite_id)
        invite_data = teamMemberInviteRepository.find_by_id(str(invite_oid))
        if invite_data is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'Invitación {invite_oid} no encontrada.',
            )

        if _is_invite_terminal(invite_data):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=INVITE_ALREADY_USED_DETAIL,
            )

        if user_uid:
            _assert_invite_email_matches_caller(invite_data, user_uid, caller_email=caller_email)

        modified_invite = _claim_invite_atomically(
            invite_oid, invite_data, TeamMemberInviteStatus.REJECTED
        )
        return TeamMemberInvite(**modified_invite).toJson()
    except HTTPException:
        raise
    except Exception as err:
        raise Exception(f'Error while changing invite status {err}')


def find_by_id(id: str) -> Dict[str, Any]:
    try:
        invite_data = teamMemberInviteRepository.find_by_id(id)
        if invite_data != None:
            team_member_invite = TeamMemberInvite(**invite_data)

            group_info = groupRepository.find_by_id(team_member_invite.group)
            if group_info != None:
                group = GroupSchema(**group_info)
                team_member_invite.group = group
            else:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                    detail=f"Group related to invite is not found")

            role_info = rolesRepository.find_by_id(team_member_invite.role)

            if role_info != None:
                role = RolesSchema(**role_info)

                team_member_invite.role = role.toJson()

            user_info = list(userRepository.find_by_uid(
                team_member_invite.inviter_user))
            if user_info != None and len(user_info) > 0:
                user = UserSchema(**user_info[0])

                team_member_invite.inviter_user = {
                    "name": user.name,
                    "phone": user.phone,
                    "email": user.email,
                    "uid": user.uid
                }

            return team_member_invite.toJson()

        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"invite with id {id} not found")
    except HTTPException:
        raise
    except PyMongoError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f'Error while fetching the invite {str(e)}')
