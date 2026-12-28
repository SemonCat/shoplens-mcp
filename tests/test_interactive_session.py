"""Interactive-session lifecycle and concurrency with a fake browser (no browser, network or state)."""

import asyncio
import os
import stat

import pytest

from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings, save_state
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession


class FakePage:
    def __init__(self, ctx):
        self.ctx, self.closed, self.handlers, self.url = ctx, False, [], "about:blank"

    def on(self, event, cb):
        if event == "close":
            self.handlers.append(cb)

    def is_closed(self):
        return self.closed

    async def goto(self, url, **_):
        self.url = url

    async def bring_to_front(self):
        pass

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self in self.ctx.pages:
            self.ctx.pages.remove(self)
        for cb in self.handlers:
            cb(self)


class FakeContext:
    def __init__(self, delay=0.0):
        self.pages, self.closed, self.delay, self.init_scripts, self.routes = [], False, delay, [], []

    async def new_page(self):
        await asyncio.sleep(self.delay)
        if self.closed:
            raise RuntimeError("context closed")
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def add_init_script(self, script):
        self.init_scripts.append(script)

    async def route(self, pattern, handler):
        self.routes.append(handler)

    def on(self, event, cb):
        pass


class FakeBrowser:
    def __init__(self):
        self.connected, self.handlers = True, []

    def is_connected(self):
        return self.connected

    def on(self, event, cb):
        if event == "disconnected":
            self.handlers.append(cb)

    def crash(self):
        self.connected = False
        for cb in self.handlers:
            cb(self)


class FakeManager:
    def __init__(self, ctx):
        self.ctx, self.exited = ctx, False

    async def __aexit__(self, *args):
        self.exited = True
        self.ctx.closed = True


def install_fake_launch(session, gate=None, delay=0.0):
    session.launches = 0

    async def launch():
        if gate is not None:
            await gate.wait()
        session.launches += 1
        ctx, browser = FakeContext(delay), FakeBrowser()
        session._manager, session._browser, session._context = FakeManager(ctx), browser, ctx
        await session._setup_context(browser, ctx)
        return ctx

    session._launch = launch


SETTINGS = Settings(call_timeout_s=5, queue_timeout_s=2, idle_close_s=0.05)


def interactive(verdict="ok", **kw):
    session = InteractiveSession(SETTINGS)
    install_fake_launch(session, **kw)
    session.verifications = 0

    async def verifier():
        session.verifications += 1
        if isinstance(verdict, Exception):
            raise verdict
        return {"live_status": verdict}

    session.bind_verifier(verifier)
    return session


async def refused(session):
    with pytest.raises(ShopLensError) as exc:
        async with session.page():
            pass
    return exc.value.status, exc.value.reason


async def logged_in(session):
    await session.begin_login()
    return await session.handback(5)


async def test_never_uses_state_file_and_starts_stopped():
    session = interactive()
    assert session._use_state is False and session.state_file is None and session._state_sig() is None
    assert session.status()["auth"] == "stopped"
    assert await refused(session) == ("session_lost", "session_not_started")


async def test_tools_refused_while_starting_and_while_login_tab_open():
    gate = asyncio.Event()
    session = interactive(gate=gate)
    task = asyncio.create_task(session.begin_login())
    await asyncio.sleep(0.02)
    assert session.status()["auth"] == "starting"
    assert await refused(session) == ("login_in_progress", "session_starting")
    gate.set()
    status = await task
    assert status["auth"] == "login_in_progress" and status["login_tab_open"] is True
    assert await refused(session) == ("login_in_progress", "login_tab_open")
    # Only the keeper tab and the login tab exist: no tool page was ever opened.
    assert len(session.context.pages) == 2 and session._open_pages == 0
    assert session.context.init_scripts and session.context.routes  # set up before any page
    assert session.login_page.url == "https://login.taobao.com/member/login.jhtml"


async def test_handback_runs_protected_read_then_tools_work():
    session = interactive()
    status = await logged_in(session)
    assert status["auth"] == "logged_in" and status["logged_in"] is True and status["verified_live"] is True
    assert session.verifications == 1 and status["login_tab_open"] is False
    async with session.page() as page:
        assert page.ctx is session.context  # same context as the login tab
    assert len(session.context.pages) == 1  # the keeper tab stays


async def test_concurrent_begin_login_opens_a_single_login_tab():
    session = interactive()
    results = await asyncio.gather(*(session.begin_login() for _ in range(5)))
    assert all(r["auth"] == "login_in_progress" for r in results)
    assert len(session.context.pages) == 2 and session.launches == 1


