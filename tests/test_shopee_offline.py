"""Shopee Taiwan: strict inputs, classification, verdicts and per-platform isolation. No browser, no network."""

import os
import subprocess
import sys

import pytest

from shoplens_mcp import cli, config, resident, server
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, filter_state, save_state, state_path
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.shopee import (
    ShopeeProvider,
    ShopeeRef,
    categorize_blocked,
    classify_detail,
    classify_search,
    clean_image_url,
    is_allowed_main_url,
    is_login_nav_allowed,
    parse_final_item_url,
    parse_item,
    parse_price,
    screenshot_meta,
    search_url,
    shopee_app_url,
)
from shoplens_mcp.taobao import TaobaoProvider

REF = ShopeeRef("123456", "7890001")
CANON = "https://shopee.tw/product/123456/7890001"


# ------------------------------------------------------------------ URLs


@pytest.mark.parametrize("url", [
    "https://shopee.tw/product/123456/7890001",
    "https://shopee.tw/product/123456/7890001?sp_atk=x&xptdk=y#frag",
    "https://shopee.tw/合成保溫瓶-i.123456.7890001",
    "https://shopee.tw/%E5%90%88%E6%88%90-i.123456.7890001?sp_atk=abc",
    "https://shopee.tw/-i.123456.7890001",
    "  https://shopee.tw/x-i.123456.7890001  ",
])
def test_accepted_inputs_are_rebuilt_from_both_ids(url):
    ref = parse_item(url)
    assert (ref.shop_id, ref.item_id) == ("123456", "7890001")
    assert ref.url == ref.app_url == CANON


@pytest.mark.parametrize("url", [
    "7890001", "123456.7890001", "123456/7890001",
    "http://shopee.tw/product/123456/7890001",
    "https://www.shopee.tw/product/123456/7890001",
    "https://shopee.sg/product/123456/7890001",
    "https://shopee.com.my/x-i.123456.7890001",
    "https://shopee.tw.evil.example/product/123456/7890001",
    "https://evil.example/shopee.tw/product/123456/7890001",
    "https://user@shopee.tw/product/123456/7890001",
    "https://shopee.tw:443/product/123456/7890001",
    "https://shopee.tw./product/123456/7890001",
    "https://shopee.tw/product/123456/7890001/",
    "https://shopee.tw/product/123456",
    "https://shopee.tw/product/0123456/7890001",
    "https://shopee.tw/product/12/7890001",
    "https://shopee.tw/a/b-i.123456.7890001",
    "https://shopee.tw/x-i.123456.7890001\u202e",
    "https://shopee.tw/x-i.123456.7890001.5",
    "https://s.shopee.tw/AbCdEf",
    "https://shopee.tw/universal-link/product/123456/7890001",
    "https://shopee.tw/search?keyword=x",
    "shopeetw://product/123456/7890001",
    "javascript:alert(1)",
    "file:///etc/passwd",
    "https://shopee.tw/product/123456/7890001\\x",
    "https://shopee.tw/product/123456/789 0001",
    "",
])
def test_refused_inputs(url):
    with pytest.raises(ShopLensError) as exc:
        parse_item(url)
    assert exc.value.status == "invalid_input"


def test_non_string_input_is_refused():
    with pytest.raises(ShopLensError):
        parse_item(7890001)


def test_app_url_is_https_and_built_from_validated_ids_only():
    assert shopee_app_url("123456", "7890001") == CANON
    for bad in (("123456", "78/90"), ("1", "7890001"), (123456, "7890001"), ("123456", "7890001?x=1")):
        with pytest.raises(ValueError):
            shopee_app_url(*bad)


