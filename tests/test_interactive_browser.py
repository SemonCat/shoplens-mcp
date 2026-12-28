"""Same-session login in a real (headless) Camoucat browser against a synthetic offline site.

A synthetic login page sets a first-party cookie; search and product pages show
real content only when the request's context carries it, so passing proves the
tools run in the exact context the human logged in to. Every request is served
here or aborted; anything escaping interception goes to a closed local proxy port.
"""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest

import pages
from shoplens_mcp.config import Settings
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.taobao import TaobaoProvider
from test_browser_dom import DEAD_PROXY, EXE, PNG

pytestmark = [pytest.mark.browser, pytest.mark.skipif(EXE is None, reason="no local Camoucat binary")]

SETTINGS = Settings(max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=4, queue_timeout_s=60, idle_close_s=1)
SEEN: list[str] = []  # hosts whose requests reached the synthetic server
RESPONDED: set[str] = set()
SERVED = {"login.taobao.com", "www.taobao.com", "s.taobao.com", "item.taobao.com", "detail.tmall.com", "img.alicdn.com"}

# Page scripts report what they see into the DOM: Camoucat evaluates test code in an
# isolated world, which cannot read page-script variables but shares the DOM.
PROBE = (
    "<script>const h = document.documentElement; h.dataset.pk = typeof PublicKeyCredential;"
    "(navigator.credentials ? navigator.credentials.create({publicKey: {}}) : Promise.reject({name: 'absent'}))"
    ".then(() => 'created', (e) => (e && e.name) || 'error').then((r) => { h.dataset.cred = r; });</script>"
)
LOGIN_PAGE = pages.page(
    "<input id='u'><button id='go' type='button'>登录</button>"
    "<button id='pop' type='button'>a</button><button id='pop2' type='button'>b</button>"
    "<iframe id='fr' src='https://login.taobao.com/frame'></iframe>"
    "<script>"
    "document.getElementById('go').onclick = () => {"
    "  document.cookie = 'synthetic_auth=1; domain=.taobao.com; path=/; secure';"
    "  location.href = 'https://www.taobao.com/'; };"
    "document.getElementById('pop').onclick = () => window.open('https://evil.example/phish');"
    "document.getElementById('pop2').onclick = () => window.open('https://login.taobao.com/frame');"
    "</script>"
)
LOGIN_PAGE = LOGIN_PAGE.replace("<head>", "<head>" + PROBE, 1)
FRAME_PAGE = pages.page("<p>frame</p>", PROBE)


async def offline_hook(context):
    context.on("response", lambda r: RESPONDED.add(urlsplit(r.url).hostname or ""))

    async def handler(route, request):
        parts = urlsplit(request.url)
        host, path = parts.hostname or "", parts.path
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        SEEN.append(host)
        if host == "img.alicdn.com":
            await route.fulfill(status=200, content_type="image/png", body=PNG)
            return
        authed = any(c["name"] == "synthetic_auth" for c in await context.cookies("https://s.taobao.com"))
        body = None
        if (host, path) == ("login.taobao.com", "/member/login.jhtml"):
            body = LOGIN_PAGE
        elif (host, path) == ("login.taobao.com", "/frame"):
            body = FRAME_PAGE
        elif (host, path) == ("www.taobao.com", "/"):
            body = pages.page("<p>首页</p>")
        elif (host, path) == ("s.taobao.com", "/search"):
            body = pages.adapt_search(False) if authed else pages.baxia_login_search()
        elif (host, path) == ("item.taobao.com", "/item.htm"):
            item = q.get("id", "")
            body = pages.modern_detail(item) if authed else pages.baxia_login_over_product(item)
        elif (host, path) == ("detail.tmall.com", "/item.htm"):
            body = pages.legacy_tmall_detail(q.get("id", "")) if authed else pages.baxia_login_detail()
        try:
            if body is None:
                await route.abort("internetdisconnected")
            else:
                await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)
        except Exception:
            pass

    await context.route("**/*", handler)


def make_session(hook=offline_hook) -> InteractiveSession:
    return InteractiveSession(SETTINGS, headless=True, executable=EXE, context_hook=hook,
                              launch_overrides={"firefox_user_prefs": DEAD_PROXY})


async def human_login(page):
    """What the human does in the login tab: log in, then close the tab to hand back."""
    await page.wait_for_selector("#go")
    await page.click("#go")
    await page.wait_for_url("https://www.taobao.com/")
    await page.close()


async def refused(coro):
    with pytest.raises(ShopLensError) as exc:
        await coro
    return exc.value.status, exc.value.reason


@pytest.fixture
async def session():
    s = make_session()
    TaobaoProvider(s)  # binds the verifier
    yield s
    await s.close()


