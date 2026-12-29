"""Regressions for the Shopee review findings; offline (no browser, no network).

The smoke contract runs the real CLI with stub providers that return real classifier
payloads; state isolation runs the real check-login and login commands on temp dirs.
"""

import asyncio
import contextlib
import json
import os
import subprocess
import sys

import pytest

from shoplens_mcp import browser as browser_mod
from shoplens_mcp import cli, resident, server, shopee, taobao
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, load_state, save_state, state_domains, state_path
from shoplens_mcp.interactive import InteractiveSession, LoginNavGuard
from shoplens_mcp.shopee import ShopeeProvider

JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")


@pytest.fixture
def state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("SHOPLENS_TAOBAO_STATE", raising=False)
    monkeypatch.delenv("SHOPLENS_SHOPEE_TW_STATE", raising=False)
    return tmp_path


# ------------------------------------------------------------- smoke contract


def shopee_detail_probe(url, shop_override=None):
    return {"url": url, "header_signed_in": True, "detail": {
        "title": "合成 保溫瓶", "price_text": "$1,299", "image": "https://cf.shopee.tw/file/abcdef123",
        "shop": "合成賣場", "canonical": url, "og_url": "", "ld_url": "",
        "variants": [{"name": "顏色", "values": [{"label": "藍"}]}],
        "rating_score": "4.8", "rating_count_text": "1.2萬", "sold_text": "3萬"}}


class ShopeeSmokeStub:
    """Real Shopee parsing and classifiers; only the browser is replaced."""

    final_shop = None  # set to serve the page of another shop (ID mismatch)

    def __init__(self, session):
        self.session = session

    async def search(self, query, limit):
        items = [{"href": "https://shopee.tw/合成-i.123456.7890001?sp_atk=x", "title": "合成 A", "price_text": "$1,299"}]
        return shopee.classify_search({"search": {"items": items}}, taobao.validate_limit(limit))

    def _detail(self, item):
        ref = shopee.parse_item(item)
        shown = shopee.ShopeeRef(self.final_shop or ref.shop_id, ref.item_id)
        return shopee.classify_detail(shopee_detail_probe(shown.url), shown)

    async def detail(self, item):
        return self._detail(item)

    async def screenshot(self, item):
        return JPEG, shopee.screenshot_meta(self._detail(item), 400, 300)


class TaobaoSmokeStub(ShopeeSmokeStub):
    async def search(self, query, limit):
        items = [{"href": "https://item.taobao.com/item.htm?id=600000000001&spm=x", "title": "合成 A"}]
        return taobao.classify_search({"search": {"items": items}}, limit)

    def _detail(self, item):
        ref = taobao.parse_item(item)
        probe = {"url": ref.url, "detail": {"title": "合成", "price_text": "¥9.90", "image": "", "shop": "合成店",
                                            "canonical": ref.url, "og_url": ""}}
        return taobao.classify_detail(probe, ref)

    async def screenshot(self, item):
        return JPEG, taobao.screenshot_meta(self._detail(item), 400, 300)


def run_smoke(monkeypatch, capsys, stub, argv):
    monkeypatch.setattr(server, "provider_class", lambda platform: stub)
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


def test_shopee_smoke_reports_instead_of_crashing(monkeypatch, capsys, state_home):
    code, report = run_smoke(monkeypatch, capsys, ShopeeSmokeStub,
                             ["smoke", "--platform", "shopee", "--query", "保溫瓶", "--limit", "3"])
    assert code == 0 and report["passed"] is True, report
    assert report["platform"] == "shopee" and report["id_match"] is True and report["screenshot_id_match"] is True
    assert report["has_reviews"] is True  # Shopee's "rating" counts; there is no "reviews" key
    assert (report["detail_host"], report["candidate_host"]) == ("shopee.tw", "shopee.tw")
    assert report["has_price"] and report["has_shop"] and report["has_image"] and report["variant_groups"] == 1


def test_shopee_smoke_fails_when_the_shop_id_differs(monkeypatch, capsys, state_home):
    class OtherShop(ShopeeSmokeStub):
        final_shop = "654321"

    code, report = run_smoke(monkeypatch, capsys, OtherShop, ["--platform", "shopee", "smoke", "--query", "x"])
    assert code == 1 and report["passed"] is False and report["id_match"] is False


def test_taobao_smoke_contract_is_unchanged(monkeypatch, capsys, state_home):
    code, report = run_smoke(monkeypatch, capsys, TaobaoSmokeStub, ["smoke", "--query", "保温杯"])
    assert code == 0 and report["passed"] is True and "platform" not in report
    assert report["has_reviews"] is False and report["detail_host"] == "item.taobao.com"


# ------------------------------------------------------- state isolation (CLI)


def test_check_login_cli_reads_only_its_platforms_state(capsys, state_home):
    save_state(state_path(), {"cookies": [{"name": "cookie2", "value": "x", "domain": ".taobao.com"}]})
    assert cli.main(["check-login"]) == 0
    tb = json.loads(capsys.readouterr().out)
    assert tb["state"] == "present" and tb["session_cookies"] == "present" and "platform" not in tb
    assert cli.main(["check-login", "--platform", "shopee"]) == 0
    sp = json.loads(capsys.readouterr().out)
    assert (sp["state"], sp["platform"], sp["logged_in"]) == ("missing", "shopee", False)


