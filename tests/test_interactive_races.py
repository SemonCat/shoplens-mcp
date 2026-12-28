"""Generation, permit and cancellation regressions for InteractiveSession (fake browser, offline)."""

import asyncio

from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.interactive import InteractiveSession
from test_interactive_session import SETTINGS, install_fake_launch, logged_in, refused


class ControlledVerifier:
    """A verifier whose calls block until the test resolves them, oldest first."""

    def __init__(self):
        self.pending: list[asyncio.Future] = []

    async def __call__(self):
        fut = asyncio.get_running_loop().create_future()
        self.pending.append(fut)
        return await fut

    def resolve(self, verdict="ok"):
        self.pending = [f for f in self.pending if not f.done()]  # drop reads cancelled meanwhile
        self.pending.pop(0).set_result({"live_status": verdict})


def controlled(**kw):
    session = InteractiveSession(SETTINGS)
    install_fake_launch(session, **kw)
    verifier = ControlledVerifier()
    session.bind_verifier(verifier)
    return session, verifier


async def settle():
    for _ in range(5):
        await asyncio.sleep(0.01)


async def test_stale_handback_verification_cannot_touch_a_new_login():
    session, verifier = controlled()
    await session.begin_login()
    await session.login_page.close()  # human hands back; verification is now pending
    await settle()
    assert session.status()["auth"] == "verifying"
    status = await session.begin_login()  # a new login starts before the old read finishes
    assert status["auth"] == "login_in_progress" and status["login_tab_open"]
    verifier.resolve("ok")  # the stale verifier now reports success
    await settle()
    status = await session.wait_handback(0.2)
    assert status["auth"] == "login_in_progress" and status["login_tab_open"] is True
    assert await refused(session) == ("login_in_progress", "login_tab_open")


async def test_stale_manual_verification_cannot_touch_a_new_login():
    session, verifier = controlled()
    await session.begin_login()
    await session.login_page.close()
    await settle()
    verifier.resolve("ok")
    assert (await session.wait_handback(1))["auth"] == "logged_in"
    check = asyncio.create_task(session.verify())  # check_login(verify=true), delayed
    await settle()
    await session.begin_login()
    verifier.resolve("ok")
    await check
    assert session.status()["auth"] == "login_in_progress"


async def test_tools_gated_while_verifying_but_verifier_may_read():
    session = InteractiveSession(SETTINGS)
    install_fake_launch(session)
    gate = asyncio.Event()
    seen = []

    async def verifier():
        async with session.page() as page:  # the verifier's own read passes the gate
            seen.append(page)
            await gate.wait()
        return {"live_status": "ok"}

    session.bind_verifier(verifier)
    await session.begin_login()
    await session.login_page.close()
    await settle()
    assert seen and session.status()["auth"] == "verifying"
    assert await refused(session) == ("login_in_progress", "verifying")
    gate.set()
    assert (await session.wait_handback(1))["auth"] == "logged_in"


async def test_cancelled_check_login_verify_restores_state():
    session, verifier = controlled()
    await session.begin_login()
    await session.login_page.close()
    await settle()
    verifier.resolve("ok")
    await session.wait_handback(1)
    check = asyncio.create_task(session.verify())
    await settle()
    assert session.status()["auth"] == "verifying"
    check.cancel()
    await asyncio.gather(check, return_exceptions=True)
    assert session.status()["auth"] == "logged_in"
    again = asyncio.create_task(session.verify())  # verify() works again
    await settle()
    verifier.resolve("login_required")
    assert (await again)["auth"] == "login_required"


async def test_cancelling_the_caller_does_not_cancel_the_login():
    gate = asyncio.Event()
    session, _ = controlled(gate=gate)
    caller = asyncio.create_task(session.begin_login())
    await settle()
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    gate.set()
    status = await session.begin_login()  # joins the same opening, does not start another
    assert status["auth"] == "login_in_progress" and status["login_tab_open"]
    assert session.launches == 1 and len(session.context.pages) == 2


async def test_start_without_wait_returns_before_the_tab_opens():
    gate = asyncio.Event()
    session, _ = controlled(gate=gate)
    status = await asyncio.wait_for(session.begin_login(wait=False), 0.5)
    assert status["auth"] == "starting" and status["login_tab_open"] is False
    gate.set()
    await settle()
    assert session.status()["login_tab_open"] is True


