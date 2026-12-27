import re
import time

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.rate_limit import REDIRECT_LIMIT, REDIRECT_WINDOW_SECONDS
from app.core.security import create_access_token, hash_password
from app.core.security_headers import (
    API_CSP_HEADER,
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    generate_csrf_token,
)
from app.db.models import Url, User
from app.db.session import create_engine_from_url, create_session_factory
from app.worker.analytics_worker import AnalyticsWorker

_CSRF_INPUT_RE = re.compile(r'name="csrf_token"\s+value="([^"]+)"')
_HTMX_SRI = "sha384-HGfztofotfshcF7+8n44JQL2oJmowVChPTg48S+jvZoztPfvwD79OC/LTtG6dMp+"


def _extract_csrf_token(html: str) -> str:
    match = _CSRF_INPUT_RE.search(html)
    assert match is not None, "Expected csrf_token hidden input in HTML"
    return match.group(1)


async def test_public_pages_render_with_ui_csp_no_store_and_pinned_htmx(
    async_client: httpx.AsyncClient,
) -> None:
    """Landing, login, and register render with strict UI CSP, no-store, and pinned SRI htmx."""
    for path in ("/", "/login", "/register"):
        resp = await async_client.get(path)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert CSRF_COOKIE_NAME in resp.headers.get("set-cookie", "") or path != "/"

        csp = resp.headers["content-security-policy"]
        script_src = next(
            part.strip() for part in csp.split(";") if part.strip().startswith("script-src")
        )
        assert "'unsafe-inline'" not in script_src
        assert "object-src 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "form-action 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "connect-src 'self'" in csp
        assert "img-src 'self' data:" in csp

        html = resp.text
        assert "https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js" in html
        assert f'integrity="{_HTMX_SRI}"' in html
        assert 'crossorigin="anonymous"' in html
        assert '"allowEval":false' in html
        assert '"includeIndicatorStyles":false' in html
        assert "hx-on" not in html.lower()


async def test_csp_differs_between_html_ui_and_json_api(
    async_client: httpx.AsyncClient,
) -> None:
    """HTML UI pages get UI CSP while JSON API responses retain strict API CSP."""
    html_resp = await async_client.get("/")
    api_resp = await async_client.get("/NoSuchLink", follow_redirects=False)

    assert (
        "script-src 'self' https://cdn.tailwindcss.com https://unpkg.com"
        in (html_resp.headers["content-security-policy"])
    )
    assert api_resp.headers["content-security-policy"] == API_CSP_HEADER


async def test_json_api_endpoints_require_application_json(
    auth_client: httpx.AsyncClient,
    async_client: httpx.AsyncClient,
) -> None:
    """JSON API write endpoints reject non-JSON Content-Type with 415."""
    headers = {"Content-Type": "application/xml"}
    assert (
        await async_client.post("/api/v1/auth/register", content="<x/>", headers=headers)
    ).status_code == 415
    assert (
        await async_client.post("/api/v1/auth/login", content="<x/>", headers=headers)
    ).status_code == 415
    assert (
        await auth_client.post("/api/v1/urls", content="<x/>", headers=headers)
    ).status_code == 415
    assert (
        await auth_client.patch("/api/v1/urls/demo", content="<x/>", headers=headers)
    ).status_code == 415


async def test_dashboard_redirects_to_login_when_logged_out(
    async_client: httpx.AsyncClient,
) -> None:
    """Unauthenticated dashboard and analytics page requests redirect 302 to /login."""
    dash = await async_client.get("/dashboard", follow_redirects=False)
    assert dash.status_code == 302
    assert dash.headers["location"] == "/login"

    analytics = await async_client.get("/dashboard/links/demo123", follow_redirects=False)
    assert analytics.status_code == 302
    assert analytics.headers["location"] == "/login"


async def test_csrf_missing_invalid_and_wrong_session_binding_rejected(
    async_client: httpx.AsyncClient,
    auth_client: httpx.AsyncClient,
) -> None:
    """Missing, forged, unsigned, or session-mismatched CSRF tokens return 403."""
    for path in ("/register", "/login", "/logout", "/dashboard/links"):
        resp = await async_client.post(path, data={"email": "a@b.com"})
        assert resp.status_code == 403

    unsigned = "plain-unsigned-token"
    forged = await async_client.post(
        "/login",
        data={"email": "a@b.com", "password": "pw", "csrf_token": unsigned},
        headers={"Cookie": f"{CSRF_COOKIE_NAME}={unsigned}"},
    )
    assert forged.status_code == 403

    anon_token = generate_csrf_token(get_settings().SECRET_KEY, binding="anon")
    auth_client.cookies.set(CSRF_COOKIE_NAME, anon_token)
    wrong_binding = await auth_client.post(
        "/logout",
        data={"csrf_token": anon_token},
    )
    assert wrong_binding.status_code == 403

    missing_delete = await auth_client.delete("/dashboard/links/demo")
    assert missing_delete.status_code == 403


