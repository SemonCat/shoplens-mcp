"""Regressions for the first review of resident mode (fake browser, temporary dirs, no network)."""

import asyncio
import os
import signal
import socket
import stat
import subprocess
import sys

import pytest

from shoplens_mcp import resident
from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, save_state
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.resident import (
    CONTROL_ACK,
    CONTROL_STOP,
    RESIDENT_PREFS,
    ResidentError,
    open_private_log,
    request_stop,
    running_pid,
)
from test_interactive_session import install_fake_launch, logged_in
from test_resident import call, make_daemon, mcp_globals, root  # noqa: F401  (fixtures)
from test_verify_strict import TAOBAO, Stub, detail_result

pytestmark = pytest.mark.skipif(os.name != "posix", reason="resident mode is POSIX only")


# ------------------------------------------------ 1. verdicts and verified_live


async def test_login_prompt_on_a_verified_detail_is_login_required():
    class Overlay(Stub):
        async def _detail(self, ref):
            self.detail_urls.append(ref.url)
            return {**detail_result(ref), "notices": ["login_prompt_visible"]}

    out = await Overlay()._verify_login()
    assert (out["live_status"], out["failed_step"], out["detail_status"], out["logged_in"]) == (
        "login_required", "detail", "login_required", False)
    assert out["verified_live"] is True  # a verdict was read: login is required


@pytest.mark.parametrize("err", [ShopLensError("timeout", "call_timeout"), ShopLensError("load_failed", "x")])
async def test_unknown_outcome_is_not_stamped_verified_in_state_file_mode(tmp_path, err):
    state = tmp_path / "s.json"
    save_state(state, {"cookies": [{"name": "unb", "value": "v", "domain": ".taobao.com", "expires": -1}]})
    out = await Stub(BrowserSession(Settings(), state_file=state), search=err).check_login(verify=True)
    assert (out["live_status"], out["verified_live"], out["logged_in"], out["failed_step"]) == (
        "unknown", False, None, "search")


async def test_unknown_after_success_drops_the_stale_confirmation():
    session = InteractiveSession(Settings(call_timeout_s=5))
    install_fake_launch(session)
    stub = Stub(session)
    assert (await logged_in(session))["verified_live"] is True
    stub.details = {"600000000001": ShopLensError("timeout", "a"), "600000000002": ShopLensError("timeout", "b")}
    status = await session.verify()
    assert (status["auth"], status["verified_live"], status["verified_age_s"]) == ("unknown", False, None)
    assert status["reason"] == "verify_detail_unknown" and status["logged_in"] is None
    assert status["verification"]["failed_step"] == "detail"  # the failed step is still reported
    assert status["verification"]["detail_status"] == "timeout"
    await session.close()


async def test_concurrent_explicit_verifies_share_one_check():
    session = InteractiveSession(Settings(call_timeout_s=5))
    install_fake_launch(session)
    stub = Stub(session)
    await logged_in(session)
    stub.detail_urls.clear()
    statuses = await asyncio.gather(*(session.verify() for _ in range(4)))
    assert all(s["auth"] == "logged_in" for s in statuses)
    assert stub.detail_urls == [TAOBAO]  # one online check, not four
    await session.verify()  # a later explicit call refreshes again: no cache
    assert stub.detail_urls == [TAOBAO, TAOBAO]
    await session.close()


async def test_reconnect_reads_state_without_traffic(root, mcp_globals):  # noqa: F811
    daemon, session, provider = make_daemon(root)
    await daemon.start()
    try:
        await call(daemon.paths, "check_login", {"verify": True})
        calls = []
        original = provider._search

        async def counting(query, limit):
            calls.append(query)
            return await original(query, limit)

        provider._search = counting
        for _ in range(3):  # reconnecting clients reading the status send no traffic
            st = (await call(daemon.paths, "check_login")).structuredContent
            assert st["auth"] == "logged_in"
        assert calls == []
        async with resident.resident_client(daemon.paths) as c:
            assert "不要每次重新連線都驗證" in (await c.initialize()).instructions
    finally:
        await daemon.stop()


# ------------------------------------------------------- 2. startup and stop


async def test_start_refuses_when_the_browser_is_not_unverified(root, mcp_globals):  # noqa: F811
    daemon, session, _ = make_daemon(root)

    async def no_browser():
        raise ShopLensError("browser_unavailable", "launch_failed")

    session._launch = no_browser
    with pytest.raises(ResidentError) as exc:
        await daemon.start()
    assert exc.value.code == "browser_not_ready"
    assert not daemon.paths.socket.exists() and not daemon.paths.control.exists()
    assert running_pid(daemon.paths.lock) is None  # nothing left holding the profile


