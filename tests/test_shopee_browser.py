"""Shopee Taiwan in a real Camoucat browser against synthetic pages served by request interception.

Fully offline: every request is answered from tests/shopee_pages.py or aborted, and
anything escaping interception (HTTP redirects) goes to a closed local proxy port.
Skipped unless a local Camoucat binary is available.
"""

import asyncio
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import pytest_asyncio

import shopee_pages as sp
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.shopee import PROBE_JS, ShopeeProvider
from test_browser_dom import DEAD_PROXY, EXE, PNG

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(EXE is None, reason="no local Camoucat binary"),
    pytest.mark.asyncio(loop_scope="module"),
]

SETTINGS = Settings(headless=True, max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=4,
                    queue_timeout_s=60, idle_close_s=120)
SERVED = {"shopee.tw", "down-tw.img.susercontent.com"}
SEEN: set[str] = set()
RESPONDED: set[str] = set()


def html(body):
    return {"status": 200, "content_type": "text/html; charset=utf-8", "body": body}


def redirect(location):
    return {"status": 302, "headers": {"location": location}, "body": ""}


S = sp.SHOP
DETAILS = {
    "7890001": lambda: html(sp.product()),
    "7890002": lambda: html(sp.delayed(sp.product(item="7890002"))),  # SPA: content after a delay
    "7890003": lambda: redirect("https://shopee.tw/buyer/login?next=%2Fproduct"),
    "7890004": lambda: redirect("https://shopee.tw/verify/traffic"),
    "7890005": lambda: html(sp.delayed(sp.not_found())),  # SPA "not found" at the product URL
    "7890006": lambda: html(sp.spa_replace_url("/x-i.123456.7777777", "<h1>別的商品</h1>")),
    "7890007": lambda: html(sp.spa_replace_url("/buyer/login?next=x", sp.login_form_html())),
    "7890008": lambda: html(sp.login_modal_over_product("7890008")),
    "7890009": lambda: html(sp.login_banner_product("7890009")),
    "7890010": lambda: html(sp.captcha_product()),
    "7890011": lambda: html(sp.js_redirect("https://evil.example/steal")),
    "7890012": lambda: html(sp.product(item="7890012", canonical="https://shopee.tw/product/999999/7890012")),
    "7890013": lambda: html(sp.product(item="7890013", ld_url="https://shopee.tw/x-i.123456.1111111")),
    "7890014": lambda: html(sp.review_mentions_delisted().replace(sp.ITEM, "7890014")),
    # Client-side redirect to the slug form of the same product (HTTP redirects are not served offline).
    "7890015": lambda: html(sp.js_redirect("https://shopee.tw/%E5%90%88%E6%88%90-i.123456.7890015?sp_atk=1")),
    "7890016": lambda: html(sp.title_only()),
    "7890017": lambda: html(sp.product(item="7890017", signed_in=False)),
    "7890018": lambda: html(sp.product(item="7890018", signed_in=None)),
    "7890020": lambda: html(sp.js_redirect("https://shopee.tw/product/654321/7890020")),  # same item, other shop
}
SEARCHES = {
    "合成測試": lambda: html(sp.search()),
    "空結果": lambda: html(sp.empty_search()),
    "無標記": lambda: html(sp.unmarked_search()),
    "要登入": lambda: redirect("https://shopee.tw/buyer/login?next=search"),
}


def respond(url: str):
    parts = urlsplit(url)
    host, path = parts.hostname or "", unquote(parts.path)
    SEEN.add(host)
    if host == "down-tw.img.susercontent.com":
        return {"status": 200, "content_type": "image/png", "body": PNG}
    if host != "shopee.tw":
        return None
    if path == "/product/654321/7890001":
        return html(sp.product())  # a page at another shop's URL whose canonical names shop 123456
    if path == "/product/654321/7890020":
        return html(sp.product(shop="654321", item="7890020"))
    if path == "/search":
        return SEARCHES.get(parse_qs(parts.query).get("keyword", [""])[0], lambda: None)()
    for prefix in (f"/product/{S}/", f"-i.{S}."):
        if prefix in path:
            item = path.rsplit("/" if prefix.startswith("/") else ".", 1)[-1]
            if item == "7890019":
                return "hang"
            if "-i." in path and item in ("7890001", "7890015"):
                return html(sp.product(item=item))
            return DETAILS.get(item, lambda: None)()
    return None


