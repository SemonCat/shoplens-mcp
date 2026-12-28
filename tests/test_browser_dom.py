"""Real Camoucat browser against synthetic pages served by request interception.

Fully offline: every request is answered from tests/pages.py or aborted; nothing
reaches a network. Skipped unless a local Camoucat binary is available (set
SHOPLENS_BROWSER_PATH, or have camoucat's pinned build installed).
"""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio

import pages
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, resolve_browser_executable
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.taobao import TaobaoProvider

try:
    EXE = resolve_browser_executable()
except ShopLensError:
    EXE = None

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(EXE is None, reason="no local Camoucat binary"),
    pytest.mark.asyncio(loop_scope="module"),
]

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)
SEEN_HOSTS: set[str] = set()


def _html(body: str):
    return {"status": 200, "content_type": "text/html; charset=utf-8", "body": body}


def _redirect(location: str):
    return {"status": 302, "headers": {"location": location}, "body": ""}


def respond(url: str):
    parts = urlsplit(url)
    host, path = parts.hostname or "", parts.path
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    SEEN_HOSTS.add(host)
    if host.endswith("alicdn.com"):
        return {"status": 200, "content_type": "image/png", "body": PNG}
    if (host, path) == ("item.taobao.com", "/item.htm"):
        item = q.get("id", "")
        table = {
            "600000000001": lambda: _html(pages.modern_detail(item)),
            "600000000002": lambda: _html(pages.js_redirect(f"https://detail.tmall.com/item.htm?id={item}")),
            "600000000003": lambda: _redirect("https://login.taobao.com/member/login.jhtml?redirectURL=x"),
            "600000000004": lambda: _redirect("https://item.taobao.com/_____tmd_____/punish?x5secdata=x"),
            "600000000005": lambda: _html(pages.unavailable_detail()),
            "600000000006": lambda: _html(pages.js_redirect("https://item.taobao.com/item.htm?id=600000000777")),
            "600000000014": lambda: _html(pages.js_redirect("https://login.taobao.com/member/login.jhtml")),
            "600000000015": lambda: _redirect("https://evil.example/landing"),
            "600000000777": lambda: _html(pages.modern_detail("600000000777", title="另一个商品")),
            "600000000007": lambda: _html(pages.reco_only_detail()),
            "600000000008": lambda: _html(pages.challenge_detail()),
            "600000000009": lambda: _html(pages.js_offsite_redirect(item)),
            "600000000011": lambda: _html(pages.modern_detail(item, canonical="https://item.taobao.com/item.htm?id=600000000555")),
            "600000000012": lambda: _html(pages.login_overlay_detail(item)),
        }
        if item == "600000000010":
            return "hang"
        return table.get(item, lambda: None)()
    if (host, path) == ("detail.tmall.com", "/item.htm"):
        return _html(pages.legacy_tmall_detail(q.get("id", "")))
    if (host, path) == ("s.taobao.com", "/search"):
        return {
            "合成测试": lambda: _html(pages.standard_search()),
            "空结果": lambda: _html(pages.empty_search()),
            "无标记": lambda: _html(pages.unmarked_search()),
            "要登录": lambda: _redirect("https://login.taobao.com/member/login.jhtml"),
        }.get(q.get("q", ""), lambda: None)()
    return None


RESPONDED_HOSTS: set[str] = set()

# Every request that escapes interception (e.g. HTTP redirects, which the browser
# follows without consulting routes) goes to a closed local port instead of a network.
DEAD_PROXY = {
    "network.proxy.type": 1,
    "network.proxy.http": "127.0.0.1",
    "network.proxy.http_port": 9,
    "network.proxy.ssl": "127.0.0.1",
    "network.proxy.ssl_port": 9,
    "network.proxy.no_proxies_on": "",
    "network.proxy.allow_hijacking_localhost": True,
    "network.proxy.share_proxy_settings": True,
}


async def offline_routes(context):
    context.on("response", lambda r: RESPONDED_HOSTS.add(urlsplit(r.url).hostname or ""))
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


SETTINGS = Settings(
    headless=True, max_pages=2, call_timeout_s=60, nav_timeout_s=10, settle_s=4, queue_timeout_s=60, idle_close_s=120
)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def provider(tmp_path_factory):
    session = BrowserSession(
        SETTINGS,
        state_file=tmp_path_factory.mktemp("state") / "none.json",
        context_hook=offline_routes,
        executable=EXE,
        launch_overrides={"firefox_user_prefs": DEAD_PROXY},
    )
    yield TaobaoProvider(session)
    await session.close()


async def expect(coro, status, reason=None):
    with pytest.raises(ShopLensError) as exc:
        await coro
    assert exc.value.status == status, exc.value.reason
    if reason:
        assert exc.value.reason == reason


async def test_modern_detail_verified(provider):
    out = await provider.detail("https://item.taobao.com/item.htm?spm=x&id=600000000001")
    assert out["verified"] and out["item_id"] == "600000000001"
    assert out["title"] == "合成测试 保温杯 500ml"  # not the recommended product's title
    assert out["price"]["amount"] == "39.90" and out["price"]["currency"] == "CNY"
    assert out["shop"] == {"name": "合成旗舰店"}
    assert out["image_url"] == "https://img.alicdn.com/imgextra/i1/synthetic/600000000001.png"
    assert out["variants"][0]["name"] == "颜色分类"
    assert {"label": "珍珠白", "disabled": True} in out["variants"][0]["values"]
    assert out["reviews"]["count_text"] == "1200+"
    assert out["verification"]["canonical_link"] == "match"
    assert "synthetic_buyer_nick" not in str(out)


