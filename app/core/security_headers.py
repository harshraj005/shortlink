import hashlib
import hmac
import json
import logging
import secrets
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs

from fastapi import Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.core.exceptions import ForbiddenError
from app.core.metrics import record_http_request, update_db_pool_metrics
from app.core.security import SESSION_COOKIE_NAME

logger = logging.getLogger("app.http")

CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_FORM_FIELD = "csrf_token"

API_CSP_HEADER = "default-src 'self'; frame-ancestors 'none'"
UI_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' https://cdn.tailwindcss.com https://unpkg.com; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_UNSAFE_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_FORM_CONTENT_TYPES: frozenset[str] = frozenset(
    {"application/x-www-form-urlencoded", "multipart/form-data", "text/plain"}
)


def csrf_binding_for_request(request: Request) -> str:
    """Derive a non-secret CSRF session binding from the session cookie if present."""
    session_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_token:
        return "anon"
    return hashlib.sha256(session_token.encode("utf-8")).hexdigest()[:16]


def _csrf_binding_from_cookies(cookies: dict[str, str]) -> str:
    session_token = cookies.get(SESSION_COOKIE_NAME)
    if not session_token:
        return "anon"
    return hashlib.sha256(session_token.encode("utf-8")).hexdigest()[:16]


def _compute_csrf_signature(nonce: str, secret_key: str, binding: str) -> str:
    message = f"{nonce}:{binding}".encode()
    return hmac.new(secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def generate_csrf_token(secret_key: str, binding: str = "anon") -> str:
    """Generate an HMAC-SHA256 signed CSRF token bound to the session."""
    if not secret_key:
        raise ValueError("SECRET_KEY must be configured to sign CSRF tokens.")
    nonce = secrets.token_urlsafe(24)
    signature = _compute_csrf_signature(nonce, secret_key, binding)
    return f"{nonce}.{signature}"


def verify_csrf_token(
    cookie_token: str | None,
    submitted_token: str | None,
    secret_key: str,
    binding: str = "anon",
) -> bool:
    """Validate token match and HMAC signature in constant time using secrets.compare_digest."""
    if not cookie_token or not submitted_token or not secret_key:
        return False
    if not secrets.compare_digest(cookie_token, submitted_token):
        return False
    parts = cookie_token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False
    expected_sig = _compute_csrf_signature(parts[0], secret_key, binding)
    return secrets.compare_digest(parts[1], expected_sig)


def ensure_csrf_token(request: Request, secret_key: str) -> tuple[str, bool]:
    """Return existing valid signed CSRF token for this session binding, or mint a new one."""
    binding = csrf_binding_for_request(request)
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    if verify_csrf_token(existing, existing, secret_key, binding):
        return existing, False  # type: ignore[return-value]
    return generate_csrf_token(secret_key, binding), True


def _parse_cookies(raw_cookie: str) -> dict[str, str]:
    parsed = SimpleCookie()
    try:
        parsed.load(raw_cookie)
    except CookieError:
        return {}
    return {key: morsel.value for key, morsel in parsed.items()}


async def _extract_submitted_csrf_token(request: Request, content_type: str) -> str | None:
    if header_token := request.headers.get(CSRF_HEADER_NAME):
        return header_token

    if content_type == "application/x-www-form-urlencoded":
        body = await request.body()
        parsed = parse_qs(body.decode("utf-8", errors="ignore"), keep_blank_values=True)
        values = parsed.get(CSRF_FORM_FIELD)
        return values[0] if values else None

    if content_type == "multipart/form-data":
        form = await request.form()
        val = form.get(CSRF_FORM_FIELD)
        return str(val) if isinstance(val, str) else None

    return None


async def require_csrf(request: Request) -> None:
    """Enforce signed double-submit CSRF validation on web UI unsafe requests."""
    if getattr(request.state, "csrf_verified", False):
        return
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    submitted_token = await _extract_submitted_csrf_token(request, content_type)
    secret_key = get_settings().SECRET_KEY
    binding = csrf_binding_for_request(request)
    if not verify_csrf_token(cookie_token, submitted_token, secret_key, binding):
        raise ForbiddenError()
    request.state.csrf_verified = True


def _apply_security_headers(headers: MutableHeaders, path: str) -> None:
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("X-Frame-Options", "DENY")
    if not path.startswith(("/docs", "/redoc")):
        headers.setdefault("Content-Security-Policy", API_CSP_HEADER)


class SecurityHeadersAndCsrfMiddleware:
    """Pure ASGI middleware for security headers, form CSRF checks, and safe JSON access logs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        headers = Headers(scope=scope)
        next_receive = receive

        if method in _UNSAFE_METHODS:
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type in _FORM_CONTENT_TYPES:
                chunks: list[bytes] = []
                while True:
                    message = await receive()
                    body_chunk = message.get("body", b"")
                    if body_chunk:
                        chunks.append(body_chunk)
                    if not message.get("more_body", False):
                        break
                full_body = b"".join(chunks)

                cookies = _parse_cookies(headers.get("cookie", ""))
                cookie_token = cookies.get(CSRF_COOKIE_NAME)
                submitted_token = headers.get(CSRF_HEADER_NAME)
                if not submitted_token and content_type == "application/x-www-form-urlencoded":
                    parsed = parse_qs(
                        full_body.decode("utf-8", errors="ignore"), keep_blank_values=True
                    )
                    values = parsed.get(CSRF_FORM_FIELD)
                    submitted_token = values[0] if values else None
                elif not submitted_token and content_type == "multipart/form-data":
                    temp_request = Request(scope, receive=self._replay_receive(full_body))
                    form = await temp_request.form()
                    val = form.get(CSRF_FORM_FIELD)
                    submitted_token = str(val) if isinstance(val, str) else None

                secret_key = get_settings().SECRET_KEY
                binding = _csrf_binding_from_cookies(cookies)
                if not verify_csrf_token(cookie_token, submitted_token, secret_key, binding):
                    await self._send_csrf_error(send, path)
                    self._log_request(method, path, 403, start)
                    return

                scope.setdefault("state", {})["csrf_verified"] = True
                next_receive = self._replay_receive(full_body)

        status_code = 500

        async def send_with_headers(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                resp_headers = MutableHeaders(scope=message)
                _apply_security_headers(resp_headers, path)
                if (
                    method == "GET"
                    and status_code in (302, 404, 410)
                    and get_settings().ENABLE_SERVER_TIMING
                ):
                    duration_ms = (time.perf_counter() - start) * 1000
                    resp_headers.setdefault("Server-Timing", f"app;dur={duration_ms:.2f}")
            await send(message)

        try:
            await self.app(scope, next_receive, send_with_headers)
        finally:
            record_http_request(method, status_code)
            app_obj = scope.get("app")
            state = getattr(app_obj, "state", None)
            if state is not None:
                update_db_pool_metrics(getattr(state, "db_engine", None))
            self._log_request(method, path, status_code, start)

    @staticmethod
    def _replay_receive(body: bytes) -> Receive:
        sent = False

        async def receive() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        return receive

    @staticmethod
    async def _send_csrf_error(send: Send, path: str) -> None:
        payload = json.dumps(
            {"error": {"code": "CSRF_FAILED", "message": "CSRF validation failed."}}
        ).encode("utf-8")
        headers = MutableHeaders(
            raw=[
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ]
        )
        _apply_security_headers(headers, path)
        await send({"type": "http.response.start", "status": 403, "headers": headers.raw})
        await send({"type": "http.response.body", "body": payload})

    @staticmethod
    def _log_request(method: str, path: str, status_code: int, start: float) -> None:
        # Never log successful 302 redirects at INFO, and never include query/headers/body/IP.
        if status_code == 302 or path == "/health":
            return
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "http_request",
            extra={
                "method": method,
                "path": path,
                "status_code": status_code,
                "duration_ms": duration_ms,
            },
        )