async def offline_routes(context):
    context.on("response", lambda r: RESPONDED.add(urlsplit(r.url).hostname or ""))

    async def handler(route, request):
        reply = respond(request.url)
        if reply == "hang":
            await asyncio.sleep(20)
            reply = None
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
                             context_hook=offline_routes, executable=EXE,
                             launch_overrides={"firefox_user_prefs": DEAD_PROXY}, platform="shopee")
    yield ShopeeProvider(session)
    await session.close()


def url(item, shop=S):
    return f"https://shopee.tw/product/{shop}/{item}"


async def status(coro):
    with pytest.raises(ShopLensError) as exc:
        await coro
    return exc.value.status, exc.value.reason


async def test_verified_detail(provider):
    out = await provider.detail("https://shopee.tw/合成保溫瓶-i.123456.7890001?sp_atk=abc&xptdk=def")
    assert out["verified"] and (out["shop_id"], out["item_id"]) == (S, "7890001")
    assert out["canonical_url"] == out["app_url"] == url("7890001")
    assert out["title"] == "合成 蝦皮測試 保溫瓶 500ml"  # not the recommended product
    assert out["price"] == {"amount": "1299.00", "amount_max": None, "currency": "TWD", "text": "$1,299"}
    assert out["shop"] == {"name": "合成好物賣場"}
    assert out["image_url"] == "https://down-tw.img.susercontent.com/file/tw-11134207-synthetic7890001"
    assert out["rating"] == {"score": "4.8", "count_text": "1.2萬", "sold_text": "3萬"}
    assert out["variants"] == [
        {"name": "顏色", "values": [{"label": "海軍藍", "disabled": False}, {"label": "珍珠白", "disabled": True}]},
        {"name": "容量", "values": [{"label": "500ml", "disabled": False}]},
    ]
    v = out["verification"]
    assert (v["canonical_link"], v["og_url"], v["ld_json_url"], v["account_header"]) == (
        "match", "match", "match", "signed_in")
    assert out["notices"] == [] and sp.BUYER not in str(out) and "cookie" not in str(out)


async def test_spa_content_that_renders_late_is_waited_for(provider):
    out = await provider.detail(url("7890002"))
    assert out["item_id"] == "7890002" and out["price"]["amount"] == "1299.00"


async def test_redirect_to_the_same_product_in_slug_form_is_accepted(provider):
    out = await provider.detail(url("7890015"))
    assert out["verified"] and out["canonical_url"] == url("7890015")


@pytest.mark.parametrize(("item", "expected"), [
    ("7890003", ("login_required", "redirect_login")),
    ("7890004", ("challenge", "redirect_challenge")),
    ("7890005", ("unavailable", "unavailable_marker")),
    ("7890006", ("unknown", "final_item_id_mismatch")),
    ("7890007", ("login_required", "redirect_login")),
    ("7890008", ("login_required", "login_modal_blocks_product")),
    ("7890010", ("challenge", "challenge_detected")),
    ("7890011", ("unknown", "redirect_offsite_blocked")),
    ("7890012", ("unknown", "page_names_other_item")),
    ("7890013", ("unknown", "page_names_other_item")),
    ("7890016", ("unknown", "product_content_not_found")),
    ("7890020", ("unknown", "final_item_id_mismatch")),
    ("7890099", ("load_failed", "navigation_failed")),
])
async def test_detail_failures(provider, item, expected):
    assert await status(provider.detail(url(item))) == expected


async def test_same_item_id_under_another_shop_is_not_the_product(provider):
    # Requested shop 654321; the page's canonical, og:url and JSON-LD name shop 123456.
    assert await status(provider.detail(url("7890001", shop="654321"))) == ("unknown", "page_names_other_item")