def test_main_frame_allowlist_and_categories():
    assert is_allowed_main_url("https://shopee.tw/search?keyword=%E6%B8%AC")
    assert is_allowed_main_url("https://shopee.tw/x-i.123456.7890001?sp_atk=1")
    assert is_allowed_main_url("about:blank")
    for url in ("https://shopee.tw/", "https://shopee.tw/buyer/login", "http://shopee.tw/search?keyword=x",
                "https://shopee.sg/search?keyword=x", "https://evil.example/"):
        assert not is_allowed_main_url(url)
    assert categorize_blocked("https://shopee.tw/buyer/login?next=x") == "login"
    assert categorize_blocked("https://accounts.shopee.tw/x") == "login"
    assert categorize_blocked("https://shopee.tw/verify/traffic") == "challenge"
    assert categorize_blocked("https://shopee.tw/verify/captcha?x=1") == "challenge"
    assert categorize_blocked("https://shopee.tw/404") == "unavailable"
    assert categorize_blocked("https://shopee.tw/") == "offsite"
    assert categorize_blocked("https://evil.example/buyer/login") == "offsite"


def test_login_tab_allowlist_is_shopee_tw_only():
    assert is_login_nav_allowed("https://shopee.tw/buyer/login")
    assert is_login_nav_allowed("https://accounts.shopee.tw/x")
    for url in ("http://shopee.tw/buyer/login", "https://www.facebook.com/login", "https://accounts.google.com/",
                "https://shopee.sg/buyer/login", "https://login.taobao.com/", "https://shopee.tw.evil.example/"):
        assert not is_login_nav_allowed(url)


def test_search_url_encodes_query():
    assert search_url("保溫瓶 &x=1") == "https://shopee.tw/search?keyword=%E4%BF%9D%E6%BA%AB%E7%93%B6%20%26x%3D1"


# ------------------------------------------------------------- prices, images


@pytest.mark.parametrize(("text", "lo", "hi"), [
    ("$1,299", "1299.00", None),
    ("NT$88", "88.00", None),
    ("$199 - $399", "199.00", "399.00"),
    ("$ 199 ~ 399", "199.00", "399.00"),
    ("$250-$250", "250.00", None),
])
def test_twd_prices(text, lo, hi):
    out = parse_price(text)
    assert (out["amount"], out["amount_max"], out["currency"]) == (lo, hi, "TWD")


@pytest.mark.parametrize("text", ["US$12", "S$5", "¥39.9", "RM20", "1,299", "$0", "$399 - $199", "", None])
def test_non_twd_or_bad_prices_are_none(text):
    assert parse_price(text) is None


def test_images_only_from_shopee_cdns_without_query():
    assert clean_image_url("https://down-tw.img.susercontent.com/file/tw-11134207-abc123?x=track") == \
        "https://down-tw.img.susercontent.com/file/tw-11134207-abc123"
    assert clean_image_url("//cf.shopee.tw/file/abcdef123") == "https://cf.shopee.tw/file/abcdef123"
    for bad in ("https://evil.example/file/abcdef", "http://cf.shopee.tw/file/abcdef123",
                "https://img.susercontent.com.evil.example/file/abcdef", "data:image/png;base64,AAAA",
                "https://down-tw.img.susercontent.com/other/abcdef"):
        assert clean_image_url(bad) is None


# ------------------------------------------------------------ classification


def detail_probe(url=CANON, **over):
    detail = {"title": "合成 保溫瓶", "price_text": "$1,299", "image": "https://cf.shopee.tw/file/abcdef123",
              "shop": "合成賣場", "canonical": url, "og_url": "", "ld_url": url,
              "variants": [{"name": "顏色", "values": [{"label": "藍", "disabled": False},
                                                     {"label": "白", "disabled": True}]},
                           {"name": "", "values": [{"label": "無名群組"}]}],
              "rating_score": "4.8", "rating_count_text": "1.2萬", "sold_text": "3萬"}
    probe = {"url": url, "detail": detail, "header_signed_in": True}
    for k, v in over.items():
        if k in detail:
            detail[k] = v
        else:
            probe[k] = v
    return probe