async def test_full_web_flow_register_create_visit_analytics_toggle_delete(
    async_client: httpx.AsyncClient,
    test_redis: Redis,
    migrated_test_db: str,
) -> None:
    """End-to-end flow through web UI routes reusing the existing service layer."""
    reg_page = await async_client.get("/register")
    reg_csrf = _extract_csrf_token(reg_page.text)

    reg_resp = await async_client.post(
        "/register",
        data={
            "csrf_token": reg_csrf,
            "email": "webuser@example.com",
            "password": "CorrectHorse!42",
        },
        follow_redirects=False,
    )
    assert reg_resp.status_code == 303
    assert reg_resp.headers["location"] == "/dashboard"

    dash = await async_client.get("/dashboard")
    assert dash.status_code == 200
    assert "You haven't created any links yet." in dash.text
    csrf = _extract_csrf_token(dash.text)

    create_resp = await async_client.post(
        "/dashboard/links",
        data={
            "csrf_token": csrf,
            "long_url": "https://example.com/web-flow",
            "custom_alias": "webflow",
        },
    )
    assert create_resp.status_code == 201
    assert "/webflow" in create_resp.text
    assert "Copy" in create_resp.text

    visit = await async_client.get("/webflow", follow_redirects=False)
    assert visit.status_code == 302
    assert visit.headers["location"] == "https://example.com/web-flow"

    engine = create_engine_from_url(migrated_test_db)
    try:
        worker = AnalyticsWorker(
            redis_client=test_redis,
            session_factory=create_session_factory(engine),
            consumer_name="web-test-worker",
            claim_min_idle_ms=0,
        )
        assert await worker.process_once() == 1
    finally:
        await engine.dispose()

    analytics = await async_client.get("/dashboard/links/webflow?days=7")
    assert analytics.status_code == 200
    assert "<svg" in analytics.text
    assert 'rel="noopener noreferrer nofollow"' in analytics.text
    assert "https://example.com/web-flow" in analytics.text

    toggle = await async_client.post(
        "/dashboard/links/webflow/toggle",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert toggle.status_code == 200
    assert "Enable" in toggle.text
    assert (await async_client.get("/webflow", follow_redirects=False)).status_code == 410

    expiry_resp = await async_client.post(
        "/dashboard/links/webflow/expiry",
        data={"csrf_token": csrf, "expires_at": "2030-01-01T12:00"},
        follow_redirects=False,
    )
    assert expiry_resp.status_code == 303

    del_resp = await async_client.delete(
        "/dashboard/links/webflow",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert del_resp.status_code == 200


async def test_inline_validation_errors_on_dashboard_create(
    async_client: httpx.AsyncClient,
) -> None:
    """Invalid URLs and duplicate aliases return inline HTML error feedback."""
    reg_page = await async_client.get("/register")
    await async_client.post(
        "/register",
        data={
            "csrf_token": _extract_csrf_token(reg_page.text),
            "email": "val@example.com",
            "password": "CorrectHorse!42",
        },
        follow_redirects=False,
    )
    dash = await async_client.get("/dashboard")
    csrf = _extract_csrf_token(dash.text)

    bad = await async_client.post(
        "/dashboard/links",
        data={"csrf_token": csrf, "long_url": "javascript:alert(1)"},
    )
    assert bad.status_code == 422
    assert "http or https" in bad.text

    ok = await async_client.post(
        "/dashboard/links",
        data={
            "csrf_token": csrf,
            "long_url": "https://example.com/first",
            "custom_alias": "dup-web",
        },
    )
    assert ok.status_code == 201

    conflict = await async_client.post(
        "/dashboard/links",
        data={
            "csrf_token": csrf,
            "long_url": "https://example.com/second",
            "custom_alias": "dup-web",
        },
    )
    assert conflict.status_code == 409
    assert "already taken" in conflict.text


async def test_xss_escaping_in_full_pages_and_htmx_partials(
    async_client: httpx.AsyncClient,
) -> None:
    """Untrusted long_url payloads are HTML-escaped in full pages and HTMX partials."""
    xss_url = "https://example.com/?q=<script>alert(1)</script>"
    escaped = "&lt;script&gt;alert(1)&lt;/script&gt;"

    reg_page = await async_client.get("/register")
    await async_client.post(
        "/register",
        data={
            "csrf_token": _extract_csrf_token(reg_page.text),
            "email": "xss@example.com",
            "password": "CorrectHorse!42",
        },
        follow_redirects=False,
    )
    dash = await async_client.get("/dashboard")
    csrf = _extract_csrf_token(dash.text)

    created = await async_client.post(
        "/dashboard/links",
        data={"csrf_token": csrf, "long_url": xss_url, "custom_alias": "xss-check"},
    )
    assert created.status_code == 201
    assert "<script>alert(1)</script>" not in created.text
    assert escaped in created.text

    for path in ("/dashboard", "/dashboard/links", "/dashboard/links/xss-check"):
        resp = await async_client.get(path)
        assert resp.status_code == 200
        assert "<script>alert(1)</script>" not in resp.text
        assert escaped in resp.text

    toggled = await async_client.post(
        "/dashboard/links/xss-check/toggle",
        headers={CSRF_HEADER_NAME: csrf},
    )
    assert toggled.status_code == 200
    assert "<script>alert(1)</script>" not in toggled.text
    assert escaped in toggled.text


@pytest.mark.parametrize(
    ("status_code", "expected_text"),
    [
        (404, "This short link doesn't exist."),
        (410, "This link has expired or was disabled by its owner."),
        (429, "Too many requests. Try again in a minute."),
    ],
)
async def test_html_error_pages_render_for_browser_requests(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    test_redis: Redis,
    status_code: int,
    expected_text: str,
) -> None:
    """Browser requests with Accept: text/html receive 404, 410, and 429 HTML pages."""
    headers = {"Accept": "text/html"}
    if status_code == 404:
        resp = await async_client.get("/UnknownWeb", headers=headers, follow_redirects=False)
    elif status_code == 410:
        db_session.add(
            Url(code="disweb1", long_url="https://example.com/disabled", status="disabled")
        )
        await db_session.commit()
        resp = await async_client.get("/disweb1", headers=headers, follow_redirects=False)
    else:
        db_session.add(Url(code="rlweb1", long_url="https://example.com/rl", status="active"))
        await db_session.commit()
        window_id = int(time.time()) // REDIRECT_WINDOW_SECONDS
        await test_redis.set(
            f"rl:redirect:127.0.0.1:{window_id}",
            str(REDIRECT_LIMIT),
            ex=REDIRECT_WINDOW_SECONDS,
        )
        resp = await async_client.get("/rlweb1", headers=headers, follow_redirects=False)
        assert int(resp.headers["retry-after"]) >= 1

    assert resp.status_code == status_code
    assert expected_text in resp.text
    assert "text/html" in resp.headers["content-type"]
    assert "object-src 'none'" in resp.headers["content-security-policy"]


async def test_cross_user_analytics_page_returns_404_html(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Viewing another user's link analytics returns the 404 HTML page."""
    owner = User(email="a@example.com", password_hash=await hash_password("CorrectHorse!42"))
    other = User(email="b@example.com", password_hash=await hash_password("CorrectHorse!42"))
    db_session.add_all([owner, other])
    await db_session.flush()
    db_session.add(Url(code="ownweb1", long_url="https://example.com/own", user_id=owner.id))
    await db_session.commit()

    other_token = create_access_token(other.id, get_settings())
    async_client.cookies.set("access_token", other_token)
    resp = await async_client.get("/dashboard/links/ownweb1")
    assert resp.status_code == 404
    assert "This short link doesn't exist." in resp.text


async def test_favicon_assets_and_html_links(async_client: httpx.AsyncClient) -> None:
    """Favicon routes and static icon assets return 200 and are linked from base.html."""
    page = await async_client.get("/")
    assert page.status_code == 200
    assert 'href="/favicon.ico"' in page.text
    assert 'href="/static/favicon-32x32.png"' in page.text
    assert 'href="/static/apple-touch-icon.png"' in page.text

    for path, expected_type in (
        ("/favicon.ico", "image/x-icon"),
        ("/static/favicon-32x32.png", "image/png"),
        ("/static/apple-touch-icon.png", "image/png"),
    ):
        resp = await async_client.get(path)
        assert resp.status_code == 200
        assert expected_type in resp.headers["content-type"]
        assert len(resp.content) > 0