async def test_timeout(provider):
    assert (await status(provider.detail(url("7890019"))))[0] == "timeout"


async def test_non_blocking_login_prompt_is_a_notice_and_blocks_screenshots(provider):
    out = await provider.detail(url("7890009"))
    assert out["notices"] == ["login_prompt_visible"] and out["verification"]["account_header"] == "signed_out"
    assert await status(provider.screenshot(url("7890009"))) == ("login_required", "login_overlay_blocks_screenshot")


async def test_delisting_words_in_the_description_are_not_unavailable(provider):
    assert (await provider.detail(url("7890014")))["verified"] is True


async def test_account_header_signals(provider):
    assert (await provider.detail(url("7890017")))["verification"]["account_header"] == "signed_out"
    assert (await provider.detail(url("7890018")))["verification"]["account_header"] == "unknown"


async def test_search_candidates(provider):
    out = await provider.search("合成測試", 10)
    assert [(c["shop_id"], c["item_id"]) for c in out["candidates"]] == [(S, "7890001"), (S, "7890002")]
    a, b = out["candidates"]
    assert a["url"] == a["app_url"] == url("7890001") and a["verified"] is False
    assert a["price"]["amount"] == "1299.00" and a["sold_text"] == "1,234"
    assert (b["price"]["amount"], b["price"]["amount_max"], b["sold_text"]) == ("199.00", "399.00", "2.5萬")
    assert a["image_url"] == "https://down-tw.img.susercontent.com/file/tw-11134207-synthetic1"
    assert (await provider.search("合成測試", 1))["count"] == 1


async def test_search_statuses(provider):
    assert (await provider.search("空結果", 5))["status"] == "empty"
    assert await status(provider.search("無標記", 5)) == ("unknown", "no_candidates_no_empty_marker")
    assert await status(provider.search("要登入", 5)) == ("login_required", "redirect_login")


async def test_search_then_matching_detail_keeps_both_ids(provider):
    for cand in (await provider.search("合成測試", 5))["candidates"]:
        detail = await provider.detail(cand["url"])
        assert (detail["shop_id"], detail["item_id"]) == (cand["shop_id"], cand["item_id"])


async def test_screenshot_is_a_redacted_product_crop(provider):
    async with provider.session.page() as page:
        await page.goto(url("7890001"), wait_until="domcontentloaded")
        probe = await page.evaluate(PROBE_JS, "shot")
        assert probe["rect"]["has_image"] is True
        leaks = await page.evaluate("""() => {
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
        }""")
        assert sp.BUYER not in " ".join(leaks) and "cookie" not in " ".join(leaks)
        assert set(leaks) <= {"合成 蝦皮測試 保溫瓶 500ml", "$1,299"}, leaks
    image, meta = await provider.screenshot("https://shopee.tw/x-i.123456.7890001")
    assert image[:2] == b"\xff\xd8" and len(image) > 1000
    assert (meta["shop_id"], meta["item_id"], meta["verified"]) == (S, "7890001", True)
    assert 50 <= meta["crop"]["width"] <= 1400 and meta["crop"]["height"] < 1000


async def test_screenshot_refusals(provider):
    assert (await status(provider.screenshot(url("7890008"))))[0] == "login_required"
    assert (await status(provider.screenshot(url("7890016"))))[0] == "unknown"
    assert (await status(provider.screenshot(url("7890003"))))[0] == "login_required"
    assert (await status(provider.screenshot("https://evil.example/x-i.123456.7890001")))[0] == "invalid_input"


async def test_no_real_or_offsite_host_was_contacted(provider):
    assert "evil.example" not in SEEN and "evil.example" not in RESPONDED
    assert RESPONDED <= SERVED
    assert provider.session.context.pages == []


# --------------------------------------------------- same-session manual login

