import asyncio
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings
from app.core.exceptions import AppError

logger = logging.getLogger(__name__)

# Ensure httpx/httpcore never log Safe Browsing request URLs (which include ?key=...).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

MAX_URL_LENGTH = 2048
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
DNS_TIMEOUT_SECONDS = 2.0
SAFE_BROWSING_TIMEOUT_SECONDS = 2.0
SAFE_BROWSING_ENDPOINT = "https://safebrowsing.googleapis.com/v4/threatMatches:find"
BLOCKLIST_PATH = Path(__file__).resolve().parent.parent / "core" / "blocklist.txt"

DnsResolver = Callable[[str], Awaitable[list[str]]]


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


def _is_disallowed_hostname(host_clean: str) -> bool:
    return (
        not host_clean
        or host_clean in {"localhost", "local", "internal"}
        or host_clean.endswith((".localhost", ".local", ".internal"))
    )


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
    if _is_disallowed_hostname(host_clean):
        raise ValueError("Localhost and internal hostnames are not allowed.")

    try:
        ip = ipaddress.ip_address(host_clean)
    except ValueError:
        if "." not in host_clean:
            raise ValueError("URL host must be a valid public domain name.") from None
    else:
        if _is_disallowed_ip(ip):
            raise ValueError("Private, loopback, or link-local IP hosts are not allowed.")

    return url


@lru_cache(maxsize=1)
def load_blocklist(path: Path = BLOCKLIST_PATH) -> frozenset[str]:
    """Load blocked domain names from blocklist.txt."""
    if not path.exists():
        return frozenset()
    domains: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.split("#", 1)[0].strip().rstrip(".").lower()
        if entry:
            domains.add(entry)
    return frozenset(domains)


def is_blocklisted_domain(host_clean: str, blocked_domains: frozenset[str]) -> bool:
    """Return True if host matches any blocked domain or subdomain."""
    return host_clean in blocked_domains or any(
        host_clean.endswith(f".{domain}") for domain in blocked_domains
    )


async def resolve_hostname(host_clean: str) -> list[str]:
    """Asynchronously resolve hostname to IP strings using loop.getaddrinfo with 2s timeout."""
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host_clean, None, type=socket.SOCK_STREAM),
        timeout=DNS_TIMEOUT_SECONDS,
    )
    ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        if sockaddr:
            ips.append(str(sockaddr[0]).split("%", 1)[0])
    return ips


async def _check_dns_target(host_clean: str, resolver: DnsResolver) -> None:
    try:
        ipaddress.ip_address(host_clean)
        return
    except ValueError:
        pass

    try:
        resolved_ips = await resolver(host_clean)
    except (socket.gaierror, TimeoutError, OSError) as exc:
        logger.warning("DNS resolution failed for host=%s: %s", host_clean, type(exc).__name__)
        return

    for ip_str in resolved_ips:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_disallowed_ip(ip):
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message="Target hostname resolves to a private or disallowed IP address.",
            )


async def _check_safe_browsing(
    url: str,
    api_key: str,
    http_client: httpx.AsyncClient | None,
) -> None:
    if not api_key:
        return

    body = {
        "client": {"clientId": "shortlink", "clientVersion": "0.1.0"},
        "threatInfo": {
            "threatTypes": [
                "MALWARE",
                "SOCIAL_ENGINEERING",
                "UNWANTED_SOFTWARE",
                "POTENTIALLY_HARMFUL_APPLICATION",
            ],
            "platformTypes": ["ANY_PLATFORM"],
            "threatEntryTypes": ["URL"],
            "threatEntries": [{"url": url}],
        },
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=SAFE_BROWSING_TIMEOUT_SECONDS)
    try:
        response = await client.post(
            SAFE_BROWSING_ENDPOINT,
            params={"key": api_key},
            json=body,
            timeout=SAFE_BROWSING_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            logger.warning("Safe Browsing API returned HTTP %s", response.status_code)
            return
        data = response.json()
        if isinstance(data, dict) and data.get("matches"):
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message="URL was flagged as unsafe by Safe Browsing.",
            )
    except AppError:
        raise
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        logger.warning("Safe Browsing check error: %s", type(exc).__name__)
    finally:
        if owns_client:
            await client.aclose()


async def validate_url_target(
    url: str,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
    resolver: DnsResolver | None = None,
) -> None:
    """Run async create-time safety checks: self-URL, blocklist, DNS, and Safe Browsing."""
    parsed = urlsplit(url)
    host_clean = (parsed.hostname or "").rstrip(".").lower().split("%", 1)[0]

    base_host = (urlsplit(settings.BASE_URL).hostname or "").rstrip(".").lower().split("%", 1)[0]
    if base_host and host_clean == base_host:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="URLs pointing to this service are not allowed.",
        )

    if is_blocklisted_domain(host_clean, load_blocklist()):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Destination domain is blocklisted.",
        )

    await _check_dns_target(host_clean, resolver or resolve_hostname)
    await _check_safe_browsing(url, settings.SAFE_BROWSING_API_KEY, http_client)