async def test_begin_login_waits_for_tool_pages_in_flight():
    session = interactive()
    await logged_in(session)
    release = asyncio.Event()

    async def tool():
        async with session.page():
            await release.wait()

    tool_task = asyncio.create_task(tool())
    await asyncio.sleep(0.02)
    login_task = asyncio.create_task(session.begin_login())
    await asyncio.sleep(0.05)
    assert session.status()["auth"] == "login_in_progress"
    assert session.login_page is None  # not opened while a tool page is open
    assert await refused(session) == ("login_in_progress", "login_tab_open")
    release.set()
    await tool_task
    assert (await login_task)["login_tab_open"] is True


@pytest.mark.parametrize(
    ("verdict", "auth", "logged"),
    [("login_required", "login_required", False), ("challenge", "challenge", None), ("empty", "unknown", None),
     (ShopLensError("timeout", "call_timeout"), "unknown", None)],
)
async def test_handback_verdicts_are_distinct(verdict, auth, logged):
    session = interactive(verdict)
    status = await logged_in(session)
    assert (status["auth"], status["logged_in"]) == (auth, logged)


async def test_explicit_retry_in_same_browser_after_expiry():
    session = interactive()
    await logged_in(session)
    browser = session._browser
    err = session.translate_error(ShopLensError("login_required", "redirect_login"))
    assert err.status == "login_required"
    assert session.status()["auth"] == "expired" and session.status()["logged_in"] is False
    assert (await logged_in(session))["auth"] == "logged_in"
    assert session._browser is browser and session.launches == 1


async def test_no_idle_teardown_in_interactive_mode():
    session = interactive()
    await logged_in(session)
    async with session.page():
        pass
    await asyncio.sleep(0.2)  # idle_close_s is 0.05
    assert session._manager.exited is False and session._idle_task is None
    await session.close()
    assert session.status()["auth"] == "stopped"


async def test_disconnect_fails_visibly_without_relaunch():
    session = interactive()
    await logged_in(session)
    session._browser.crash()
    assert session.status()["auth"] == "session_lost"
    assert await refused(session) == ("session_lost", "browser_disconnected")
    assert session.launches == 1
    # Only an explicit begin_login starts a new browser.
    assert (await session.begin_login())["auth"] == "login_in_progress" and session.launches == 2


async def test_disconnect_during_login_is_not_a_handback():
    session = interactive()
    await session.begin_login()
    page = session.login_page
    session._browser.crash()
    assert session.login_page is None
    await page.close()  # the tab goes away with the browser: not a handback
    status = await session.wait_handback(2)
    assert status["auth"] == "session_lost" and session.verifications == 0


async def test_tool_error_after_disconnect_becomes_session_lost():
    session = interactive()
    await logged_in(session)
    session._browser.connected = False  # died without an event yet
    assert session.translate_error(ShopLensError("load_failed", "internal_error")).status == "session_lost"


async def test_close_cancels_pending_handback_and_stops():
    never = asyncio.Event()

    async def slow():
        await never.wait()

    session = InteractiveSession(SETTINGS)
    install_fake_launch(session)
    session.bind_verifier(slow)
    await session.begin_login()
    await session.login_page.close()
    await asyncio.sleep(0.02)
    assert session.status()["auth"] == "verifying"
    await asyncio.wait_for(session.close(), 2)
    assert session.status()["auth"] == "stopped" and not session._tasks


async def test_open_page_cannot_race_a_state_relaunch(tmp_path):
    """Legacy mode: a state-file change must not tear down a context a caller is opening a page in."""
    state = tmp_path / "state.json"
    state.write_text("{}")
    session = BrowserSession(Settings(), state_file=state)
    install_fake_launch(session, delay=0.05)

    async def call():
        async with session.page() as page:
            await asyncio.sleep(0.05)
            return page.ctx

    first = asyncio.create_task(call())
    await asyncio.sleep(0.01)  # first caller is inside new_page
    state.write_text('{"cookies": []}')
    os.utime(state, ns=(1, 1))
    second = asyncio.create_task(call())
    ctx1, ctx2 = await asyncio.gather(first, second)
    assert ctx1 is ctx2 and not ctx1.closed and session.launches == 1
    await session.close()


def test_save_state_unwritable_directory(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, stat.S_IRUSR | stat.S_IXUSR)
    try:
        with pytest.raises(ShopLensError) as exc:
            save_state(locked / "state.json", {"cookies": []})
        assert exc.value.status == "save_failed" and str(tmp_path) not in str(exc.value.to_dict())
        assert list(locked.iterdir()) == []
    finally:
        os.chmod(locked, stat.S_IRWXU)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(ShopLensError) as exc:
        save_state(blocker / "sub" / "state.json", {"cookies": []})
    assert exc.value.status == "save_failed"