def test_verified_detail_keeps_both_ids():
    out = classify_detail(detail_probe("https://shopee.tw/合成-i.123456.7890001?sp_atk=1"), REF)
    assert (out["platform"], out["shop_id"], out["item_id"]) == ("shopee", "123456", "7890001")
    assert out["canonical_url"] == out["app_url"] == CANON
    assert out["price"]["currency"] == "TWD" and out["price"]["amount"] == "1299.00"
    assert out["rating"] == {"score": "4.8", "count_text": "1.2萬", "sold_text": "3萬"}
    assert out["variants"] == [{"name": "顏色", "values": [{"label": "藍", "disabled": False},
                                                         {"label": "白", "disabled": True}]}]
    assert out["verification"]["ld_json_url"] == "match" and out["verification"]["account_header"] == "signed_in"
    meta = screenshot_meta(out, 500, 400)
    assert (meta["shop_id"], meta["item_id"], meta["platform"]) == ("123456", "7890001", "shopee")


@pytest.mark.parametrize(("probe", "status", "reason"), [
    (detail_probe("https://shopee.tw/product/999999/7890001"), "unknown", "final_item_id_mismatch"),
    (detail_probe("https://shopee.tw/product/123456/7890009"), "unknown", "final_item_id_mismatch"),
    (detail_probe("https://shopee.tw/"), "unknown", "final_url_not_product"),
    (detail_probe(canonical="https://shopee.tw/product/999999/7890001"), "unknown", "page_names_other_item"),
    (detail_probe(ld_url="https://shopee.tw/x-i.123456.1111111"), "unknown", "page_names_other_item"),
    (detail_probe(title=""), "unknown", "product_content_not_found"),
    (detail_probe(title="", unavailable=True), "unavailable", "unavailable_marker"),
    (detail_probe(unavailable=True), "unavailable", "unavailable_marker"),
    (detail_probe(title="", login_overlay=True), "login_required", "login_prompt"),
    (detail_probe(login_overlay=True, login_blocking=True), "login_required", "login_modal_blocks_product"),
    (detail_probe(challenge_strong=True), "challenge", "challenge_detected"),
    (detail_probe(price_text="", image=""), "unknown", "product_content_not_found"),
])
def test_detail_failures(probe, status, reason):
    with pytest.raises(ShopLensError) as exc:
        classify_detail(probe, REF)
    assert (exc.value.status, exc.value.reason) == (status, reason)


def test_bad_rating_values_are_dropped():
    out = classify_detail(detail_probe(rating_score="9.9", rating_count_text="很多", sold_text="<b>"), REF)
    assert out["rating"] is None


def test_search_candidates_are_normalized_and_deduplicated():
    items = [
        {"href": "https://shopee.tw/合成-i.123456.7890001?sp_atk=x", "title": "A", "price_text": "$1,299",
         "image": "https://cf.shopee.tw/file/abcdef123?x=1", "sold_text": "1,234"},
        {"href": "https://shopee.tw/product/123456/7890001", "title": "dup"},
        {"href": "https://shopee.tw/product/654321/7890001", "title": "same item id, other shop"},
        {"href": "https://shopee.sg/x-i.123456.7890002", "title": "other country"},
        {"href": "https://shopee.tw/x-i.123456.7890003", "title": ""},
    ]
    out = classify_search({"search": {"items": items}}, 10)
    assert [(c["shop_id"], c["item_id"]) for c in out["candidates"]] == [("123456", "7890001"), ("654321", "7890001")]
    first = out["candidates"][0]
    assert first["url"] == first["app_url"] == CANON and first["verified"] is False
    assert first["image_url"] == "https://cf.shopee.tw/file/abcdef123" and first["sold_text"] == "1,234"