class _FakeContext:
    async def storage_state(self):
        return {"cookies": [{"name": "SPC_EC", "value": "s", "domain": ".shopee.tw"},
                            {"name": "cookie2", "value": "t", "domain": ".taobao.com"},
                            {"name": "x", "value": "y", "domain": ".shopee.sg"}],
                "origins": [{"origin": "https://shopee.tw", "localStorage": []},
                            {"origin": "https://www.taobao.com", "localStorage": []}]}


class _FakePage:
    def __init__(self):
        self.context, self.visited, self.closed = _FakeContext(), [], False

    async def goto(self, url, **kw):
        self.visited.append(url)

    def is_closed(self):
        return self.closed


def fake_login_session(monkeypatch, page, created):
    class Session:
        def __init__(self, settings=None, **kw):
            created.append(kw)

        @contextlib.asynccontextmanager
        async def page(self):
            yield page

        async def close(self):
            pass

    monkeypatch.setattr(browser_mod, "BrowserSession", Session)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)


def test_shopee_login_saves_only_shopee_state_with_guards(monkeypatch, state_home):
    page, created = _FakePage(), []
    fake_login_session(monkeypatch, page, created)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert asyncio.run(cli._login("shopee")) == 0
    assert page.visited == ["https://shopee.tw/buyer/login"]
    kw = created[0]
    assert kw["platform"] == "shopee" and kw["state_file"] == state_path("shopee")
    assert kw["launch_overrides"]["main_world_eval"] is True
    assert kw["launch_overrides"]["firefox_user_prefs"]["security.webauth.webauthn"] is False
    assert kw["context_hook"].__self__.__class__ is LoginNavGuard
    saved = load_state(state_path("shopee"), state_domains("shopee"))
    assert [c["name"] for c in saved["cookies"]] == ["SPC_EC"] and len(saved["origins"]) == 1
    assert not state_path().exists()  # the Taobao state file is never touched


def test_shopee_login_refuses_to_save_after_leaving_the_allowlist(monkeypatch, state_home):
    page, created = _FakePage(), []
    fake_login_session(monkeypatch, page, created)

    def human(prompt=""):
        guard = created[0]["context_hook"].__self__
        guard._on_request(_Redirected("https://www.facebook.com/login"))  # an HTTP redirect off the allowlist
        return ""

    monkeypatch.setattr("builtins.input", human)
    assert asyncio.run(cli._login("shopee")) == 1
    assert not state_path("shopee").exists()


def test_taobao_login_wiring_is_unchanged(monkeypatch, state_home):
    page, created = _FakePage(), []
    fake_login_session(monkeypatch, page, created)
    monkeypatch.setattr("builtins.input", lambda prompt="": "q")
    assert asyncio.run(cli._login()) == 1
    assert created[0]["launch_overrides"] == {} and created[0]["context_hook"] is None
    assert page.visited == ["https://login.taobao.com/"]


class _Redirected:
    def __init__(self, url):
        self.url, self.redirected_from = url, object()
        self.frame = type("F", (), {"parent_frame": None, "page": None})()

    def is_navigation_request(self):
        return True


def test_login_nav_guard_flags_redirects_off_the_allowlist_only():
    guard = LoginNavGuard(shopee.is_login_nav_allowed)
    guard._on_request(_Redirected("https://shopee.tw/buyer/login?next=x"))
    assert (guard.blocked, guard.left_allowlist) == (0, False)
    guard._on_request(_Redirected("https://accounts.google.com/"))
    assert (guard.blocked, guard.left_allowlist) == (1, True)


# ------------------------------------------------------------ classification


@pytest.mark.parametrize(("url", "category"), [
    ("https://shopee.tw/shop/14045", "offsite"),
    ("https://shopee.tw/14045", "offsite"),
    ("https://shopee.tw/mall/terror-x", "offsite"),
    ("https://shopee.tw/user/40404", "offsite"),
    ("https://shopee.tw/404", "unavailable"),
    ("https://shopee.tw/a/not-found", "unavailable"),
    ("https://shopee.tw/x/error", "unavailable"),
    ("https://shopee.tw/verify/traffic/error", "challenge"),
])
def test_unavailable_needs_a_whole_path_segment(url, category):
    assert shopee.categorize_blocked(url) == category


class VerifyStub(ShopeeProvider):
    def __init__(self, **flags):
        super().__init__(BrowserSession(Settings(), platform="shopee"))
        self.flags = flags

    async def _search(self, query, limit):
        return shopee.classify_search({"search": {"items": [
            {"href": "https://shopee.tw/x-i.123456.7890001", "title": "合成"}]}}, limit)

    async def _detail(self, ref):
        return shopee.classify_detail({**shopee_detail_probe(ref.url), "header_signed_in": False, **self.flags}, ref)


