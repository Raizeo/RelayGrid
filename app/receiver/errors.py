"""Centralized API error envelope, error codes, and exception handlers."""

from __future__ import annotations

import logging
import re
from enum import StrEnum
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("relaygrid.api")

_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,64}")


class ErrorCode(StrEnum):
    BAD_REQUEST = "bad_request"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    CONFLICT = "conflict"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    VALIDATION_ERROR = "validation_error"
    RATE_LIMITED = "rate_limited"
    INTERNAL_ERROR = "internal_error"
    SERVICE_UNAVAILABLE = "service_unavailable"


class ErrorDetail(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class ErrorBody(BaseModel):
    code: ErrorCode
    message: str
    request_id: str
    details: list[ErrorDetail] | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody


STATUS_TO_ERROR_CODE: dict[int, ErrorCode] = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    413: ErrorCode.PAYLOAD_TOO_LARGE,
    422: ErrorCode.VALIDATION_ERROR,
    429: ErrorCode.RATE_LIMITED,
    500: ErrorCode.INTERNAL_ERROR,
    503: ErrorCode.SERVICE_UNAVAILABLE,
}

DEFAULT_STATUS_MESSAGES: dict[int, str] = {
    400: "Bad request",
    401: "Invalid or missing API key",
    403: "Forbidden",
    404: "Not found",
    405: "Method not allowed",
    409: "Conflict",
    413: "Payload too large",
    422: "Request validation failed",
    429: "Rate limit exceeded",
    500: "Internal server error",
    503: "Service unavailable",
}


def resolve_request_id(request: Request) -> str:
    if request_id := getattr(request.state, "request_id", None):
        return request_id
    incoming = request.headers.get("x-request-id", "")
    return incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else str(uuid4())


def error_code_for_status(status_code: int) -> ErrorCode:
    if status_code in STATUS_TO_ERROR_CODE:
        return STATUS_TO_ERROR_CODE[status_code]
    if 400 <= status_code < 500:
        return ErrorCode.BAD_REQUEST
    return ErrorCode.INTERNAL_ERROR


def build_error_response(
    *,
    status_code: int,
    code: ErrorCode,
    message: str,
    request_id: str,
    details: list[ErrorDetail] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    envelope = ErrorEnvelope(
        error=ErrorBody(
            code=code,
            message=message,
            request_id=request_id,
            details=details,
        )
    )
    response_headers = dict(headers or {})
    response_headers["X-Request-ID"] = request_id
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(exclude_none=True),
        headers=response_headers,
    )


def _sanitize_validation_errors(errors: list[dict[str, Any]]) -> list[ErrorDetail]:
    """Extract safe validation metadata without exposing raw submitted values."""
    sanitized: list[ErrorDetail] = []
    for err in errors:
        raw_loc = err.get("loc") or []
        loc = [part if isinstance(part, (str, int)) else str(part) for part in raw_loc]
        sanitized.append(
            ErrorDetail(
                loc=loc,
                msg=str(err.get("msg") or "Invalid value"),
                type=str(err.get("type") or "value_error"),
            )
        )
    return sanitized


def _extract_http_exception_details(
    detail: Any, status_code: int
) -> tuple[str, list[ErrorDetail] | None]:
    if isinstance(detail, str) and detail.strip():
        return detail, None
    if isinstance(detail, list) and detail and all(isinstance(item, dict) for item in detail):
        sanitized = _sanitize_validation_errors(detail)
        message = DEFAULT_STATUS_MESSAGES.get(status_code, "Request failed")
        return message, sanitized
    return DEFAULT_STATUS_MESSAGES.get(status_code, "Request failed"), None


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        request_id = resolve_request_id(request)
        errors = list(exc.errors())
        for err in errors:
            if err.get("type") == "payload_too_large":
                return build_error_response(
                    status_code=413,
                    code=ErrorCode.PAYLOAD_TOO_LARGE,
                    message="Event payload exceeds configured size limit",
                    request_id=request_id,
                )
        details = _sanitize_validation_errors(errors)
        return build_error_response(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR,
            message="Request validation failed",
            request_id=request_id,
            details=details,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        request_id = resolve_request_id(request)
        message, details = _extract_http_exception_details(exc.detail, exc.status_code)
        return build_error_response(
            status_code=exc.status_code,
            code=error_code_for_status(exc.status_code),
            message=message,
            request_id=request_id,
            details=details,
            headers=exc.headers,
        )

    @app.exception_handler(RecursionError)
    async def recursion_exception_handler(request: Request, _exc: RecursionError):
        request_id = resolve_request_id(request)
        return build_error_response(
            status_code=422,
            code=ErrorCode.VALIDATION_ERROR,
            message="Event payload exceeds maximum nesting depth",
            request_id=request_id,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        request_id = resolve_request_id(request)
        logger.exception("unhandled_api_error", extra={"fields": {"request_id": request_id}})
        return build_error_response(
            status_code=500,
            code=ErrorCode.INTERNAL_ERROR,
            message="Internal server error",
            request_id=request_id,
        )


def install_error_openapi_schema(app: FastAPI) -> None:
    """Ensure OpenAPI documents ErrorEnvelope and replaces FastAPI's HTTPValidationError."""

    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema

        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        components = schema.setdefault("components", {})
        schemas = components.setdefault("schemas", {})

        envelope_schema = ErrorEnvelope.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        defs = envelope_schema.pop("$defs", {})
        for def_name, def_schema in defs.items():
            schemas[def_name] = def_schema
        schemas["ErrorEnvelope"] = envelope_schema

        schemas.pop("HTTPValidationError", None)
        schemas.pop("ValidationError", None)

        error_ref = {"$ref": "#/components/schemas/ErrorEnvelope"}
        for path_item in schema.get("paths", {}).values():
            if not isinstance(path_item, dict):
                continue
            for operation in path_item.values():
                if not isinstance(operation, dict):
                    continue
                responses = operation.get("responses")
                if not isinstance(responses, dict):
                    continue
                if "422" in responses:
                    responses["422"] = {
                        "description": "Validation Error",
                        "content": {"application/json": {"schema": error_ref}},
                    }
                if "500" not in responses:
                    responses["500"] = {
                        "description": "Internal Server Error",
                        "content": {"application/json": {"schema": error_ref}},
                    }
                # Replace any direct reference to HTTPValidationError
                for resp in responses.values():
                    if not isinstance(resp, dict):
                        continue
                    content = resp.get("content", {})
                    json_content = content.get("application/json", {})
                    if json_content.get("schema", {}).get("$ref") == "#/components/schemas/HTTPValidationError":
                        json_content["schema"] = error_ref

        app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = custom_openapi