async def test_close_during_launch_leaves_a_clean_stopped_session():
    gate = asyncio.Event()
    session, _ = controlled(gate=gate)
    await session.begin_login(wait=False)
    await settle()
    await asyncio.wait_for(session.close(), 2)
    assert session.status()["auth"] == "stopped" and not session._tasks
    assert (await session.wait_handback(0.1))["auth"] == "stopped"


async def test_launch_failure_ends_the_login_visibly():
    session, _ = controlled()

    async def failing_launch():
        raise ShopLensError("browser_unavailable", "launch_failed")

    session._launch = failing_launch
    status = await session.begin_login()
    assert status["auth"] == "browser_unavailable" and status["login_tab_open"] is False
    assert (await session.wait_handback(0.1))["auth"] == "browser_unavailable"


class FakeRequest:
    def __init__(self, page, url):
        self.url, self.redirected_from = url, object()
        self.frame = type("F", (), {"parent_frame": None, "page": page})()

    def is_navigation_request(self):
        return True


async def test_guard_closing_the_login_tab_is_not_a_handback():
    session, verifier = controlled()
    await session.begin_login()
    session._on_request(FakeRequest(session.login_page, "https://evil.example/landing"))
    await settle()
    status = await session.wait_handback(0.2)
    assert (status["auth"], status["reason"]) == ("unknown", "login_tab_left_allowlist")
    assert verifier.pending == [] and session.blocked_navigations == 1


async def test_crashed_login_tab_is_not_a_handback():
    session, verifier = controlled()
    await session.begin_login()
    session._login_crashed(session.login_page, session._gen)
    await settle()
    assert (session.status()["auth"], session.status()["reason"]) == ("unknown", "login_tab_crashed")
    assert verifier.pending == []


async def test_popups_are_closed_before_verification():
    session, verifier = controlled()
    await session.begin_login()
    await session.context.new_page()  # a popup the login flow opened
    await session.login_page.close()
    await settle()
    assert session.context.pages == [session._keeper]
    verifier.resolve("ok")
    assert (await session.wait_handback(1))["auth"] == "logged_in"


async def test_crash_during_verification_discards_the_result():
    session, verifier = controlled()
    await session.begin_login()
    await session.login_page.close()
    await settle()
    session._browser.crash()
    verifier.resolve("ok")
    await settle()
    assert session.status()["auth"] == "session_lost"
    assert await refused(session) == ("session_lost", "browser_disconnected")


async def test_browsing_failure_never_starts_a_login():
    session, verifier = controlled()
    await session.begin_login()
    await session.login_page.close()
    await settle()
    verifier.resolve("ok")
    await session.wait_handback(1)
    session.translate_error(ShopLensError("login_required", "redirect_login"))
    session.translate_error(ShopLensError("challenge", "challenge_detected"))
    await settle()
    assert session.status()["auth"] == "expired" and session.login_page is None and session.launches == 1


async def test_logged_in_helper_still_works():
    session = InteractiveSession(SETTINGS)
    install_fake_launch(session)

    async def ok():
        return {"live_status": "ok"}

    session.bind_verifier(ok)
    assert (await logged_in(session))["auth"] == "logged_in"


# ---- review findings on 16551fc

import dataclasses  # noqa: E402

from shoplens_mcp.browser import BrowserSession  # noqa: E402
from shoplens_mcp.config import Settings  # noqa: E402


async def ok_session(settings=SETTINGS, **kw):
    session = InteractiveSession(settings)
    install_fake_launch(session, **kw)

    async def ok():
        return {"live_status": "ok"}

    session.bind_verifier(ok)
    await logged_in(session)
    return session


async def test_tool_inside_new_page_holds_back_the_login_tab():
    session = await ok_session(delay=0.05)  # every new_page() takes 50 ms
    release = asyncio.Event()

    async def tool():
        async with session.page():
            await release.wait()

    tool_task = asyncio.create_task(tool())
    await asyncio.sleep(0.01)  # the tool is inside new_page(): holds the lock, not yet counted
    assert session._open_pages == 0
    await session.begin_login(wait=False)
    await asyncio.sleep(0.2)
    assert session._open_pages == 1 and session.login_page is None  # no login tab beside the tool page
    release.set()
    await tool_task
    await asyncio.sleep(0.2)
    assert session.status()["login_tab_open"] is True


