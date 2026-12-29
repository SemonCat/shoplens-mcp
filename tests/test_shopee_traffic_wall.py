"""Shopee's traffic wall (https://shopee.tw/verify/traffic/error): classified, never a result.

A guest's search was sent there; the page said "看起來您尚未登入。請登入以繼續". Exactly
that URL may load so it can be told apart: login sentence -> login_required, anything
else -> challenge. Every other /verify/ path is still refused before any read.
Offline unit tests; the browser tests are in test_shopee_traffic_wall_browser.py.
"""

import asyncio

import pytest

import shopee_pages as sp
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.shopee import (
    ShopeeProvider,
    ShopeeRef,
    categorize_blocked,
    classify_detail,
    classify_search,
    is_allowed_main_url,
    is_traffic_wall,
    is_viewable_main_url,
    parse_final_item_url,
)
from shoplens_mcp.taobao import _Guard

WALL = sp.WALL
REF = ShopeeRef(sp.SHOP, "7890001")


def test_only_the_exact_wall_url_is_viewable():
    assert is_traffic_wall(WALL) and is_viewable_main_url(WALL)
    assert is_viewable_main_url(WALL + "?is_logged_in=false&home_url=x")  # query ignored, never read
    for url in ("https://shopee.tw/verify/traffic", "https://shopee.tw/verify/captcha",
                "https://shopee.tw/verify/traffic/error/", "https://shopee.tw/verify/traffic/errorx",
                "https://shopee.tw/verify/traffic/error/x", "https://shopee.tw/Verify/traffic/error",
                "https://shopee.tw/verify//traffic/error", "http://shopee.tw/verify/traffic/error",
                "https://www.shopee.tw/verify/traffic/error", "https://shopee.sg/verify/traffic/error",
                "https://shopee.tw.evil.example/verify/traffic/error", "https://shopee.tw:443/verify/traffic/error",
                "https://u@shopee.tw/verify/traffic/error", "https://shopee.tw/verify/traffic/error\u200b"):
        assert not is_viewable_main_url(url), url
        assert not is_traffic_wall(url), url
    # Viewable for classification only: never a product, never the search page.
    assert not is_allowed_main_url(WALL) and parse_final_item_url(WALL) is None
    assert categorize_blocked(WALL) == "challenge"  # if refused for any other reason, still a stop


def wall_probe(**flags):
    return {"url": WALL, "traffic_wall": True, **flags}


@pytest.mark.parametrize(("probe", "expected"), [
    (wall_probe(wall_login=True), ("login_required", "traffic_wall_login")),
    (wall_probe(), ("challenge", "traffic_wall")),
    (wall_probe(wall_login=True, challenge_strong=True), ("challenge", "traffic_wall_challenge")),
    ({"url": WALL}, ("challenge", "traffic_wall")),  # URL alone decides it is the wall
    ({"url": "https://shopee.tw/product/123456/7890001", "traffic_wall": True}, ("challenge", "traffic_wall")),
])
def test_wall_is_never_a_result(probe, expected):
    forged = {**probe, "search": {"items": [{"href": "https://shopee.tw/x-i.123456.7890001", "title": "x"}]},
              "detail": {"title": "x", "price_text": "$1", "canonical": REF.url}}
    for fn in (lambda q: classify_search(q, 5), lambda q: classify_detail(q, REF)):
        for q in (probe, forged):
            with pytest.raises(ShopLensError) as exc:
                fn(q)
            assert (exc.value.status, exc.value.reason) == expected


def test_wall_readiness_waits_for_an_unexplained_wall():
    ready = ShopeeProvider._search_ready(5)
    assert ready(wall_probe(wall_login=True), None) is True
    assert ready(wall_probe(challenge_strong=True), None) is True
    assert ready(wall_probe(), wall_probe()) is False  # waits for the settle deadline
    assert ShopeeProvider._detail_ready(wall_probe(), None) is False
    assert ShopeeProvider._detail_ready(wall_probe(wall_login=True), None) is True


class _Req:
    def __init__(self, url, redirected=True):
        self.url = url
        self.redirected_from = object() if redirected else None
        self.frame = type("F", (), {"parent_frame": None})()

    def is_navigation_request(self):
        return True


class _Resp:
    def __init__(self, location):
        self.status, self.url, self.headers = 302, "https://shopee.tw/search?keyword=x", {"location": location}
        self.request = _Req(self.url, redirected=False)


class _Page:
    url = "about:blank"
    closed = False

    async def close(self):
        self.closed = True


async def test_guard_lets_an_http_redirect_reach_only_the_exact_wall():
    for target, refused in ((WALL, False), (WALL + "?x=1", False), ("/verify/traffic/error", False),
                            ("https://shopee.tw/verify/traffic", True), ("https://shopee.tw/verify/captcha", True),
                            ("https://shopee.tw/verify/traffic/error/", True)):
        page = _Page()
        guard = _Guard(page, is_viewable_main_url, categorize_blocked)
        guard._on_response(_Resp(target))
        guard._on_request(_Req(target if target.startswith("https") else "https://shopee.tw" + target))
        await asyncio.sleep(0)
        assert page.closed is refused, target
        assert guard.blocked == (["challenge", "challenge"] if refused else []), target


class VerifyStub(ShopeeProvider):
    async def _search(self, query, limit):
        classify_search(wall_probe(wall_login=True), limit)


async def test_guest_wall_makes_verification_login_required():
    out = await VerifyStub(BrowserSession(Settings(), platform="shopee"))._verify_login()
    assert (out["live_status"], out["logged_in"], out["failed_step"], out["search_status"]) == (
        "login_required", False, "search", "login_required")