async def test_stale_sockets_are_removed_before_the_browser_starts(root, mcp_globals):  # noqa: F811
    daemon, session, _ = make_daemon(root)
    resident.ensure_private_dir(daemon.paths.root)
    for path in (daemon.paths.socket, daemon.paths.control):
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(path))
        s.close()  # left behind by a crashed daemon
    seen = {}
    real_open = session.open_browser

    async def open_browser():
        seen["sock"] = daemon.paths.socket.exists() or daemon.paths.control.exists()
        return await real_open()

    session.open_browser = open_browser
    await daemon.start()
    try:
        assert seen["sock"] is False  # cleared while holding the lock, before the browser
        assert not (await call(daemon.paths, "check_login")).isError
    finally:
        await daemon.stop()


async def test_stop_goes_through_the_private_control_socket(root, mcp_globals):  # noqa: F811
    daemon, _, _ = make_daemon(root)
    await daemon.start()
    try:
        assert stat.S_IMODE(os.lstat(daemon.paths.control).st_mode) == 0o600
        reader, writer = await asyncio.open_unix_connection(str(daemon.paths.control))
        writer.write(b"kill 1\n")  # anything but the fixed command is ignored
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        assert not daemon.stopped.is_set()
        stopping = asyncio.create_task(request_stop(daemon.paths, 5))
        await asyncio.wait_for(daemon.stopped.wait(), 5)
        await daemon.stop()
        assert await stopping is True
        assert not daemon.paths.control.exists() and not daemon.paths.socket.exists()
    finally:
        await daemon.stop()


def test_stop_never_signals_a_pid_from_the_lock_file(root, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XDG_STATE_HOME", str(root))
    paths = resident.resident_paths()
    resident.ensure_private_dir(paths.root)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        fd = resident.acquire_singleton(paths.lock)  # a lock holder with a pid, but no control socket
        os.ftruncate(fd, 0)
        os.write(fd, f"{holder.pid}\n".encode())
        sent = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
        assert resident.stop_daemon(1) == 1
        assert sent == [] and holder.poll() is None
        os.close(fd)
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait()


def test_start_requires_the_ready_line_and_leaves_no_orphan(root, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XDG_STATE_HOME", str(root))
    started = {}
    real_popen = subprocess.Popen

    def fake_popen(argv, **kw):
        # A child that holds on but never becomes ready (e.g. no display or no browser binary).
        proc = real_popen([sys.executable, "-c", "import time; print('hello', flush=True); time.sleep(60)"], **kw)
        started["proc"] = proc
        return proc

    monkeypatch.setattr(resident.subprocess, "Popen", fake_popen)
    assert resident.start_daemon(timeout=2) == 1
    proc = started["proc"]
    assert proc.poll() is not None  # terminated: no orphan


def test_start_succeeds_only_on_its_own_nonce(root, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XDG_STATE_HOME", str(root))
    real_popen = subprocess.Popen
    procs = []

    def fake_popen(argv, **kw):
        nonce = kw["env"][resident.READY_ENV]
        code = f"import time; print('READY wrong', flush=True); print('READY {nonce}', flush=True); time.sleep(60)"
        procs.append(real_popen([sys.executable, "-c", code], **kw))
        return procs[-1]

    monkeypatch.setattr(resident.subprocess, "Popen", fake_popen)
    try:
        assert resident.start_daemon(timeout=10) == 0
    finally:
        for p in procs:
            p.kill()
            p.wait()


def test_log_file_is_private_and_never_follows_a_symlink(root):  # noqa: F811
    log = root / "log"
    log.write_text("")
    os.chmod(log, 0o644)
    fd = open_private_log(log)
    os.close(fd)
    assert stat.S_IMODE(os.stat(log).st_mode) == 0o600
    target = root / "elsewhere"
    target.write_text("")
    log.unlink()
    log.symlink_to(target)
    with pytest.raises(ResidentError) as exc:
        open_private_log(log)
    assert exc.value.code == "unsafe_path"


def test_control_protocol_is_fixed():
    assert (CONTROL_STOP, CONTROL_ACK) == (b"stop\n", b"stopping\n")


# --------------------------------------------------------- 3. profile minimization


def test_profile_keeps_logins_but_not_history_cache_forms_or_session_contents():
    p = RESIDENT_PREFS
    assert p["browser.sessionstore.privacy_level"] == 2 and p["browser.sessionstore.resume_from_crash"] is False
    assert p["places.history.enabled"] is False and p["browser.cache.disk.enable"] is False
    assert p["browser.formfill.enable"] is False and p["signon.rememberSignons"] is False
    # Cookies and site storage needed by a persistent login are not cleared.
    assert p["privacy.clearOnShutdown.cookies"] is False and p["privacy.clearOnShutdown.offlineApps"] is False
    assert p["privacy.clearOnShutdown.sessions"] is False
    assert "network.cookie.cookieBehavior" not in p and "dom.storage.enabled" not in p