def test_search_statuses():
    assert classify_search({"search": {"items": []}, "empty": True}, 5)["status"] == "empty"
    for probe, status in (({"challenge_strong": True}, "challenge"), ({"login_overlay": True}, "login_required"),
                          ({"login_text": True}, "login_required"), ({}, "unknown"),
                          ({"empty": True, "loading": True}, "unknown")):
        with pytest.raises(ShopLensError) as exc:
            classify_search({"search": {"items": []}, **probe}, 5)
        assert exc.value.status == status


# ------------------------------------------------- strict login verification


class Stub(ShopeeProvider):
    def __init__(self, header="signed_in", notices=(), detail_error=None):
        super().__init__(BrowserSession(Settings(), platform="shopee"))
        self.header, self.notices, self.detail_error = header, list(notices), detail_error
        self.detail_refs = []

    async def _search(self, query, limit):
        assert query == "手機殼"
        items = [{"href": f"https://shopee.tw/x-i.123456.{i}?sp_atk=1", "title": f"合成 {i}"} for i in
                 ("7890001", "7890002")]
        return classify_search({"search": {"items": items}}, limit)

    async def _detail(self, ref):
        self.detail_refs.append((ref.shop_id, ref.item_id))
        if self.detail_error:
            raise self.detail_error
        flags = {"header_signed_in": self.header == "signed_in", "header_signed_out": self.header == "signed_out"}
        if self.notices:
            flags["login_overlay"] = True
        return classify_detail(detail_probe(ref.url, **flags), ref)


async def test_signed_in_header_on_verified_detail_is_logged_in():
    p = Stub()
    out = await p._verify_login()
    assert (out["live_status"], out["logged_in"], out["verified_live"]) == ("ok", True, True)
    assert p.detail_refs == [("123456", "7890001")] and out["probe_host"] == "shopee.tw"


@pytest.mark.parametrize(("stub", "live", "logged_in"), [
    (lambda: Stub(header="signed_out"), "login_required", False),  # public page readable while signed out
    (lambda: Stub(header="unknown"), "unknown", None),  # no account signal: never logged_in
    (lambda: Stub(notices=["login_prompt_visible"]), "login_required", False),
    (lambda: Stub(detail_error=ShopLensError("login_required", "redirect_login")), "login_required", False),
    (lambda: Stub(detail_error=ShopLensError("unavailable", "unavailable_marker")), "unknown", None),
])
async def test_public_or_unclear_pages_never_confirm_login(stub, live, logged_in):
    out = await stub()._verify_login()
    assert (out["live_status"], out["logged_in"], out["failed_step"]) == (live, logged_in, "detail")


async def test_check_login_offline_reads_only_the_shopee_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("SHOPLENS_SHOPEE_TW_STATE", raising=False)
    monkeypatch.delenv("SHOPLENS_TAOBAO_STATE", raising=False)
    save_state(state_path(), {"cookies": [{"name": "cookie2", "value": "x", "domain": ".taobao.com"}]})
    p = ShopeeProvider(BrowserSession(Settings(), platform="shopee"))
    out = await p.check_login()
    assert out["state"] == "missing" and "--platform shopee" in out["message"]
    cookies = [{"name": "SPC_EC", "value": "-", "domain": ".shopee.tw"},
               {"name": "SPC_F", "value": "anon", "domain": ".shopee.tw"}]
    save_state(state_path("shopee"), {"cookies": cookies}, config.state_domains("shopee"))
    assert (await p.check_login())["session_cookies"] == "absent"
    cookies[0]["value"] = "synthetic"
    save_state(state_path("shopee"), {"cookies": cookies}, config.state_domains("shopee"))
    out = await p.check_login()
    assert out["session_cookies"] == "present" and out["logged_in"] is None  # a file is never proof


# --------------------------------------------------------------- isolation


