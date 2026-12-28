"""Strict online login check: search -> exact HTTPS candidate -> verified detail with the same ID."""

import pytest

from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, save_state
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.taobao import TaobaoProvider, classify_detail, classify_search

TAOBAO = "https://item.taobao.com/item.htm?id=600000000001"
TMALL = "https://detail.tmall.com/item.htm?id=600000000002"


def search_result(*hrefs):
    items = [{"href": h + "&spm=x", "title": f"合成商品 {i}"} for i, h in enumerate(hrefs)]
    return classify_search({"search": {"items": items}}, 5)


def detail_result(ref, price="¥9.90", item_id=None):
    url = ref.url if item_id is None else ref.url.replace(ref.item_id, item_id)
    probe = {"url": url, "detail": {"title": "合成商品", "price_text": price, "image": "", "shop": "合成店",
                                   "canonical": url, "og_url": ""}}
    return classify_detail(probe, ref)


class Stub(TaobaoProvider):
    def __init__(self, session=None, search=None, details=None):
        super().__init__(session or BrowserSession(Settings()))
        self.search_outcome = search if search is not None else search_result(TAOBAO, TMALL)
        self.details = details or {}
        self.detail_urls = []

    async def _search(self, query, limit):
        if isinstance(self.search_outcome, ShopLensError):
            raise self.search_outcome
        return self.search_outcome

    async def _detail(self, ref):
        self.detail_urls.append(ref.url)
        outcome = self.details.get(ref.item_id, "ok")
        if isinstance(outcome, ShopLensError):
            raise outcome
        if outcome == "no_price":
            return detail_result(ref, price="价格待定")
        return detail_result(ref)


async def test_search_and_matching_detail_is_logged_in():
    p = Stub()
    out = await p._verify_login()
    assert (out["live_status"], out["logged_in"], out["failed_step"]) == ("ok", True, None)
    assert (out["search_status"], out["detail_status"], out["detail_has_price"]) == ("ok", "ok", True)
    assert p.detail_urls == [TAOBAO]


async def test_tmall_candidate_is_opened_by_its_exact_https_url():
    p = Stub(search=search_result(TMALL, TAOBAO), details={"600000000002": "no_price"})
    out = await p._verify_login()
    assert p.detail_urls == [TMALL] and out["probe_host"] == "detail.tmall.com"
    # A missing price does not prevent proving the ID, and is reported, not hidden.
    assert out["live_status"] == "ok" and out["detail_has_price"] is False


async def test_search_ok_but_detail_login_wall_is_login_required():
    """The observed failure: search cards load while product pages redirect to login."""
    p = Stub(details={"600000000001": ShopLensError("login_required", "redirect_login")})
    out = await p._verify_login()
    assert (out["live_status"], out["logged_in"], out["failed_step"]) == ("login_required", False, "detail")
    assert (out["search_status"], out["detail_status"]) == ("ok", "login_required")
    assert "詳情頁要求登入" in out["message"]


@pytest.mark.parametrize(
    ("search", "live", "step", "search_status"),
    [
        (ShopLensError("login_required", "login_prompt"), "login_required", "search", "login_required"),
        (ShopLensError("challenge", "challenge_detected"), "challenge", "search", "challenge"),
        (ShopLensError("timeout", "call_timeout"), "unknown", "search", "timeout"),
        (ShopLensError("unknown", "no_candidates_no_empty_marker"), "unknown", "search", "unknown"),
    ],
)
async def test_search_failures_are_distinct(search, live, step, search_status):
    out = await Stub(search=search)._verify_login()
    assert (out["live_status"], out["failed_step"], out["search_status"], out["detail_status"]) == (
        live, step, search_status, None)
    assert out["logged_in"] is (False if live == "login_required" else None)


async def test_empty_search_is_not_proof():
    empty = classify_search({"empty": True, "search": {"items": []}}, 5)
    out = await Stub(search=empty)._verify_login()
    assert (out["live_status"], out["logged_in"], out["failed_step"], out["search_status"]) == (
        "unknown", None, "search", "empty")


async def test_detail_challenge_is_challenge():
    out = await Stub(details={"600000000001": ShopLensError("challenge", "challenge_detected")})._verify_login()
    assert (out["live_status"], out["failed_step"], out["detail_status"]) == ("challenge", "detail", "challenge")


async def test_unreadable_first_product_tries_one_more_then_gives_up():
    p = Stub(details={"600000000001": ShopLensError("unavailable", "unavailable_marker")})
    assert (await p._verify_login())["live_status"] == "ok" and p.detail_urls == [TAOBAO, TMALL]
    p = Stub(details={"600000000001": ShopLensError("unknown", "x"), "600000000002": ShopLensError("timeout", "y")})
    out = await p._verify_login()
    assert (out["live_status"], out["failed_step"], out["detail_status"], out["logged_in"]) == (
        "unknown", "detail", "timeout", None)


async def test_detail_with_another_item_id_is_never_success():
    class WrongId(Stub):
        async def _detail(self, ref):
            out = detail_result(ref)
            return {**out, "item_id": "600000000999"}

    out = await WrongId()._verify_login()
    assert out["live_status"] == "unknown" and out["logged_in"] is None


async def test_session_level_errors_are_raised_not_verdicts():
    with pytest.raises(ShopLensError) as exc:
        await Stub(search=ShopLensError("session_lost", "browser_disconnected"))._verify_login()
    assert exc.value.status == "session_lost"


async def test_ordinary_check_login_verify_uses_the_strict_check(tmp_path):
    state = tmp_path / "s.json"
    save_state(state, {"cookies": [{"name": "unb", "value": "v", "domain": ".taobao.com", "expires": -1}]})
    p = Stub(BrowserSession(Settings(), state_file=state),
             details={"600000000001": ShopLensError("login_required", "redirect_login")})
    out = await p.check_login(verify=True)
    assert (out["logged_in"], out["live_status"], out["failed_step"], out["verified_live"]) == (
        False, "login_required", "detail", True)
    assert "v" not in [str(v) for v in out.values()]


async def test_interactive_handback_reports_the_failed_step():
    session = InteractiveSession(Settings(call_timeout_s=5))
    from test_interactive_session import install_fake_launch, logged_in

    install_fake_launch(session)
    Stub(session, details={"600000000001": ShopLensError("login_required", "redirect_login")})
    status = await logged_in(session)
    assert (status["auth"], status["reason"]) == ("login_required", "verify_detail_login_required")
    assert status["verification"]["search_status"] == "ok"
    assert status["verification"]["detail_status"] == "login_required"
    await session.close()
