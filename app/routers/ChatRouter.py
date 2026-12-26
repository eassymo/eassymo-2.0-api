from fastapi import APIRouter, Body, Request, status, Query, Header
from app.schemas.Chat import Chat
from app.schemas.Message import Message
from app.services import ChatService as chatService
from app.services import ConversationService as conversationService
from app.services.ConversationService import FILTERS as CONVERSATION_FILTERS
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_group_membership,
    is_super_admin_request,
    require_authenticated_uid,
    require_group_membership_from_header,
)
from app.utils.ResponseUtils import get_successful_response, get_unsuccessful_response, error_json_response

chatRouter = APIRouter(prefix="/chat")


@chatRouter.get("/conversations", response_description="Messages inbox for the selected group", tags=["Chat"])
def list_conversations(
    request: Request,
    filter: str = Query("all"),
    q: str = Query(""),
    cursor: str = Query(None),
    limit: int = Query(20),
    groupselected: str = Header(None),
):
    try:
        caller_uid = require_authenticated_uid(request)
        assert_group_membership(caller_uid, str(groupselected))
        if filter not in CONVERSATION_FILTERS:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filter")
        response = conversationService.list_conversations(
            str(groupselected),
            caller_uid,
            filter=filter,
            q=q,
            cursor=cursor,
            limit=max(1, min(int(limit), 50)),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@chatRouter.get("/unread-summary", response_description="Unread conversations count", tags=["Chat"])
def unread_summary(request: Request, groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        assert_group_membership(caller_uid, str(groupselected))
        response = conversationService.unread_summary(str(groupselected), caller_uid)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@chatRouter.post("", response_description="", tags=["Chat"])
@chatRouter.post("/", include_in_schema=False)
def insert(request: Request, chat: Chat = Body(...)):
    try:
        require_authenticated_uid(request)
        if not is_super_admin_request(request):
            assert_any_group_membership(
                request,
                [chat.groupId],
                detail="No tienes permiso para crear chats en esta tienda.",
            )
            if not chat.requestId and not chat.orderId:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="requestId o orderId es requerido.",
                )
            if chat.requestId:
                chatService._assert_chat_entity_access(str(chat.requestId), "request", str(chat.groupId))
            if chat.orderId:
                chatService._assert_chat_entity_access(str(chat.orderId), "order", str(chat.groupId))
        response = chatService.insert(chat)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@chatRouter.post("/send-message/{chatId}", response_description="Boolean that confirms message is stored", tags=["Chat"])
def send_message(request: Request, message: Message = Body(...), groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        if not is_super_admin_request(request):
            assert_group_membership(caller_uid, str(groupselected))
        response = chatService.add_message(
            message,
            caller_uid,
            groupselected,
            skip_authz=is_super_admin_request(request),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@chatRouter.post("/realtime-access", response_description="Grant RTDB ACL for chat events", tags=["Chat"])
def realtime_access(request: Request, body=Body(...), groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        assert_group_membership(caller_uid, str(groupselected))
        entity_id = body.get("id")
        entity_type = body.get("type")
        if not entity_id or not entity_type:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=get_unsuccessful_response("id and type are required"),
            )
        granted = chatService.grant_realtime_access(entity_id, entity_type, caller_uid, groupselected)
        if not granted:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=get_unsuccessful_response("Failed to grant realtime chat access"),
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=get_successful_response(jsonable_encoder({"granted": granted})),
        )
    except Exception as e:
        return error_json_response(e)


@chatRouter.get("/find-by-request-or-order-id", response_description="chat found based on the request or order id", tags=["Chat"])
def find_by_request_or_order_id(
    request: Request,
    id: str = Query(None, title="id"),
    type: str = Query(None, title="type"),
    groupselected: str = Header(None),
):
    try:
        caller_uid = require_authenticated_uid(request)
        assert_group_membership(caller_uid, str(groupselected))
        if type == "request":
            chatService._assert_chat_entity_access(id, "request", str(groupselected))
        elif type == "order":
            chatService._assert_chat_entity_access(id, "order", str(groupselected))
        response = chatService.find_by_request_or_order_id(
            id,
            type,
            viewer_group_id=str(groupselected),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@chatRouter.post('/to-be-read', response_description="Object with id of request and pending messages", tags=["Chat"])
def to_be_read(request: Request, body=Body(...), groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        if is_super_admin_request(request):
            effective_group = groupselected or getattr(request.state, "groupSelected", None)
        else:
            effective_group = require_group_membership_from_header(request)
            if groupselected and str(groupselected).strip() and str(groupselected).strip() != effective_group:
                assert_any_group_membership(
                    request,
                    [str(groupselected).strip()],
                    detail="No tienes acceso a esta tienda.",
                )
                effective_group = str(groupselected).strip()

        ids = body.get("request_ids")
        type = body.get('type')

        if ids is None or len(ids) == 0:
            return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content=get_unsuccessful_response("Ids cannot be empty"))

        response = chatService.to_be_read_v2(
            ids,
            effective_group,
            caller_uid,
            type,
            skip_authz=is_super_admin_request(request),
        )

        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)


@chatRouter.post('/read-messages', response_description="Boolean that will indicate if messages where read for a certain user")
def read_messages(request: Request, id: str = Query(None, title="order or request id"), user_uid: str = Query(None, title="user_uid"), type: str = Query(None, title="type"), groupselected: str = Header(None)):
    try:
        caller_uid = require_authenticated_uid(request)
        if not is_super_admin_request(request):
            assert_group_membership(caller_uid, str(groupselected))
        response = chatService.read_messages(
            id,
            caller_uid,
            type,
            groupselected,
            skip_authz=is_super_admin_request(request),
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except Exception as e:
        return error_json_response(e)