@pytest.mark.parametrize(("flags", "live", "detail_status", "message"), [
    ({"header_signed_out": True}, "login_required", "public_signed_out", shopee.PUBLIC_SIGNED_OUT_MESSAGE),
    ({}, "unknown", "account_unknown", shopee.ACCOUNT_UNKNOWN_MESSAGE),
    ({"login_overlay": True, "header_signed_out": True}, "login_required", "login_required",
     taobao._VERIFY_MESSAGES[("login_required", "detail")]),
])
async def test_verdict_explains_a_public_signed_out_page(flags, live, detail_status, message):
    out = await VerifyStub(**flags)._verify_login()
    assert (out["live_status"], out["failed_step"], out["detail_status"], out["message"]) == (
        live, "detail", detail_status, message)
    if detail_status == "public_signed_out":
        assert "要求登入" not in out["message"]


async def test_interactive_status_carries_the_public_signed_out_step():
    session = InteractiveSession(Settings(), platform="shopee")
    session.bind_verifier(VerifyStub(header_signed_out=True)._verify_login)
    session._set("unverified", None)
    await session._run_verify(session._gen)
    st = session.status()
    assert (st["auth"], st["logged_in"]) == ("login_required", False)
    assert st["verification"]["detail_status"] == "public_signed_out"


# -------------------------------------------------- Taobao output unchanged


TAOBAO_START_LOGIN_DOC = (
    "互動模式：在同一個瀏覽器工作階段開啟（或帶到前景）唯一的淘寶登入分頁後立即回傳；瀏覽器中斷時會重新啟動。"
    "請使用者在視窗中人工登入（含任何驗證），完成後關閉登入分頁交回控制；期間其他工具回傳 login_in_progress。"
    "之後以 check_login 查看確認結果。"
)


@pytest.fixture
def restore_server():
    saved = (server._provider, server._interactive, server._resident, server._platform,
             server.mcp._mcp_server.instructions)
    yield
    server.configure_platform("taobao")
    (server._provider, server._interactive, server._resident, server._platform,
     server.mcp._mcp_server.instructions) = saved
    server.mcp._tool_manager._tools.pop("start_login", None)


def test_start_login_text_follows_the_platform(restore_server):
    server.configure_platform("taobao")
    server.enable_interactive()
    tool = server.mcp._tool_manager.get_tool("start_login")
    assert tool.description == TAOBAO_START_LOGIN_DOC and tool.annotations.title == "開始／重試人工登入（同一工作階段）"
    server.configure_platform("shopee")
    assert "蝦皮" in tool.description and "淘寶" not in tool.description
    assert tool.annotations.title.startswith("開始／重試人工登入蝦皮") and tool.annotations.readOnlyHint is False
    server.configure_platform("taobao")
    assert tool.description == TAOBAO_START_LOGIN_DOC
    server.mcp._tool_manager._tools.pop("start_login", None)
    server.configure_platform("shopee")  # registered after the platform was chosen (resident order)
    server.enable_interactive()
    assert "蝦皮" in server.mcp._tool_manager.get_tool("start_login").description


def test_resident_status_output_names_only_non_default_platforms(capsys, state_home):
    assert resident.status_daemon(False) == 1
    tb = json.loads(capsys.readouterr().out)
    assert tb == {"running": False, "message": resident.MESSAGES["not_running"]}  # as before
    assert resident.status_daemon(False, "shopee") == 1
    sp = json.loads(capsys.readouterr().out)
    assert sp["platform"] == "shopee" and "--platform shopee" in sp["message"]


async def test_proxy_and_client_default_to_the_platforms_socket(monkeypatch, state_home):
    tried = []

    async def refuse(path, **kw):
        tried.append(path)
        raise OSError

    monkeypatch.setattr(asyncio, "open_unix_connection", refuse)
    r, w = os.pipe()
    try:
        assert await resident.proxy(r, w, None, "shopee") == 2
    finally:
        os.close(r)
        os.close(w)
    with pytest.raises(resident.ResidentError):
        async with resident.resident_client(platform="shopee"):
            pass
    with pytest.raises(resident.ResidentError):
        async with resident.resident_client():
            pass
    sp, tb = str(resident.resident_paths("shopee").socket), str(resident.resident_paths().socket)
    assert tried == [sp, sp, tb]


def test_resident_start_success_hint_names_the_platform(monkeypatch, capsys, state_home):
    child = ("import os, time\n"
             "fd, nonce = os.environ['SHOPLENS_RESIDENT_READY'].split(':')\n"
             "os.write(int(fd), f'READY {nonce}\\n'.encode()); os.close(int(fd)); time.sleep(30)\n")
    real, procs = subprocess.Popen, []

    def fake(argv, **kw):
        procs.append(real([sys.executable, "-c", child], **kw))
        return procs[-1]

    monkeypatch.setattr(resident.subprocess, "Popen", fake)
    try:
        assert resident.start_daemon(timeout=10, platform="shopee") == 0
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
    assert "`shoplens-mcp resident status --platform shopee`" in capsys.readouterr().out
