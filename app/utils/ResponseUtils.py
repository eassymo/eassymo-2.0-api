import logging
import os

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

_IS_PROD = os.getenv("ENVIRONMENT", "").lower() in ("production", "prod") or os.getenv(
    "RAILWAY_ENVIRONMENT", ""
).lower() == "production"


def get_successful_response(body):
    return {
        "body": body
    }


def get_unsuccessful_response(exception: Exception):
    code = getattr(exception, "code", None)
    if isinstance(exception, HTTPException):
        if exception.status_code >= 500 and _IS_PROD:
            logger.error(
                "Masked 5xx HTTPException (%s): %s",
                exception.status_code,
                exception.detail,
                exc_info=exception,
            )
            return {"error": "Internal server error"}
        if code is not None and hasattr(exception, "data"):
            return {"error": exception.message, "code": code, "data": exception.data}
        return {"error": str(exception)}
    if _IS_PROD:
        logger.error(
            "Masked unhandled exception: %s",
            exception,
            exc_info=exception if isinstance(exception, BaseException) else False,
        )
        return {"error": "Internal server error"}
    return {
        "error": str(exception)
    }


def error_status_code(exception: Exception) -> int:
    """Resolve the HTTP status code for an exception, preserving HTTPException codes."""
    if isinstance(exception, HTTPException):
        return exception.status_code
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def error_json_response(exception: Exception) -> JSONResponse:
    """Return a JSONResponse with the correct HTTP status code for the given exception."""
    return JSONResponse(
        status_code=error_status_code(exception),
        content=get_unsuccessful_response(exception),
    )
