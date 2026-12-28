"""`serve --interactive` confined to the synthetic offline site, with a simulated human.

Used by test_stdio_interactive.py only. The browser start is slowed down on
purpose so the test can prove the MCP handshake does not wait for it. The
"human" acts in the login tab inside this process, as a person would in the
window; nothing reaches the server over stdin except MCP messages.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import test_interactive_browser as fx  # noqa: E402

from shoplens_mcp import server  # noqa: E402
from shoplens_mcp.taobao import TaobaoProvider  # noqa: E402

HUMANS: list[asyncio.Task] = []


async def human(session):
    while True:
        page = session.login_page
        if page is None:
            await asyncio.sleep(0.1)
            continue
        await asyncio.sleep(3)  # the client probes the tools while the login tab is open
        try:
            await fx.human_login(page)
        except Exception:
            await asyncio.sleep(0.5)


async def slow_hook(context):
    await fx.offline_hook(context)
    HUMANS.append(asyncio.get_running_loop().create_task(human(session)))
    await asyncio.sleep(6)


session = fx.make_session(slow_hook)
server._provider = TaobaoProvider(session)
server.serve(interactive=True)