def test_state_files_and_cookie_domains_are_separate(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("SHOPLENS_SHOPEE_TW_STATE", raising=False)
    monkeypatch.delenv("SHOPLENS_TAOBAO_STATE", raising=False)
    assert state_path() == tmp_path / "shoplens-mcp" / "taobao-storage-state.json"  # unchanged default
    assert state_path("shopee") == tmp_path / "shoplens-mcp" / "shopee-tw-storage-state.json"
    mixed = {"cookies": [{"name": "a", "value": "1", "domain": ".shopee.tw"},
                         {"name": "b", "value": "1", "domain": ".taobao.com"},
                         {"name": "c", "value": "1", "domain": "shopee.tw.evil.example"},
                         {"name": "d", "value": "1", "domain": ".shopee.sg"}],
             "origins": [{"origin": "https://shopee.tw", "localStorage": []},
                         {"origin": "https://www.taobao.com", "localStorage": []}]}
    shopee = filter_state(mixed, config.state_domains("shopee"))
    assert [c["name"] for c in shopee["cookies"]] == ["a"] and len(shopee["origins"]) == 1
    assert [c["name"] for c in filter_state(mixed)["cookies"]] == ["b"]  # Taobao default unchanged


def test_shopee_state_path_may_not_share_another_platforms_file(tmp_path, monkeypatch):
    shared = tmp_path / "one.json"
    monkeypatch.setenv("SHOPLENS_TAOBAO_STATE", str(shared))
    monkeypatch.setenv("SHOPLENS_SHOPEE_TW_STATE", str(shared))
    with pytest.raises(ShopLensError) as exc:
        state_path("shopee")
    assert exc.value.reason == "state_path_shared"
    assert state_path() == shared  # Taobao behaviour is untouched


def test_unknown_platform_is_refused():
    with pytest.raises(ValueError):
        BrowserSession(Settings(), platform="lazada")
    with pytest.raises(ValueError):
        resident.resident_paths("lazada")


def test_resident_directories_are_separate(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    tb, sp = resident.resident_paths(), resident.resident_paths("shopee")
    assert tb.root == tmp_path / "shoplens-mcp" / "resident"  # unchanged default
    assert sp.root == tmp_path / "shoplens-mcp" / "resident-shopee"
    assert {tb.profile, tb.lock, tb.socket, tb.control, tb.log}.isdisjoint(
        {sp.profile, sp.lock, sp.socket, sp.control, sp.log})
    for p in (tb, sp):
        resident.ensure_private_dir(p.root)
    fd1 = resident.acquire_singleton(tb.lock)
    try:
        fd2 = resident.acquire_singleton(sp.lock)  # one daemon per platform, both may run
        os.close(fd2)
    finally:
        os.close(fd1)


def test_resident_daemon_builds_a_shopee_session_and_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon = resident.ResidentDaemon(platform="shopee")
    assert isinstance(daemon.provider, ShopeeProvider) and daemon.session.platform == "shopee"
    assert daemon.session.login_url == "https://shopee.tw/buyer/login"
    assert daemon.session.profile_dir == tmp_path / "shoplens-mcp" / "resident-shopee" / "profile"
    assert type(resident.ResidentDaemon().provider) is TaobaoProvider


def test_interactive_session_uses_the_platforms_login_route():
    s = InteractiveSession(Settings(), platform="shopee")
    assert s.login_url == "https://shopee.tw/buyer/login"
    assert s._login_nav_allowed("https://shopee.tw/x") and not s._login_nav_allowed("https://login.taobao.com/")
    t = InteractiveSession(Settings())
    assert t.login_url.startswith("https://login.taobao.com/") and t._login_nav_allowed("https://login.taobao.com/")
    for sess in (s, t):  # WebAuthn and saved passwords stay off for both platforms
        prefs = sess._launch_overrides["firefox_user_prefs"]
        assert prefs["security.webauth.webauthn"] is False and prefs["signon.rememberSignons"] is False


def test_resident_start_passes_the_platform_to_its_child(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    seen = []
    real = subprocess.Popen

    def fake(argv, **kw):
        seen.append(argv)
        return real([sys.executable, "-c", "pass"], **kw)

    monkeypatch.setattr(resident.subprocess, "Popen", fake)
    assert resident.start_daemon(timeout=5, platform="shopee") == 1  # the child never became ready
    assert seen[0][-2:] == ["--platform", "shopee"]
    assert (tmp_path / "shoplens-mcp" / "resident-shopee" / "log").exists()
    assert not (tmp_path / "shoplens-mcp" / "resident").exists()


@pytest.mark.parametrize(("argv", "platform"), [
    (["check-login"], "taobao"),
    (["--platform", "shopee", "check-login"], "shopee"),
    (["check-login", "--platform", "shopee"], "shopee"),
])
def test_cli_platform_selection(argv, platform, monkeypatch):
    got = []

    async def fake(verify, plat):
        got.append(plat)
        return 0

    monkeypatch.setattr(cli, "_check_login", fake)
    assert cli.main(argv) == 0 and got == [platform]


def test_cli_resident_commands_pass_platform(monkeypatch):
    got = []
    monkeypatch.setattr(resident, "status_daemon", lambda verify, plat: got.append(("status", plat)) or 0)
    monkeypatch.setattr(resident, "stop_daemon", lambda platform: got.append(("stop", platform)) or 0)
    cli.main(["resident", "status", "--platform", "shopee"])
    cli.main(["--platform", "shopee", "resident", "stop"])
    cli.main(["resident", "stop"])
    assert got == [("status", "shopee"), ("stop", "shopee"), ("stop", "taobao")]


# ------------------------------------------------------------------ server


@pytest.fixture
def restore_server():
    saved = (server._provider, server._interactive, server._resident, server._platform,
             server.mcp._mcp_server.instructions)
    yield
    server.configure_platform("taobao")
    (server._provider, server._interactive, server._resident, server._platform,
     server.mcp._mcp_server.instructions) = saved
    server.mcp._tool_manager._tools.pop("start_login", None)


def test_server_platform_switch_is_complete_and_reversible(restore_server):
    tools = server.mcp._tool_manager
    before = {n: (tools.get_tool(n).description, tools.get_tool(n).annotations.title) for n in server.SHOPEE_TOOL_TEXT}
    item_before = tools.get_tool("get_product_detail").parameters["properties"]["item"]["description"]
    server._provider = None
    server.configure_platform("shopee")
    assert "蝦皮台灣" in server.mcp._mcp_server.instructions and "taobao://" not in server.mcp._mcp_server.instructions
    assert all("蝦皮" in tools.get_tool(n).description for n in server.SHOPEE_TOOL_TEXT)
    assert "shopee.tw" in tools.get_tool("take_screenshot").parameters["properties"]["item"]["description"]
    assert tools.get_tool("check_login").annotations.readOnlyHint is True
    assert isinstance(server.provider(), ShopeeProvider) and server.provider().session.platform == "shopee"
    err = server._err(ShopLensError("invalid_input", "item_not_allowlisted"))
    assert "shopee.tw" in err.structuredContent["message"]
    server._provider = None
    server.configure_platform("taobao")
    assert {n: (tools.get_tool(n).description, tools.get_tool(n).annotations.title)
            for n in server.SHOPEE_TOOL_TEXT} == before
    assert tools.get_tool("get_product_detail").parameters["properties"]["item"]["description"] == item_before
    assert server.mcp._mcp_server.instructions == server.INSTRUCTIONS
    assert "淘寶" in server._err(ShopLensError("invalid_input", "x")).structuredContent["message"]


def test_resident_configuration_follows_the_provider_platform(restore_server):
    server.configure_resident(ShopeeProvider(BrowserSession(Settings(), platform="shopee")))
    text = server.mcp._mcp_server.instructions
    assert text.startswith(server.SHOPEE_INSTRUCTIONS) and server.RESIDENT_INSTRUCTIONS in text
    assert server.mcp._tool_manager.get_tool("start_login") is not None
