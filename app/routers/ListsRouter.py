from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, status, Query, Request
from app.authz import grant_keys
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_read_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from app.services import authz
from app.schemas.Lists import ListsSchema
from app.utils import TypeUtilities as typeUtilities
from app.services import ListsService as listService
from fastapi.responses import JSONResponse
from app.utils.ResponseUtils import error_json_response, get_successful_response, get_unsuccessful_response
from fastapi.encoders import jsonable_encoder
from typing import List

listRouter = APIRouter(prefix="/lists")


@listRouter.post("", response_description="id of the created list", tags=["Lists"])
@listRouter.post("/", response_description="id of the created list", tags=["Lists"], include_in_schema=False)
def create_list(request: Request, payload: ListsSchema = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        if not is_super_admin_request(request):
            target_gid = validate_oid(payload.group_id, "group_id")
            assert_any_group_membership(
                request,
                [target_gid],
                detail="No tienes permiso para crear listas en esta tienda.",
            )
            payload.group_id = target_gid
            payload.user_uid = caller_uid
        response = typeUtilities.parse_json(listService.create_list(payload))
        return JSONResponse(status_code=status.HTTP_201_CREATED, content=response)
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=get_unsuccessful_response(str(e)))


@listRouter.post("/create", response_description="id of the inserted list", tags=["Lists"])
def insert(request: Request, payload: ListsSchema = Body()):
    try:
        caller_uid = require_authenticated_uid(request)
        if not is_super_admin_request(request):
            target_gid = validate_oid(payload.group_id, "group_id")
            assert_any_group_membership(
                request,
                [target_gid],
                detail="No tienes permiso para crear listas en esta tienda.",
            )
            payload.group_id = target_gid
            payload.user_uid = caller_uid
        response = listService.insert_list(payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=get_unsuccessful_response(str(e)))


@listRouter.get("", response_description="created lists for user", tags=["Lists"])
@listRouter.get("/", response_description="created lists for user", tags=["Lists"], include_in_schema=False)
def find_lists(
    request: Request,
    userId: str = Query(None, title="userId",
                        description="The current selected user"),
    groupId: str = Query(None, title="groupId",
                         description="The current selected group"),
):
    if not is_super_admin_request(request):
        caller_uid = require_authenticated_uid(request)
        clean_gid = str(groupId).strip() if groupId else ""
        clean_uid = str(userId).strip() if userId else ""
        if clean_gid:
            clean_gid = validate_oid(clean_gid, "groupId")
            assert_read_group_access(request, clean_gid)
            groupId = clean_gid
        if clean_uid and clean_uid != caller_uid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes acceso a las listas de otro usuario.",
            )
        if not clean_gid and not clean_uid:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Debes indicar una tienda o usuario autorizado.",
            )
    response = typeUtilities.parse_json(
        listService.get_lists_by_user_and_group(userId, groupId))
    return JSONResponse(status_code=status.HTTP_200_OK, content=response)


@listRouter.put("/{list_id}", response_description="updated result", tags=["Lists"])
def update(request: Request, list_id: str, payload: ListsSchema = Body(...)):
    try:
        caller_uid = require_authenticated_uid(request)
        clean_list_id = validate_oid(list_id, "list_id")
        old_docs = list(listService.listsRepository.find({"_id": ObjectId(clean_list_id)}))
        if not old_docs:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lista no encontrada.")
        prev = old_docs[0]
        assert_any_group_membership(
            request,
            [prev.get("group_id")],
            allowed_uids=[prev.get("user_uid")],
            detail="No tienes permiso para modificar esta lista.",
        )
        if not is_super_admin_request(request):
            prev_gid = str(prev.get("group_id") or "").strip()
            if payload.group_id and str(payload.group_id).strip() != prev_gid:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No puedes mover la lista a otra tienda.",
                )
        user_info = getattr(request.state, "user", None) or {"uid": caller_uid}
        response = listService.update(user_info, clean_list_id, payload)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=get_unsuccessful_response(str(e)))


# Registered before DELETE /{list_id} so the more specific path always wins.
@listRouter.delete("/connections/{other_group_id}", response_description="ids of the lists the store left", tags=["Lists"])
def remove_connection(request: Request, other_group_id: str,
                      group_id: str = Depends(authz.require_grant(grant_keys.NETWORK_MANAGE_LISTS))):
    response = listService.remove_connection(authz.caller_uid(request), group_id, other_group_id)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))


@listRouter.delete("/{list_id}", response_description="id of the deleted list", tags=["Lists"])
def delete_list(request: Request, list_id: str,
                group_id: str = Depends(authz.require_grant(grant_keys.NETWORK_MANAGE_LISTS))):
    response = listService.delete_list(authz.caller_uid(request), group_id, list_id)
    return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(response))


@listRouter.get("/groups-from-lists", response_description="Returns the groups belonging to all of the accumulated lists")
def get_groups_from_lists(
    request: Request,
    group_id: str = Query(None, title="group_id",
                          description="The current selected group"),
    exclude_lists: List[str] = Query(
        None, title="exclude_lists", description="This list id will be excluded")
):
    try:
        caller_uid = require_authenticated_uid(request)
        if not is_super_admin_request(request):
            group_id = validate_oid(group_id, "group_id")
            assert_read_group_access(request, group_id)
        response = listService.get_groups_from_lists(
            caller_uid, group_id, exclude_lists)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=get_unsuccessful_response(str(e)))


@listRouter.get("/get-followers-list", description="This returns the users that have the logged in user in their lists but that the current user does not have in its lists", tags=["Lists"])
def get_followers_list(request: Request, group_id: str = Query(None, title="group_id")):
    try:
        caller_uid = require_authenticated_uid(request)
        if not is_super_admin_request(request):
            group_id = validate_oid(group_id, "group_id")
            assert_read_group_access(request, group_id)
        response = listService.get_followers_list(
            caller_uid, group_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return error_json_response(e)
    except Exception as e:
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=get_unsuccessful_response(str(e)))
