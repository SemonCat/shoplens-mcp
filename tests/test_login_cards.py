"""Regression: login modal vs challenge (hit-tested), current search card markup, no false zero.

Offline like test_browser_dom.py: every request is answered here or aborted, and
anything that escapes interception goes to a closed local proxy port.
"""

from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio

import pages
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.taobao import PROBE_JS, TaobaoProvider
from test_browser_dom import DEAD_PROXY, EXE, PNG

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(EXE is None, reason="no local Camoucat binary"),
    pytest.mark.asyncio(loop_scope="module"),
]

SEARCHES = {
    "合成卡片": pages.adapt_search,
    "登录弹窗": pages.baxia_login_search,
    "验证弹窗": pages.baxia_challenge_search,
    "登录加滑块": pages.baxia_login_with_slider_search,
    "只有加载中": pages.login_loading_only_search,
    "隐藏登录框": pages.hidden_login_frame_no_cards_search,
    "登录框含验证字样": pages.baxia_login_captcha_query_search,
}
DETAILS = {
    "600000000301": pages.baxia_login_detail,
    "600000000302": lambda: pages.baxia_login_over_product("600000000302"),
    "600000000303": lambda: pages.review_mentions_delisted("600000000303"),
    "600000000304": lambda: pages.account_text_inside_crop("600000000304"),
}
SERVED = {"s.taobao.com", "item.taobao.com", "detail.tmall.com", "img.alicdn.com"}
ROUTED: list[tuple[str, str]] = []  # (host, outcome)
RESPONDED: set[str] = set()


async def routes(context):
    context.on("response", lambda r: RESPONDED.add(urlsplit(r.url).hostname or ""))

    async def handler(route, request):
        parts = urlsplit(request.url)
        host, q = parts.hostname or "", {k: v[0] for k, v in parse_qs(parts.query).items()}
        body = None
        if host == "img.alicdn.com":
            ROUTED.append((host, "served"))
            await route.fulfill(status=200, content_type="image/png", body=PNG)
            return
        if (host, parts.path) == ("s.taobao.com", "/search") and q.get("q") in SEARCHES:
            body = SEARCHES[q["q"]]()
        elif (host, parts.path) == ("item.taobao.com", "/item.htm") and q.get("id") in DETAILS:
            body = DETAILS[q["id"]]()
        ROUTED.append((host, "served" if body else "aborted"))
        if body is None:
            await route.abort("internetdisconnected")
        else:
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

    await context.route("**/*", handler)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def provider(tmp_path_factory):
    settings = Settings(headless=True, max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=4,
                        queue_timeout_s=60, idle_close_s=120)
    session = BrowserSession(settings, state_file=tmp_path_factory.mktemp("state") / "none.json",
                             context_hook=routes, executable=EXE,
                             launch_overrides={"firefox_user_prefs": DEAD_PROXY})
    yield TaobaoProvider(session)
    await session.close()


async def status(coro):
    with pytest.raises(ShopLensError) as exc:
        await coro
    return exc.value.status, exc.value.reason


async def test_current_card_markup_and_split_price(provider):
    out = await provider.search("合成卡片", 10)
    assert [c["item_id"] for c in out["candidates"]] == ["600000000201", "600000000202"]
    first, second = out["candidates"]
    assert first["title"] == "合成 收纳盒 A"
    assert first["price"]["amount"] == "17.79" and first["price"]["currency"] == "CNY"
    assert first["image_url"] == "https://img.alicdn.com/imgextra/i1/synthetic/201.png"  # main image, not badge
    assert first["shop"] == {"name": "合成家居店"}
    assert second["url"] == "https://detail.tmall.com/item.htm?id=600000000202"


async def test_hidden_or_covered_login_frames_do_not_block_results(provider):
    out = await provider.search("合成卡片", 10)
    assert out["status"] == "ok" and out["count"] == 2


async def test_baxia_login_dialog_is_login_not_challenge(provider):
    assert await status(provider.search("登录弹窗", 5)) == ("login_required", "login_prompt")
    assert (await status(provider.detail("600000000301")))[0] == "login_required"


async def test_real_challenges_stay_challenges(provider):
    assert await status(provider.search("验证弹窗", 5)) == ("challenge", "challenge_detected")
    assert await status(provider.search("登录加滑块", 5)) == ("challenge", "challenge_detected")


async def test_login_and_loading_only_is_not_a_false_zero(provider):
    assert await status(provider.search("只有加载中", 5)) == ("login_required", "login_suspected")


async def test_hidden_login_frame_without_cards_is_unknown(provider):
    assert await status(provider.search("隐藏登录框", 5)) == ("unknown", "no_candidates_no_empty_marker")


async def test_no_real_domain_contacted(provider):
    # Login/punish frames were requested by the pages but aborted locally; only served hosts responded.
    assert ("login.taobao.com", "aborted") in ROUTED
    assert all(outcome == "aborted" for host, outcome in ROUTED if host not in SERVED)
    assert RESPONDED <= SERVED


async def test_login_frame_with_captcha_in_query_is_login(provider):
    assert await status(provider.search("登录框含验证字样", 5)) == ("login_required", "login_prompt")


async def test_blocking_login_modal_over_product_refuses_detail(provider):
    assert await status(provider.detail("600000000302")) == ("login_required", "login_modal_blocks_product")
    assert (await status(provider.screenshot("600000000302")))[0] == "login_required"


async def test_delisting_phrase_in_review_or_description_is_not_unavailable(provider):
    out = await provider.detail("600000000303")
    assert out["status"] == "ok" and out["verified"] is True


async def test_screenshot_hides_unlabelled_account_text_inside_crop(provider):
    async with provider.session.page() as page:
        await page.goto("https://item.taobao.com/item.htm?id=600000000304", wait_until="domcontentloaded")
        probe = await page.evaluate(PROBE_JS, "shot")
        assert probe["rect"]["has_image"] is True
        leaks = await page.evaluate("""() => {
          const out = [];
          const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
          for (let n = walk.nextNode(); n; n = walk.nextNode()) {
            if (!/synthetic_(account|buyer)/.test(n.nodeValue)) continue;
            let hidden = false;
            for (let e = n.parentElement; e; e = e.parentElement) {
              const cs = getComputedStyle(e);
              if (cs.opacity === '0' || cs.display === 'none') hidden = true;
            }
            if (!hidden) out.push(n.nodeValue.trim());
          }
          return out;
        }""")
        assert leaks == []
    out = await provider.screenshot("600000000304")
    assert out[1]["verified"] is True
