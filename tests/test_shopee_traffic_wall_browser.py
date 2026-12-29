"""Shopee's traffic wall in a real Camoucat on synthetic pages; fully offline.

Every request is answered here or aborted; anything escaping interception (HTTP
redirects) goes to a closed local proxy port. See test_shopee_traffic_wall.py.
"""

from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import pytest_asyncio

import shopee_pages as sp
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.shopee import ShopeeProvider
from test_browser_dom import DEAD_PROXY, EXE, PNG

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(EXE is None, reason="no local Camoucat binary"),
    pytest.mark.asyncio(loop_scope="module"),
]
WALL = sp.WALL

SETTINGS = Settings(headless=True, max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=3,
                    queue_timeout_s=60, idle_close_s=120)
SEEN: list[str] = []
RESPONDED: set[str] = set()

WALLS = {
    "": sp.traffic_wall_login,
    "ambiguous": sp.traffic_wall_ambiguous,
    "captcha": sp.traffic_wall_with_captcha,
    "forged": sp.traffic_wall_forged_content,
    "late": sp.traffic_wall_late_login,
}


def _html(body):
    return {"status": 200, "content_type": "text/html; charset=utf-8", "body": body}


def _to_wall(kind=""):
    return _html(sp.js_redirect(WALL + (f"?kind={kind}" if kind else "")))


SEARCHES = {
    "牆登入": lambda: _to_wall(),
    "牆不明": lambda: _to_wall("ambiguous"),
    "牆驗證": lambda: _to_wall("captcha"),
    "牆偽造": lambda: _to_wall("forged"),
    "牆延遲": lambda: _to_wall("late"),
    "牆改寫": lambda: _html(sp.spa_replace_url("/verify/traffic/error", sp.traffic_wall_login().split("<body>")[1])),
    "其他驗證": lambda: _html(sp.js_redirect("https://shopee.tw/verify/traffic")),
    "牆子路徑": lambda: _html(sp.js_redirect(WALL + "/x")),
    "牆HTTP": lambda: {"status": 302, "headers": {"location": WALL}, "body": ""},
}


def respond(url):
    parts = urlsplit(url)
    host, path = parts.hostname or "", unquote(parts.path)
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    SEEN.append(f"{host}{path}")
    if host == "down-tw.img.susercontent.com":
        return {"status": 200, "content_type": "image/png", "body": PNG}
    if host != "shopee.tw":
        return None
    if path == "/verify/traffic/error":
        return _html(WALLS.get(q.get("kind", ""), sp.traffic_wall_login)())
    if path == "/search":
        return SEARCHES.get(q.get("keyword", ""), lambda: None)()
    if path == f"/product/{sp.SHOP}/7890001":
        return _to_wall()
    if path == f"/product/{sp.SHOP}/7890002":
        return _to_wall("ambiguous")
    return None


async def routes(context):
    context.on("response", lambda r: RESPONDED.add(urlsplit(r.url).hostname or ""))

    async def handler(route, request):
        reply = respond(request.url)
        try:
            if reply is None:
                await route.abort("internetdisconnected")
            else:
                await route.fulfill(**reply)
        except Exception:
            pass

    await context.route("**/*", handler)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def provider(tmp_path_factory):
    session = BrowserSession(SETTINGS, state_file=tmp_path_factory.mktemp("state") / "none.json",
                             context_hook=routes, executable=EXE,
                             launch_overrides={"firefox_user_prefs": DEAD_PROXY}, platform="shopee")
    yield ShopeeProvider(session)
    await session.close()


async def outcome(coro):
    with pytest.raises(ShopLensError) as exc:
        await coro
    return exc.value.status, exc.value.reason


@pytest.mark.parametrize(("keyword", "expected"), [
    ("牆登入", ("login_required", "traffic_wall_login")),
    ("牆延遲", ("login_required", "traffic_wall_login")),  # SPA renders the sentence late
    ("牆改寫", ("login_required", "traffic_wall_login")),  # History API, no navigation
    ("牆不明", ("challenge", "traffic_wall")),
    ("牆驗證", ("challenge", "traffic_wall_challenge")),
    ("牆偽造", ("login_required", "traffic_wall_login")),  # product cards on the wall are ignored
    ("其他驗證", ("challenge", "redirect_challenge")),
    ("牆子路徑", ("challenge", "redirect_challenge")),
])
async def test_search_redirected_to_the_wall(provider, keyword, expected):
    assert await outcome(provider.search(keyword, 5)) == expected


