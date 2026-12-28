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