async def test_drain_fails_closed_when_tool_pages_never_finish():
    session = await ok_session(dataclasses.replace(SETTINGS, call_timeout_s=0.1))
    session.drain_grace_s = 0.1
    stuck = asyncio.Event()

    async def tool():
        async with session.page():
            await stuck.wait()

    tool_task = asyncio.create_task(tool())
    await asyncio.sleep(0.02)
    status = await session.begin_login()
    assert (status["auth"], status["reason"], status["login_tab_open"]) == ("unknown", "tool_pages_still_open", False)
    assert len(session.context.pages) == 2  # keeper + the stuck tool page; no login tab
    assert (await session.wait_handback(0.1))["auth"] == "unknown"
    stuck.set()
    await tool_task


async def test_gated_calls_are_refused_before_queueing_for_a_slot():
    session = await ok_session(dataclasses.replace(SETTINGS, max_pages=1, queue_timeout_s=5))
    release = asyncio.Event()

    async def tool():
        async with session.page():
            await release.wait()

    tool_task = asyncio.create_task(tool())
    await asyncio.sleep(0.02)  # the only page slot is taken
    await session.begin_login(wait=False)
    assert await asyncio.wait_for(refused(session), 0.3) == ("login_in_progress", "login_tab_open")
    release.set()
    await tool_task


async def test_verified_live_is_not_carried_into_a_new_login():
    session = await ok_session()
    assert session.status()["verified_live"] is True
    status = await session.begin_login()
    assert status["verified_live"] is False and status["verified_age_s"] is None
    session._on_request(FakeRequest(session.login_page, "https://evil.example/landing"))
    await settle()
    status = session.status()
    assert status["auth"] == "unknown" and status["verified_live"] is False


async def test_verifier_error_is_not_a_verification():
    session = InteractiveSession(SETTINGS)
    install_fake_launch(session)

    async def fails():
        raise ShopLensError("timeout", "call_timeout")

    session.bind_verifier(fails)
    status = await logged_in(session)
    assert (status["auth"], status["verified_live"], status["verified_age_s"]) == ("unknown", False, None)


async def test_webauthn_guard_is_a_main_world_init_script_for_interactive_only():
    session = InteractiveSession(SETTINGS)
    install_fake_launch(session)
    await session.begin_login()
    assert session._launch_overrides["main_world_eval"] is True
    assert session.context.init_scripts and all(s.startswith("mw:") for s in session.context.init_scripts)
    assert "PublicKeyCredential" in session.context.init_scripts[0]
    assert "main_world_eval" not in BrowserSession(Settings())._launch_overrides


class FrameUnknownRequest(FakeRequest):
    @property
    def frame(self):
        raise RuntimeError("frame not available")

    @frame.setter
    def frame(self, _value):
        pass


async def test_redirect_with_unknown_frame_fails_closed():
    session, verifier = controlled()
    await session.begin_login()
    popup = await session.context.new_page()
    session._on_request(FrameUnknownRequest(None, "https://evil.example/landing"))
    await settle()
    status = session.status()
    assert (status["auth"], status["reason"]) == ("unknown", "login_tab_left_allowlist")
    assert popup.closed and session.context.pages == [session._keeper] and verifier.pending == []


async def test_tool_page_counts_as_open_until_its_close_finishes():
    session = await ok_session()
    closing = asyncio.Event()
    done = asyncio.Event()

    async def tool():
        async with session.page() as page:
            original = page.close

            async def slow_close():
                closing.set()
                await asyncio.sleep(0.1)
                await original()

            page.close = slow_close
        done.set()

    task = asyncio.create_task(tool())
    await closing.wait()
    assert session._open_pages == 1  # still counted while the close is in progress
    await session.begin_login(wait=False)
    await asyncio.sleep(0.05)
    assert session.login_page is None  # the login tab waits for the close to finish
    await task
    await asyncio.sleep(0.1)
    assert session._open_pages == 0 and session.status()["login_tab_open"] is True
