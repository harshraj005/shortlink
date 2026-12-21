import ipaddress
from urllib.parse import urlsplit

MAX_URL_LENGTH = 2048
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    ipv4_mapped = getattr(ip, "ipv4_mapped", None)
    if ipv4_mapped is not None:
        return _is_disallowed_ip(ipv4_mapped)
    return False


def validate_long_url(url: str) -> str:
    """Validate destination URL format, scheme, length, credentials, and host safety."""
    if not url or any(ch.isspace() for ch in url):
        raise ValueError("URL must be non-empty and contain no whitespace.")
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(f"URL must be at most {MAX_URL_LENGTH} characters.")

    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise ValueError("URL scheme must be http or https.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials.")

    host = parsed.hostname
    if not host:
        raise ValueError("URL must include a valid host.")

    host_clean = host.rstrip(".").lower().split("%", 1)[0]
    if not host_clean or host_clean == "localhost" or host_clean.endswith(".localhost"):
        raise ValueError("Localhost URLs are not allowed.")

    try:
        ip = ipaddress.ip_address(host_clean)
    except ValueError:
        if "." not in host_clean:
            raise ValueError("URL host must be a valid public domain name.") from None
    else:
        if _is_disallowed_ip(ip):
            raise ValueError("Private, loopback, or link-local IP hosts are not allowed.")

    return url
