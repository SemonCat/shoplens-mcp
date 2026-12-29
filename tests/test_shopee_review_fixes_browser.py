"""Browser regressions for the Shopee review: main-image selection and the state-file login guard.

Real headless Camoucat on synthetic pages; every request is answered here or aborted, and
anything escaping interception goes to a closed local proxy port.
"""

import asyncio
from urllib.parse import unquote, urlsplit

import pytest
import pytest_asyncio

import shopee_pages as sp
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings
from shoplens_mcp.interactive import LOGIN_SAFE_PREFS, LoginNavGuard
from shoplens_mcp.shopee import PROBE_JS, ShopeeProvider, is_login_nav_allowed
from test_browser_dom import DEAD_PROXY, EXE, PNG

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(EXE is None, reason="no local Camoucat binary"),
    pytest.mark.asyncio(loop_scope="module"),
]
SETTINGS = Settings(headless=True, max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=3,
                    queue_timeout_s=60, idle_close_s=120)
RESPONDED: set[str] = set()
PAGES = {"7890101": sp.bg_wrapper_product, "7890102": sp.bg_leaf_product, "7890103": sp.oversized_bg_product}

LOGIN_PAGE = sp.page(
    "<button id='fb' type='button'>Facebook</button><button id='pop' type='button'>Google</button>"
    "<button id='acc' type='button'>帳號</button><script>"
    "const h = document.documentElement; h.dataset.pk = typeof PublicKeyCredential;"
    "(navigator.credentials ? navigator.credentials.get({publicKey: {}}) : Promise.reject({name: 'absent'}))"
    ".then(() => 'got', (e) => (e && e.name) || 'error').then((r) => { h.dataset.cred = r; });"
    "document.getElementById('fb').onclick = () => { location.href = 'https://www.facebook.com/login'; };"
    "document.getElementById('pop').onclick = () => window.open('https://accounts.google.com/');"
    "document.getElementById('acc').onclick = () => { location.href = 'https://accounts.shopee.tw/x'; };"
    "</script>")


def html(body):
    return {"status": 200, "content_type": "text/html; charset=utf-8", "body": body}


async def routes(context):
    context.on("response", lambda r: RESPONDED.add(urlsplit(r.url).hostname or ""))

    async def handler(route, request):
        parts = urlsplit(request.url)
        host, path = parts.hostname or "", unquote(parts.path)
        reply = None
        if host == "down-tw.img.susercontent.com":
            reply = {"status": 200, "content_type": "image/png", "body": PNG}
        elif host == "shopee.tw" and path == "/buyer/login":
            reply = html(LOGIN_PAGE)
        elif host == "shopee.tw" and path == "/redirect-out":
            reply = {"status": 302, "headers": {"location": "https://www.facebook.com/dialog"}, "body": ""}
        elif host == "accounts.shopee.tw":
            reply = html(sp.page("<p>帳號</p>"))
        elif host == "shopee.tw" and path.startswith(f"/product/{sp.SHOP}/"):
            item = path.rsplit("/", 1)[-1]
            reply = html(PAGES[item](item)) if item in PAGES else None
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


def url(item):
    return f"https://shopee.tw/product/{sp.SHOP}/{item}"


VISIBLE_TEXT = """() => {
  const out = [];
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const t = n.nodeValue.trim();
    if (!t) continue;
    let hidden = false;
    for (let e = n.parentElement; e; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.opacity === '0' || cs.display === 'none') hidden = true;
    }
    if (!hidden) out.push(t);
  }
  return out;
}"""


async def test_background_wrapper_never_widens_the_screenshot_allowlist(provider):
    async with provider.session.page() as page:
        await page.goto(url("7890101"), wait_until="domcontentloaded")
        probe = await page.evaluate(PROBE_JS, "shot")
        assert probe["detail"]["image"].endswith("synthetic7890101?x=track")  # the inner <img>, not the wrapper
        leaks = await page.evaluate(VISIBLE_TEXT)
        assert sp.PRIVATE not in leaks and sp.BUYER not in " ".join(leaks)
        assert set(leaks) <= {"合成 蝦皮測試 保溫瓶 500ml", "$1,299"}, leaks
    image, meta = await provider.screenshot(url("7890101"))
    assert image[:2] == b"\xff\xd8" and meta["item_id"] == "7890101"


async def test_background_leaf_is_still_a_main_image(provider):
    out = await provider.detail(url("7890102"))
    assert out["image_url"] == "https://down-tw.img.susercontent.com/file/tw-11134207-synthetic7890102"
    image, meta = await provider.screenshot(url("7890102"))
    assert image[:2] == b"\xff\xd8" and meta["shop_id"] == sp.SHOP


async def test_oversized_background_is_never_the_main_image(provider):
    out = await provider.detail(url("7890103"))
    assert out["image_url"] == "https://down-tw.img.susercontent.com/file/tw-11134207-synthetic7890103"
    _, meta = await provider.screenshot(url("7890103"))
    assert meta["crop"]["height"] < 1000


# ----------------------------------------------------- state-file login guard


@pytest_asyncio.fixture(loop_scope="module")
async def login_page():
    guard = LoginNavGuard(is_login_nav_allowed)

    async def hook(context):
        await routes(context)
        await guard.install(context)  # registered last, so it runs first, like `login --platform shopee`

    session = BrowserSession(SETTINGS, use_state=False, context_hook=hook, executable=EXE, platform="shopee",
                             launch_overrides={"firefox_user_prefs": {**DEAD_PROXY, **LOGIN_SAFE_PREFS},
                                               "main_world_eval": True})
    async with session.page() as page:
        await page.goto("https://shopee.tw/buyer/login", wait_until="domcontentloaded")
        yield page, guard
    await session.close()


async def test_state_file_login_blocks_third_party_and_webauthn(login_page):
    page, guard = login_page
    await page.wait_for_selector("html[data-cred]", state="attached", timeout=10000)
    assert (await page.get_attribute("html", "data-pk"), await page.get_attribute("html", "data-cred")) == (
        "undefined", "NotAllowedError")
    await page.click("#fb")
    async with page.expect_popup() as info:
        await page.click("#pop")
    popup = await info.value
    await asyncio.sleep(0.5)
    assert guard.blocked >= 2 and not guard.left_allowlist
    assert popup.url in ("about:blank", "") or "google" not in popup.url
    with pytest.raises(Exception):
        await page.goto("https://evil.example/", timeout=5000)
    assert page.url == "https://shopee.tw/buyer/login"
    assert not {"www.facebook.com", "accounts.google.com", "evil.example"} & RESPONDED
    await page.click("#acc")  # a shopee.tw subdomain stays allowed
    await page.wait_for_url("https://accounts.shopee.tw/x")


async def test_state_file_login_marks_an_http_redirect_off_the_allowlist(login_page):
    page, guard = login_page
    with pytest.raises(Exception):
        await page.goto("https://shopee.tw/redirect-out", timeout=5000)
    await asyncio.sleep(0.5)
    assert guard.left_allowlist is True and page.is_closed()
    assert "www.facebook.com" not in RESPONDED
