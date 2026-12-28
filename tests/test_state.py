import json
import os
import stat

import pytest

from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, default_state_path, load_state, resolve_browser_executable, save_state, state_path
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.taobao import TaobaoProvider

STATE = {
    "cookies": [
        {"name": "cookie2", "value": "SECRETVALUE", "domain": ".taobao.com", "path": "/", "expires": -1},
        {"name": "unb", "value": "SECRETUNB", "domain": ".tmall.com", "path": "/", "expires": 9999999999},
        {"name": "other", "value": "x", "domain": ".evil.example", "path": "/", "expires": -1},
        {"name": 5, "value": "x", "domain": ".taobao.com"},
    ],
    "origins": [
        {"origin": "https://www.taobao.com", "localStorage": [{"name": "k", "value": "v"}]},
        {"origin": "https://evil.example", "localStorage": []},
    ],
}


def test_default_state_path_is_outside_repo(monkeypatch, tmp_path):
    monkeypatch.delenv("SHOPLENS_TAOBAO_STATE", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_state_path() == tmp_path / "shoplens-mcp" / "taobao-storage-state.json"
    monkeypatch.setenv("SHOPLENS_TAOBAO_STATE", "~/x.json")
    assert state_path() == state_path().expanduser()


def test_save_and_load_filter_and_permissions(tmp_path):
    path = tmp_path / "private" / "state.json"
    assert save_state(path, STATE) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    loaded = load_state(path)
    assert {c["name"] for c in loaded["cookies"]} == {"cookie2", "unb"}
    assert [o["origin"] for o in loaded["origins"]] == ["https://www.taobao.com"]


def test_load_state_missing_and_invalid(tmp_path):
    assert load_state(tmp_path / "nope.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ShopLensError) as exc:
        load_state(bad)
    assert exc.value.to_dict()["status"] == "login_required"
    assert str(tmp_path) not in json.dumps(exc.value.to_dict())
    link = tmp_path / "link.json"
    link.symlink_to(bad)
    with pytest.raises(ShopLensError):
        load_state(link)
    with pytest.raises(ShopLensError):
        load_state(tmp_path)


async def test_check_login_offline_never_reveals_cookies(tmp_path):
    provider = TaobaoProvider(BrowserSession(Settings(), state_file=tmp_path / "missing.json"))
    assert (await provider.check_login())["state"] == "missing"
    path = tmp_path / "s.json"
    save_state(path, STATE)
    provider = TaobaoProvider(BrowserSession(Settings(), state_file=path))
    out = await provider.check_login()
    assert out["state"] == "present" and out["session_cookies"] == "present"
    assert out["logged_in"] is None and out["verified_live"] is False
    dumped = json.dumps(out)
    assert "SECRET" not in dumped and "cookie2" not in dumped and str(path) not in dumped


async def test_check_login_expired(tmp_path):
    path = tmp_path / "s.json"
    save_state(path, {"cookies": [{"name": "unb", "value": "v", "domain": ".taobao.com", "expires": 1000}]})
    out = await TaobaoProvider(BrowserSession(Settings(), state_file=path)).check_login(verify=True)
    assert out["session_cookies"] == "expired" and out["logged_in"] is False and out["verified_live"] is False


def test_browser_path_override(monkeypatch, tmp_path):
    monkeypatch.setenv("SHOPLENS_BROWSER_PATH", str(tmp_path / "missing-bin"))
    with pytest.raises(ShopLensError) as exc:
        resolve_browser_executable()
    assert exc.value.status == "browser_unavailable"
    exe = tmp_path / "bin"
    exe.write_text("#!/bin/sh\n")
    os.chmod(exe, 0o700)
    monkeypatch.setenv("SHOPLENS_BROWSER_PATH", str(exe))
    assert resolve_browser_executable() == str(exe)
