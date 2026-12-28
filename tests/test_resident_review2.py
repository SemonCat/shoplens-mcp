"""Regressions for the second review: shared verify waiters, readiness channel, v2 sanitize prefs."""

import asyncio
import os
import stat
import subprocess
import sys

import pytest

from shoplens_mcp import resident
from shoplens_mcp.config import Settings
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.resident import RESIDENT_PREFS, _take_ready_channel
from test_interactive_session import install_fake_launch, logged_in
from test_resident import root  # noqa: F401  (fixture)
from test_verify_strict import Stub

pytestmark = pytest.mark.skipif(os.name != "posix", reason="resident mode is POSIX only")


# ------------------------------------------------------ 1. verify() waiters


class GatedStub(Stub):
    """Holds every verification read until the test opens the gate."""

    def __init__(self, session):
        super().__init__(session)
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def _search(self, query, limit):
        self.started.set()
        await self.gate.wait()
        return await super()._search(query, limit)


async def verified_session():
    session = InteractiveSession(Settings(call_timeout_s=5))
    install_fake_launch(session)
    stub = GatedStub(session)
    stub.gate.set()
    assert (await logged_in(session))["auth"] == "logged_in"
    stub.gate.clear()
    stub.started.clear()
    stub.detail_urls.clear()
    return session, stub


async def test_starter_leaving_does_not_cancel_a_remaining_waiter():
    session, stub = verified_session_result = await verified_session()
    starter = asyncio.create_task(session.verify())
    await stub.started.wait()
    joiner = asyncio.create_task(session.verify())
    await asyncio.sleep(0.02)
    starter.cancel()  # the first client goes away mid-check
    await asyncio.gather(starter, return_exceptions=True)
    assert starter.cancelled()  # its own cancellation is preserved
    assert session.status()["auth"] == "verifying"  # the shared check is still running for the joiner
    stub.gate.set()
    status = await asyncio.wait_for(joiner, 5)
    assert status["auth"] == "logged_in" and status["verified_live"] is True
    assert stub.detail_urls == ["https://item.taobao.com/item.htm?id=600000000001"]  # one check, completed
    await session.close()
    del verified_session_result


async def test_joiner_leaving_does_not_cancel_the_starter():
    session, stub = await verified_session()
    starter = asyncio.create_task(session.verify())
    await stub.started.wait()
    joiner = asyncio.create_task(session.verify())
    await asyncio.sleep(0.02)
    joiner.cancel()
    await asyncio.gather(joiner, return_exceptions=True)
    assert joiner.cancelled() and session.status()["auth"] == "verifying"
    stub.gate.set()
    assert (await asyncio.wait_for(starter, 5))["auth"] == "logged_in"
    await session.close()


async def test_last_waiter_leaving_cancels_the_check_and_restores_state():
    session, stub = await verified_session()
    waiters = [asyncio.create_task(session.verify())]
    await stub.started.wait()
    waiters.append(asyncio.create_task(session.verify()))
    await asyncio.sleep(0.02)
    for w in waiters:
        w.cancel()
    await asyncio.gather(*waiters, return_exceptions=True)
    assert all(w.cancelled() for w in waiters)
    status = session.status()
    assert status["auth"] == "logged_in" and status["verified_live"] is True  # previous state restored
    assert session._verify_task.done()  # nobody waited: the check itself was cancelled
    stub.gate.set()
    assert (await session.verify())["auth"] == "logged_in"  # a later explicit verify runs again
    await session.close()


async def test_close_still_ends_a_shared_check():
    session, stub = await verified_session()
    waiters = [asyncio.create_task(session.verify()) for _ in range(2)]
    await stub.started.wait()
    await asyncio.wait_for(session.close(), 5)
    await asyncio.gather(*waiters, return_exceptions=True)
    assert session.status()["auth"] == "stopped"


# ---------------------------------------------------- 2. readiness channel