async def test_login_then_tools_in_the_same_context(session):
    provider = TaobaoProvider(session)
    status = await session.begin_login()
    assert status["auth"] == "login_in_progress" and status["login_tab_open"]
    login = session.login_page

    before = len(SEEN)
    assert await refused(provider.search("合成卡片", 5)) == ("login_in_progress", "login_tab_open")
    assert "s.taobao.com" not in SEEN[before:]  # refused without touching any page

    # WebAuthn is gone before the first page script runs: main frame, child frame and popup.
    async def seen_by_page_scripts(target):
        await target.wait_for_selector("html[data-cred]", state="attached", timeout=10000)
        return (await target.get_attribute("html", "data-pk"), await target.get_attribute("html", "data-cred"))

    assert await seen_by_page_scripts(login) == ("undefined", "NotAllowedError")
    frame = next(f for f in login.frames if f.url.endswith("/frame"))
    assert await seen_by_page_scripts(frame) == ("undefined", "NotAllowedError")
    async with login.expect_popup() as info:
        await login.click("#pop2")
    popup = await info.value
    await popup.wait_for_load_state("domcontentloaded")
    assert await seen_by_page_scripts(popup) == ("undefined", "NotAllowedError")
    await popup.close()

    # Off-allowlist navigation from the login flow (popup or main frame) is refused.
    blocked = session.blocked_navigations
    async with login.expect_popup() as info:
        await login.click("#pop")
    await (await info.value).close()
    with pytest.raises(Exception):
        await login.goto("https://evil.example/landing", timeout=5000)
    assert session.blocked_navigations >= blocked + 2
    assert "evil.example" not in SEEN and "evil.example" not in RESPONDED

    assert login.url == "https://login.taobao.com/member/login.jhtml"
    async with login.expect_popup() as info:  # a popup still open at handback
        await login.click("#pop2")
    await (await info.value).wait_for_load_state("domcontentloaded")
    await human_login(login)
    status = await session.wait_handback(60)
    assert status["auth"] == "logged_in" and status["logged_in"] is True and status["verified_live"] is True
    assert session.context.pages == [session._keeper]  # leftover login popups were closed

    search = await provider.search("合成卡片", 5)
    first, second = search["candidates"]
    detail = await provider.detail(first["url"])
    assert detail["verified"] and detail["item_id"] == first["item_id"]
    tmall = await provider.detail(second["url"])
    assert tmall["canonical_url"].startswith("https://detail.tmall.com/")
    image, meta = await provider.screenshot(first["url"])
    assert image[:2] == b"\xff\xd8" and meta["item_id"] == first["item_id"]

    await asyncio.sleep(1.5)  # idle_close_s=1: interactive mode must not tear down
    assert session._browser.is_connected() and session.status()["auth"] == "logged_in"
    assert RESPONDED <= SERVED


async def test_handback_without_login_then_same_session_retry(session):
    provider = TaobaoProvider(session)
    await session.begin_login()
    browser = session._browser
    status = await session.handback(60)  # closed without logging in
    assert status["auth"] == "login_required" and status["logged_in"] is False
    assert (await refused(provider.search("合成卡片", 5)))[0] == "login_required"

    await session.begin_login()
    await human_login(session.login_page)
    assert (await session.wait_handback(60))["auth"] == "logged_in"
    assert session._browser is browser  # same browser, same context


async def test_expiry_is_reported_and_retry_recovers(session):
    provider = TaobaoProvider(session)
    await session.begin_login()
    await human_login(session.login_page)
    await session.wait_handback(60)
    await session.context.clear_cookies()  # the site session expires
    assert (await refused(provider.detail("600000000201")))[0] == "login_required"
    assert session.status()["auth"] == "expired"
    assert (await provider.check_login(verify=True))["auth"] == "login_required"
    await session.begin_login()
    await human_login(session.login_page)
    assert (await session.wait_handback(60))["auth"] == "logged_in"


async def test_concurrent_begin_login_single_tab(session):
    await asyncio.gather(*(session.begin_login() for _ in range(4)))
    assert len(session.context.pages) == 2  # keeper + one login tab


async def test_disconnect_fails_visibly_without_relaunch(session):
    provider = TaobaoProvider(session)
    await session.begin_login()
    await human_login(session.login_page)
    await session.wait_handback(60)
    await session._browser.close()  # the browser goes away underneath the session
    await asyncio.sleep(0.2)
    assert session.status()["auth"] == "session_lost"
    assert await refused(provider.search("合成卡片", 5)) == ("session_lost", "browser_disconnected")
    assert session._browser is not None and not session._browser.is_connected()  # not relaunched