LOGIN_PROBE = (
    "<script>const h = document.documentElement; h.dataset.pk = typeof PublicKeyCredential;"
    "(navigator.credentials ? navigator.credentials.get({publicKey: {}}) : Promise.reject({name: 'absent'}))"
    ".then(() => 'got', (e) => (e && e.name) || 'error').then((r) => { h.dataset.cred = r; });</script>"
)
LOGIN_PAGE = sp.page(
    "<input name='loginKey'><input type='password'><button id='go' type='button'>登入</button>"
    "<button id='fb' type='button'>Facebook</button><script>"
    "document.getElementById('go').onclick = () => {"
    "  document.cookie = 'SPC_EC=synthetic; domain=.shopee.tw; path=/; secure'; location.href = 'https://shopee.tw/'; };"
    "document.getElementById('fb').onclick = () => { location.href = 'https://www.facebook.com/login'; };"
    "</script>", LOGIN_PROBE)


async def login_routes(context):
    context.on("response", lambda r: RESPONDED.add(urlsplit(r.url).hostname or ""))

    async def handler(route, request):
        parts = urlsplit(request.url)
        host, path = parts.hostname or "", unquote(parts.path)
        SEEN.add(host)
        authed = any(c["name"] == "SPC_EC" for c in await context.cookies("https://shopee.tw"))
        reply = None
        if host == "down-tw.img.susercontent.com":
            reply = {"status": 200, "content_type": "image/png", "body": PNG}
        elif (host, path) == ("shopee.tw", "/buyer/login"):
            reply = html(LOGIN_PAGE)
        elif (host, path) == ("shopee.tw", "/"):
            reply = html(sp.page("<p>首頁</p>"))
        elif (host, path) == ("shopee.tw", "/search"):
            reply = html(sp.search(signed_in=authed))  # public: results are shown signed out too
        elif host == "shopee.tw" and (f"-i.{S}." in path or path.startswith(f"/product/{S}/")):
            item = path.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
            reply = html(sp.product(item=item, signed_in=authed))  # public product page either way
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
    s = InteractiveSession(Settings(max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=4, queue_timeout_s=60),
                           headless=True, executable=EXE, context_hook=login_routes,
                           launch_overrides={"firefox_user_prefs": DEAD_PROXY}, platform="shopee")
    provider = ShopeeProvider(s)
    yield s, provider
    await s.close()


async def test_public_pages_without_login_are_not_logged_in(login_session):
    session, provider = login_session
    await session.begin_login()
    assert session.login_page.url == "https://shopee.tw/buyer/login"
    status = await session.handback(60)  # closed without logging in; search and product are public
    assert status["auth"] == "login_required" and status["logged_in"] is False
    assert status["verification"]["failed_step"] == "detail"


async def test_manual_login_then_tools_in_the_same_context(login_session):
    session, provider = login_session
    await session.begin_login()
    login = session.login_page
    await login.wait_for_selector("html[data-cred]", state="attached", timeout=10000)
    assert (await login.get_attribute("html", "data-pk"), await login.get_attribute("html", "data-cred")) == (
        "undefined", "NotAllowedError")  # WebAuthn / passkeys disabled
    blocked = session.blocked_navigations
    await login.click("#fb")  # third-party sign-in leaves the allowlist and is refused
    await asyncio.sleep(0.5)
    assert session.blocked_navigations > blocked and "www.facebook.com" not in RESPONDED
    assert await status(provider.search("合成測試", 5)) == ("login_in_progress", "login_tab_open")
    await login.click("#go")
    await login.wait_for_url("https://shopee.tw/")
    await login.close()
    st = await session.wait_handback(60)
    assert st["auth"] == "logged_in" and st["verified_live"] is True
    cand = (await provider.search("合成測試", 5))["candidates"][0]
    detail = await provider.detail(cand["url"])
    assert (detail["shop_id"], detail["item_id"]) == (cand["shop_id"], cand["item_id"])
    image, meta = await provider.screenshot(cand["url"])
    assert image[:2] == b"\xff\xd8" and meta["item_id"] == cand["item_id"]
    await session.context.clear_cookies()  # the site session ends
    assert (await provider.check_login(verify=True))["auth"] == "login_required"