def run_start(monkeypatch, root_dir, child_code, timeout=10):  # noqa: F811
    """start_daemon() with the daemon replaced by `child_code` (given READY_ENV in its env)."""
    monkeypatch.setenv("XDG_STATE_HOME", str(root_dir))
    real_popen = subprocess.Popen
    procs = []

    def fake_popen(argv, **kw):
        procs.append((real_popen([sys.executable, "-c", child_code], **kw), kw))
        return procs[-1][0]

    monkeypatch.setattr(resident.subprocess, "Popen", fake_popen)
    try:
        code = resident.start_daemon(timeout=timeout)
    finally:
        for proc, _ in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    return code, procs


WRITE_READY = (
    "import os, sys, time\n"
    "fd, nonce = os.environ['SHOPLENS_RESIDENT_READY'].split(':')\n"
    "{before}\n"
    "os.write(int(fd), f'READY {{nonce}}\\n'.encode()); os.close(int(fd))\n"
    "time.sleep(60)\n"
)


def test_stdout_noise_and_a_closed_stdout_cannot_break_readiness(root, monkeypatch):  # noqa: F811
    before = "print('x' * 4096, flush=True); print('READY 0', flush=True); sys.stdout.close(); os.close(1)"
    code, procs = run_start(monkeypatch, root, WRITE_READY.format(before=before))
    assert code == 0
    proc, kw = procs[0]
    assert kw["stdout"] not in (subprocess.PIPE, None)  # stdout goes to the private log, not to start
    assert len(kw["pass_fds"]) == 1 and kw["close_fds"] is True
    log = resident.resident_paths().log
    assert "x" * 100 in log.read_text() and stat.S_IMODE(os.stat(log).st_mode) == 0o600


def test_wrong_nonce_on_the_channel_fails_and_leaves_no_orphan(root, monkeypatch):  # noqa: F811
    child = (
        "import os, time\n"
        "fd, nonce = os.environ['SHOPLENS_RESIDENT_READY'].split(':')\n"
        "os.write(int(fd), b'READY ' + b'0' * 32 + b'\\n')\n"
        "time.sleep(60)\n"
    )
    code, procs = run_start(monkeypatch, root, child, timeout=5)
    assert code == 1 and procs[0][0].poll() is not None


def test_child_closing_the_channel_fails_at_once_and_leaves_no_orphan(root, monkeypatch):  # noqa: F811
    child = (
        "import os, time\n"
        "fd, _ = os.environ['SHOPLENS_RESIDENT_READY'].split(':')\n"
        "os.close(int(fd)); time.sleep(60)\n"
    )
    code, procs = run_start(monkeypatch, root, child, timeout=30)
    assert code == 1 and procs[0][0].poll() is not None


def test_readiness_timeout_leaves_no_orphan_and_no_open_fds(root, monkeypatch):  # noqa: F811
    before_fds = set(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
    code, procs = run_start(monkeypatch, root, "import time; time.sleep(60)", timeout=1)
    assert code == 1 and procs[0][0].poll() is not None
    if before_fds is not None:
        assert set(os.listdir("/proc/self/fd")) <= before_fds | {str(n) for n in range(3)}


def test_ready_channel_value_is_validated():
    r, w = os.pipe()
    try:
        nonce = "a" * 32
        assert _take_ready_channel(f"{w}:{nonce}") == (w, nonce)
        assert os.get_inheritable(w) is False  # not passed on to the browser
        for bad in ("", "x", f"{w}", f"{w}:short", f"{w}:{'G' * 32}", f"1:{nonce}", f"2:{nonce}", f"0:{nonce}",
                    f"-{w}:{nonce}", f"999999:{nonce}"):
            assert _take_ready_channel(bad) is None, bad
    finally:
        os.close(r)
        os.close(w)
    with open(os.devnull, "wb") as f:  # an fd that is not a pipe is refused
        assert _take_ready_channel(f"{f.fileno()}:{'a' * 32}") is None


# ---------------------------------------------------- 3. v2 sanitize prefs


def test_recent_firefox_sanitize_prefs_keep_logins():
    p = RESIDENT_PREFS
    assert p["privacy.clearOnShutdown_v2.cookiesAndStorage"] is False
    assert p["privacy.clearOnShutdown_v2.cache"] is True
    assert p["privacy.clearOnShutdown_v2.historyFormDataAndDownloads"] is True
