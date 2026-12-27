import hashlib
import hmac
import secrets
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.core.config import get_settings
from app.core.exceptions import ForbiddenError
from app.core.security import SESSION_COOKIE_NAME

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


class SecurityHeadersAndCsrfMiddleware(BaseHTTPMiddleware):
    """Apply baseline security headers and enforce signed CSRF checks on HTML form posts."""

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if request.method in _UNSAFE_METHODS:
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type in _FORM_CONTENT_TYPES:
                cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
                submitted_token = await _extract_submitted_csrf_token(request, content_type)
                secret_key = get_settings().SECRET_KEY
                binding = csrf_binding_for_request(request)
                if not verify_csrf_token(cookie_token, submitted_token, secret_key, binding):
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": {
                                "code": "CSRF_FAILED",
                                "message": "CSRF validation failed.",
                            }
                        },
                    )
                request.state.csrf_verified = True

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if not request.url.path.startswith(("/docs", "/redoc")):
            response.headers.setdefault("Content-Security-Policy", API_CSP_HEADER)
        return response
