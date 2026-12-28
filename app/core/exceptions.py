class AppError(Exception):
    """Base application error rendered as a structured JSON error response."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class UrlNotFoundError(AppError):
    """Raised when a requested short code does not exist."""

    def __init__(
        self,
        code: str = "URL_NOT_FOUND",
        message: str = "Short URL not found.",
    ) -> None:
        super().__init__(status_code=404, code=code, message=message)


class UrlGoneError(AppError):
    """Raised when a short URL is expired, disabled, or deleted."""

    def __init__(
        self,
        code: str = "URL_GONE",
        message: str = "Short URL is expired or no longer available.",
    ) -> None:
        super().__init__(status_code=410, code=code, message=message)


class CodeGenerationError(AppError):
    """Raised when generating a unique short code fails after max retries."""

    def __init__(
        self,
        code: str = "CODE_GENERATION_FAILED",
        message: str = "Unable to generate a unique short code. Please try again.",
    ) -> None:
        super().__init__(status_code=503, code=code, message=message)


class EmailTakenError(AppError):
    """Raised when registering with an email that is already in use."""

    def __init__(
        self,
        code: str = "EMAIL_TAKEN",
        message: str = "An account with this email already exists.",
    ) -> None:
        super().__init__(status_code=409, code=code, message=message)


class UnauthorizedError(AppError):
    """Raised when authentication fails or credentials/session are invalid."""

    def __init__(
        self,
        code: str = "UNAUTHORIZED",
        message: str = "Authentication required.",
    ) -> None:
        super().__init__(status_code=401, code=code, message=message)


class AliasTakenError(AppError):
    """Raised when a requested custom alias is already taken."""

    def __init__(
        self,
        code: str = "ALIAS_TAKEN",
        message: str = "Custom alias is already taken.",
    ) -> None:
        super().__init__(status_code=409, code=code, message=message)


class RateLimitError(AppError):
    """Raised when a client exceeds a Redis rate limit."""

    def __init__(
        self,
        retry_after: int,
        code: str = "RATE_LIMITED",
        message: str = "Too many requests. Please try again later.",
    ) -> None:
        super().__init__(status_code=429, code=code, message=message)
        self.retry_after = max(1, retry_after)


class RateLimitBackendUnavailableError(AppError):
    """Raised when a fail-closed rate limit cannot reach Redis."""

    def __init__(
        self,
        retry_after: int = 5,
        code: str = "SERVICE_UNAVAILABLE",
        message: str = "Authentication service temporarily unavailable. Please try again.",
    ) -> None:
        super().__init__(status_code=503, code=code, message=message)
        self.retry_after = max(1, retry_after)


class AuthBusyError(AppError):
    """Raised when Argon2 hashing queue is saturated or max wait elapses."""

    def __init__(
        self,
        retry_after: int = 2,
        code: str = "AUTH_BUSY",
        message: str = "Authentication service is busy. Please try again shortly.",
    ) -> None:
        super().__init__(status_code=503, code=code, message=message)
        self.retry_after = max(1, retry_after)


class ForbiddenError(AppError):
    """Raised when CSRF validation fails or an action is forbidden."""

    def __init__(
        self,
        code: str = "CSRF_FAILED",
        message: str = "CSRF validation failed.",
    ) -> None:
        super().__init__(status_code=403, code=code, message=message)


class UnsupportedMediaTypeError(AppError):
    """Raised when a JSON API endpoint receives a non-JSON Content-Type."""

    def __init__(
        self,
        code: str = "UNSUPPORTED_MEDIA_TYPE",
        message: str = "Content-Type must be application/json.",
    ) -> None:
        super().__init__(status_code=415, code=code, message=message)