async def test_tmall_redirect_legacy_layout(provider):
    out = await provider.detail("600000000002")
    assert out["canonical_url"] == "https://detail.tmall.com/item.htm?id=600000000002"
    assert out["price"]["amount"] == "199.00" and out["price"]["amount_max"] == "259.00"
    assert out["shop"]["name"] == "合成运动专营店"
    assert out["variants"][0]["values"][1] == {"label": "41", "disabled": True}


@pytest.mark.parametrize(
    ("item", "status", "reason"),
    [
        ("600000000003", "login_required", "redirect_login"),
        ("600000000004", "challenge", "redirect_challenge"),
        ("600000000005", "unavailable", "unavailable_marker"),
        ("600000000006", "unknown", "final_item_id_mismatch"),
        ("600000000007", "unknown", "product_content_not_found"),
        ("600000000008", "challenge", "challenge_detected"),
        ("600000000009", "unknown", "redirect_offsite_blocked"),
        ("600000000011", "unknown", "page_names_other_item"),
        ("600000000013", "load_failed", None),
        ("600000000014", "login_required", "redirect_login"),
        ("600000000015", "unknown", "redirect_offsite_blocked"),
        ("600000000010", "timeout", None),
    ],
)
async def test_detail_failures(provider, item, status, reason):
    await expect(provider.detail(item), status, reason)


async def test_offsite_and_login_hosts_never_loaded(provider):
    for host in ("evil.example", "login.taobao.com"):
        assert host not in SEEN_HOSTS and host not in RESPONDED_HOSTS
    # Only hosts this test serves itself ever produced a response.
    assert {"item.taobao.com", "detail.tmall.com", "s.taobao.com", "img.alicdn.com", "gw.alicdn.com"} >= RESPONDED_HOSTS


async def test_search_candidates(provider):
    out = await provider.search("合成测试", 10)
    ids = [c["item_id"] for c in out["candidates"]]
    assert ids == ["600000000001", "600000000002"]
    first = out["candidates"][0]
    assert first["url"] == "https://item.taobao.com/item.htm?id=600000000001"
    assert first["price"]["amount"] == "39.90" and first["verified"] is False
    assert out["candidates"][1]["url"].startswith("https://detail.tmall.com/")
    assert (await provider.search("合成测试", 1))["count"] == 1


async def test_search_statuses(provider):
    assert (await provider.search("空结果", 5))["status"] == "empty"
    await expect(provider.search("无标记", 5), "unknown", "no_candidates_no_empty_marker")
    await expect(provider.search("要登录", 5), "login_required", "redirect_login")
    await expect(provider.search("", 5), "invalid_input")


async def test_search_then_matching_detail(provider):
    out = await provider.search("合成测试", 5)
    for cand in out["candidates"]:
        detail = await provider.detail(cand["url"])
        assert detail["item_id"] == cand["item_id"] and detail["verified"]


async def test_screenshot_is_product_crop(provider):
    image, meta = await provider.screenshot("600000000001")
    assert image[:2] == b"\xff\xd8" and len(image) > 1000
    assert meta["verified"] and meta["item_id"] == "600000000001"
    assert 50 <= meta["crop"]["width"] <= 1400 and 50 <= meta["crop"]["height"] <= 1800
    assert meta["crop"]["height"] < 1200  # not the full page (the page is >1600px tall)


async def test_screenshot_refuses_unverified_or_overlay(provider):
    await expect(provider.screenshot("600000000012"), "login_required", "login_overlay_blocks_screenshot")
    await expect(provider.screenshot("600000000007"), "unknown")
    await expect(provider.screenshot("600000000003"), "login_required")
    await expect(provider.screenshot("https://evil.example/x"), "invalid_input")


async def test_login_overlay_detail_is_flagged(provider):
    out = await provider.detail("600000000012")
    assert out["notices"] == ["login_prompt_visible"]


async def test_concurrent_calls_and_cleanup(provider):
    calls = [provider.detail("600000000001") for _ in range(4)] + [provider.search("合成测试", 3)]
    calls.append(provider.detail("600000000003"))
    results = await asyncio.gather(*calls, return_exceptions=True)
    assert all(r["status"] == "ok" for r in results[:5])
    assert isinstance(results[5], ShopLensError) and results[5].status == "login_required"
    assert provider.session.context.pages == []


async def test_relaunch_after_browser_close(provider):
    await provider.session.close()
    out = await provider.detail("600000000001")
    assert out["verified"]


async def test_busy_when_queue_full(provider):
    session = provider.session
    saved = session._sem, session.settings
    session._sem = asyncio.Semaphore(0)
    session.settings = Settings(**{**SETTINGS.__dict__, "queue_timeout_s": 1})
    try:
        await expect(provider.detail("600000000001"), "busy")
    finally:
        session._sem, session.settings = saved
