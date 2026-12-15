from fastapi import APIRouter, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.dependencies import group_auth
from app.dependencies.associate_auth import exc_detail, validate_object_id
from app.services import CommissionerFiltersService as commissionerFilterService
from app.utils.ResponseUtils import error_json_response, get_successful_response, get_unsuccessful_response

commisionerFilterRouter = APIRouter(prefix="/commissioner-filters")


@commisionerFilterRouter.get("/{commissioner_id}", tags=["Commissioner Filters"])
def build_filters(request: Request, commissioner_id: str):
    try:
        commissioner_id = validate_object_id(commissioner_id, "commissioner_id")
        group_auth.assert_read_group_access(request, commissioner_id)
        response = commissionerFilterService.build_commissioner_offer_filters(commissioner_id)
        return JSONResponse(status_code=status.HTTP_200_OK, content=get_successful_response(jsonable_encoder(response)))
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=get_unsuccessful_response(exc_detail(e)))
    except Exception as e:
        return error_json_response(e)