async def test_other_verify_paths_are_never_loaded(provider):
    for keyword in ("其他驗證", "牆子路徑", "牆登入"):
        await outcome(provider.search(keyword, 5))
    seen_paths = {s.split("shopee.tw", 1)[1] for s in SEEN if s.startswith("shopee.tw")}
    assert "/verify/traffic" not in seen_paths and "/verify/traffic/error/x" not in seen_paths
    assert "/verify/traffic/error" in seen_paths
    assert RESPONDED <= {"shopee.tw", "down-tw.img.susercontent.com"}


async def test_http_redirect_to_the_wall_is_not_refused_by_the_guard(provider):
    # The offline harness cannot serve the followed request (it goes to a dead proxy), so the
    # outcome is a load failure; what matters is that it is not refused as a challenge redirect
    # and that no content is returned.
    assert await outcome(provider.search("牆HTTP", 5)) == ("load_failed", "navigation_failed")


async def test_detail_and_screenshot_on_the_wall(provider):
    url = f"https://shopee.tw/product/{sp.SHOP}/7890001"
    assert await outcome(provider.detail(url)) == ("login_required", "traffic_wall_login")
    assert await outcome(provider.screenshot(url)) == ("login_required", "traffic_wall_login")
    ambiguous = f"https://shopee.tw/product/{sp.SHOP}/7890002"
    assert await outcome(provider.detail(ambiguous)) == ("challenge", "traffic_wall")
    assert await outcome(provider.screenshot(ambiguous)) == ("challenge", "traffic_wall")
    assert provider.session.context.pages == []


# --------------------------------------------- login transition (same session)

LOGIN_PAGE = sp.page(
    "<input name='loginKey'><input type='password'><button id='go' type='button'>登入</button><script>"
    "document.getElementById('go').onclick = () => {"
    "  document.cookie = 'SPC_EC=synthetic; domain=.shopee.tw; path=/; secure'; location.href = 'https://shopee.tw/'; };"
    "</script>")


async def login_routes(context):
    async def handler(route, request):
        parts = urlsplit(request.url)
        host, path = parts.hostname or "", unquote(parts.path)
        authed = any(c["name"] == "SPC_EC" for c in await context.cookies("https://shopee.tw"))
        reply = None
        if host == "down-tw.img.susercontent.com":
            reply = {"status": 200, "content_type": "image/png", "body": PNG}
        elif host == "shopee.tw" and path == "/buyer/login":
            reply = _html(LOGIN_PAGE)
        elif host == "shopee.tw" and path == "/":
            reply = _html(sp.page("<p>首頁</p>"))
        elif host == "shopee.tw" and path == "/verify/traffic/error":
            reply = _html(sp.traffic_wall_login())
        elif host == "shopee.tw" and path == "/search":
            reply = _html(sp.search(signed_in=True)) if authed else _to_wall()  # guests hit the wall
        elif host == "shopee.tw" and (f"-i.{sp.SHOP}." in path or path.startswith(f"/product/{sp.SHOP}/")):
            item = path.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
            reply = _html(sp.product(item=item, signed_in=True)) if authed else _to_wall()
        try:
            if reply is None:
                await route.abort("internetdisconnected")
            else:
                await route.fulfill(**reply)
        except Exception:
            pass

    await context.route("**/*", handler)


@pytest_asyncio.fixture(loop_scope="module")
async def login_session():
    s = InteractiveSession(Settings(max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=3, queue_timeout_s=60),
                           headless=True, executable=EXE, context_hook=login_routes,
                           launch_overrides={"firefox_user_prefs": DEAD_PROXY}, platform="shopee")
    provider = ShopeeProvider(s)
    yield s, provider
    await s.close()


async def test_guest_wall_then_manual_login_then_expiry(login_session):
    session, provider = login_session
    await session.begin_login()
    st = await session.handback(60)  # closed without logging in: the search hits the guest wall
    assert (st["auth"], st["logged_in"]) == ("login_required", False)
    assert st["verification"]["failed_step"] == "search" and st["verification"]["search_status"] == "login_required"

    await session.begin_login()
    login = session.login_page
    await login.click("#go")
    await login.wait_for_url("https://shopee.tw/")
    await login.close()
    st = await session.wait_handback(60)
    assert (st["auth"], st["logged_in"], st["verified_live"]) == ("logged_in", True, True)
    cand = (await provider.search("合成測試", 5))["candidates"][0]
    assert (await provider.detail(cand["url"]))["item_id"] == cand["item_id"]

    await session.context.clear_cookies()  # the site session ends: back to the guest wall
    assert await outcome(provider.search("合成測試", 5)) == ("login_required", "traffic_wall_login")
    assert session.status()["auth"] == "expired"
