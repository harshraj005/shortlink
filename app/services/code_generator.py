import secrets
import string

BASE62_ALPHABET = string.digits + string.ascii_uppercase + string.ascii_lowercase
CODE_LENGTH = 7

RESERVED_ALIASES: frozenset[str] = frozenset(
    {
        "api",
        "login",
        "logout",
        "register",
        "dashboard",
        "static",
        "health",
        "docs",
        "openapi.json",
        "admin",
        "favicon.ico",
        "robots.txt",
    }
)


def is_reserved_alias(alias: str) -> bool:
    """Return True if the candidate code or alias matches a reserved route."""
    return alias.lower() in RESERVED_ALIASES


def generate_code(length: int = CODE_LENGTH) -> str:
    """Generate a cryptographically random Base62 short code."""
    while True:
        code = "".join(secrets.choice(BASE62_ALPHABET) for _ in range(length))
        if not is_reserved_alias(code):
            return code
