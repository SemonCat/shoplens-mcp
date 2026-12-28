"""A verify() call that arrives while a cancelled check is still unwinding (fake browser, offline).

The cleanup barrier holds the cancelled check inside its page close, which is exactly
where a new caller used to join the dying task and receive its CancelledError.
"""

import asyncio

import pytest

from shoplens_mcp.config import Settings
from shoplens_mcp.interactive import InteractiveSession
from test_interactive_session import install_fake_launch, logged_in
from test_verify_strict import Stub


class BarrierStub(Stub):
    """A verification read that blocks, and whose page close blocks until released."""

    def __init__(self, session):
        super().__init__(session)
        self.read_started = asyncio.Event()
        self.closing = asyncio.Event()
        self.release_close = asyncio.Event()
        self.block = False

    async def _search(self, query, limit):
        if not self.block:
            return await super()._search(query, limit)
        async with self.session.page() as page:
            real_close = page.close

            async def barrier_close():
                self.closing.set()  # the cancelled check is now unwinding
                await self.release_close.wait()
                await real_close()

            page.close = barrier_close
            self.read_started.set()
            await asyncio.Event().wait()  # never finishes on its own


async def setup():
    session = InteractiveSession(Settings(call_timeout_s=5))
    install_fake_launch(session)
    stub = BarrierStub(session)
    assert (await logged_in(session))["auth"] == "logged_in"
    stub.block = True
    return session, stub


async def cancel_last_waiter(session, stub):
    waiter = asyncio.create_task(session.verify())
    await stub.read_started.wait()
    waiter.cancel()
    await asyncio.wait_for(stub.closing.wait(), 5)  # the check is stuck in its page close
    return waiter


async def test_caller_during_unwind_gets_a_status_not_the_cancellation():
    session, stub = await setup()
    waiter = await cancel_last_waiter(session, stub)
    dying = session._verify_task
    assert not dying.done() and dying.cancelling()

    late = await asyncio.wait_for(session.verify(), 2)  # used to raise CancelledError
    assert late["ok"] is True and late["auth"] in ("verifying", "logged_in")
    assert session._verify_task is dying  # it did not join or replace the dying check

    stub.release_close.set()
    with pytest.raises(asyncio.CancelledError):
        await waiter  # the leaving caller keeps its own cancellation
    assert session._verify_task.done()
    status = session.status()
    assert status["auth"] == "logged_in" and status["verified_live"] is True  # previous state restored

    stub.block = False
    assert (await asyncio.wait_for(session.verify(), 5))["auth"] == "logged_in"  # a fresh check runs
    await session.close()


async def test_close_during_unwind_ends_the_check_and_its_waiters_promptly():
    session, stub = await setup()
    waiter = await cancel_last_waiter(session, stub)
    late = asyncio.create_task(session.verify())
    generation = session._gen

    closing = asyncio.create_task(session.close())
    await asyncio.sleep(0.05)
    stub.release_close.set()  # let the page close finish so teardown can complete
    await asyncio.wait_for(closing, 5)

    results = await asyncio.wait_for(asyncio.gather(waiter, late, return_exceptions=True), 2)
    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[1], dict) and results[1]["ok"] is True
    assert session._verify_task.done() and session._verify_waiters == 0
    status = session.status()
    assert (status["auth"], status["reason"], status["verified_live"]) == ("stopped", "session_closed", False)
    assert session._gen > generation  # close bumped the generation
    assert not session._tasks


async def test_close_with_live_waiters_cancels_the_check_and_returns_promptly():
    session, stub = await setup()
    waiters = [asyncio.create_task(session.verify()) for _ in range(2)]
    await stub.read_started.wait()
    stub.release_close.set()
    await asyncio.wait_for(session.close(), 5)
    await asyncio.wait_for(asyncio.gather(*waiters, return_exceptions=True), 2)
    assert session._verify_task.done()
    assert session.status()["auth"] == "stopped"
