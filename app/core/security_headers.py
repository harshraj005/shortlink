import hmac
import secrets
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_FORM_FIELD = "csrf_token"

_UNSAFE_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_FORM_CONTENT_TYPES: frozenset[str] = frozenset(
    {"application/x-www-form-urlencoded", "multipart/form-data", "text/plain"}
)


def generate_csrf_token() -> str:
    """Generate a cryptographically random CSRF token."""
    return secrets.token_urlsafe(32)


def verify_csrf_token(cookie_token: str | None, submitted_token: str | None) -> bool:
    """Compare cookie and submitted CSRF tokens in constant time."""
    if not cookie_token or not submitted_token:
        return False
    return hmac.compare_digest(cookie_token, submitted_token)


async def _extract_submitted_csrf_token(request: Request, content_type: str) -> str | None:
    if header_token := request.headers.get(CSRF_HEADER_NAME):
        return header_token

    body = await request.body()
    if content_type == "application/x-www-form-urlencoded":
        parsed = parse_qs(body.decode("utf-8", errors="ignore"), keep_blank_values=True)
        values = parsed.get(CSRF_FORM_FIELD)
        return values[0] if values else None

    if content_type == "multipart/form-data":
        form = await request.form()
        val = form.get(CSRF_FORM_FIELD)
        return str(val) if isinstance(val, str) else None

    return None


class SecurityHeadersAndCsrfMiddleware(BaseHTTPMiddleware):
    """Apply baseline security headers and enforce CSRF checks on HTML form posts."""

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
                if not verify_csrf_token(cookie_token, submitted_token):
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": {
                                "code": "CSRF_FAILED",
                                "message": "CSRF validation failed.",
                            }
                        },
                    )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if not request.url.path.startswith(("/docs", "/redoc")):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; frame-ancestors 'none'",
            )
        return response
