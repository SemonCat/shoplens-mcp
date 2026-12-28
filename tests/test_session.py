"""BrowserSession lifecycle with a fake browser: no real browser, network or state."""

import asyncio
import os

from shoplens_mcp.browser import BrowserSession
from shoplens_mcp.config import Settings


class FakePage:
    def __init__(self, ctx):
        self.ctx = ctx

    async def close(self):
        self.ctx.pages.remove(self)


class FakeContext:
    def __init__(self):
        self.pages = []

    async def new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        return page


class FakeBrowser:
    def is_connected(self):
        return True


class FakeManager:
    def __init__(self, log):
        self.log = log

    async def __aexit__(self, *args):
        self.log.append("exit-start")
        await asyncio.sleep(0.2)
        self.log.append("exit-done")


def fake_session(tmp_path, **settings):
    session = BrowserSession(Settings(**settings), state_file=tmp_path / "state.json")
    session.launches = 0
    session.log = []

    async def launch():
        session.launches += 1
        session._manager, session._browser, session._context = FakeManager(session.log), FakeBrowser(), FakeContext()
        return session._context

    session._launch = launch
    return session


async def test_new_login_state_is_picked_up_without_restart(tmp_path):
    session = fake_session(tmp_path)
    state = tmp_path / "state.json"
    state.write_text('{"cookies": []}')
    await session._ensure_context()
    await session._ensure_context()
    assert session.launches == 1
    state.write_text('{"cookies": [], "origins": []}')  # what `shoplens-mcp login` does
    os.utime(state, ns=(1, 1))
    await session._ensure_context()
    assert session.launches == 2


async def test_state_change_waits_for_open_pages(tmp_path):
    session = fake_session(tmp_path)
    (tmp_path / "state.json").write_text("{}")
    ctx = await session._ensure_context()
    ctx.pages.append(object())  # another call still has a page open
    (tmp_path / "state.json").write_text('{"x": 1}')
    await session._ensure_context()
    assert session.launches == 1


async def test_idle_teardown_is_not_abandoned_by_a_new_call(tmp_path):
    session = fake_session(tmp_path, idle_close_s=0.05)
    async with session.page():
        pass
    await asyncio.sleep(0.12)  # idle teardown has started and is inside __aexit__
    assert session.log == ["exit-start"]
    async with session.page():
        pass
    assert session.log == ["exit-start", "exit-done"]
    assert session.launches == 2
    await session.close()
