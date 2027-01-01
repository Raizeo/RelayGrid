"""Bound the raw request body of event ingestion before anything parses it."""

from collections.abc import Callable

from app.receiver.errors import ErrorCode, build_error_response

INGESTION_PATH = "/v1/events"


class EventBodyLimitMiddleware:
    """Answer 413 once a `POST /v1/events` body exceeds the limit.

    The limit counts the bytes of the body as the ASGI server hands them over: after
    chunked transfer framing is removed, and without headers. The body is held
    here until it is complete, then passed on unchanged.
    """

    def __init__(self, application, max_bytes: Callable[[], int]):
        self.application = application
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"].removeprefix(scope.get("root_path", "")) != INGESTION_PATH
        ):
            await self.application(scope, receive, send)
            return

        limit = self.max_bytes()
        # A declared length can only reject early. The count below is what binds.
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await self._reject(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # The client left early: let the application handle that as before.
                pending = message
                break
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                await self._reject(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                pending = {"type": "http.request", "body": bytes(body), "more_body": False}
                break

        async def replay():
            nonlocal pending
            if pending is None:
                return await receive()
            message, pending = pending, None
            return message

        await self.application(scope, replay, send)

    async def _reject(self, scope, receive, send):
        state = scope.setdefault("state", {})
        state["body_too_large"] = True
        response = build_error_response(
            status_code=413,
            code=ErrorCode.PAYLOAD_TOO_LARGE,
            message="Request body exceeds configured size limit",
            request_id=state["request_id"],
        )
        await response(scope, receive, send)
