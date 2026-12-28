"""Cancelled tool calls never leak page slots (fake browser; no network, state or real browser)."""

import asyncio

import anyio

from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings
from test_interactive_session import install_fake_launch

SETTINGS = Settings(max_pages=2, queue_timeout_s=0.5, call_timeout_s=5, idle_close_s=60)


def session_with_slow_close(close_delay: float) -> BrowserSession:
    session = BrowserSession(SETTINGS, use_state=False)
    install_fake_launch(session)
    session.closed_pages = 0
    real_launch = session._launch

    async def launch():
        ctx = await real_launch()
        real_new_page = ctx.new_page

        async def new_page():
            page = await real_new_page()
            real_close = page.close

            async def slow_close():
                await asyncio.sleep(close_delay)
                await real_close()
                session.closed_pages += 1

            page.close = slow_close
            return page

        ctx.new_page = new_page
        return ctx

    session._launch = launch
    return session


async def hold(session, started: asyncio.Event | None = None):
    async with session.page():
        if started is not None:
            started.set()
        await asyncio.sleep(60)


async def assert_capacity_restored(session, closed: int):
    for _ in range(100):
        if session._active == 0 and session._open_pages == 0 and not session._cleanups:
            break
        await asyncio.sleep(0.02)
    assert (session._active, session._open_pages, session._sem._value) == (0, 0, SETTINGS.max_pages)
    assert session.context.pages == [] and session.closed_pages == closed  # every tab was closed

    async def quick():
        async with session.page():
            return "ok"

    # Two calls at once, then one more: none of them is busy.
    assert await asyncio.gather(quick(), quick()) == ["ok", "ok"]
    assert await quick() == "ok"


async def test_cancel_inside_the_tool_releases_slots():
    session = session_with_slow_close(0.0)
    tasks = [asyncio.create_task(hold(session)) for _ in range(SETTINGS.max_pages)]
    await asyncio.sleep(0.05)
    assert session._sem._value == 0
    for t in tasks:
        t.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)  # the cancellation is preserved
    await assert_capacity_restored(session, SETTINGS.max_pages)


async def test_cancel_during_page_close_releases_slots_after_the_close():
    session = session_with_slow_close(0.2)

    async def quick_then_close():
        async with session.page():
            pass  # leaves at once; the slow close follows

    tasks = [asyncio.create_task(quick_then_close()) for _ in range(SETTINGS.max_pages)]
    await asyncio.sleep(0.05)  # both are now inside page.close()
    for _ in range(3):  # cancellation delivered more than once, as AnyIO does
        for t in tasks:
            t.cancel()
        await asyncio.sleep(0.01)
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    # Drain ordering: the pages still count as open until their close has finished.
    assert session._open_pages == SETTINGS.max_pages and session._sem._value == 0
    await assert_capacity_restored(session, SETTINGS.max_pages)


async def test_anyio_scope_cancellation_during_close_releases_slots():
    session = session_with_slow_close(0.2)

    async def cancelled_by_scope():
        with anyio.move_on_after(0.05):  # the MCP SDK cancels handlers through AnyIO scopes
            async with session.page():
                await asyncio.sleep(0.04)  # leave the tool just before the deadline: cancelled mid-close

    await asyncio.gather(*(cancelled_by_scope() for _ in range(SETTINGS.max_pages)))
    await assert_capacity_restored(session, SETTINGS.max_pages)


async def test_idle_close_still_scheduled_after_a_cancelled_call():
    session = session_with_slow_close(0.0)
    session.settings = Settings(max_pages=2, queue_timeout_s=0.5, idle_close_s=0.05)
    task = asyncio.create_task(hold(session))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.2)
    assert session._manager is None  # idle teardown ran once the slot was released
