"""MCP stdio client against `serve --interactive` (offline synthetic site, simulated human)."""

import asyncio
import base64
import os
import sys
import time
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_browser_dom import EXE

pytestmark = [pytest.mark.browser, pytest.mark.skipif(EXE is None, reason="no local Camoucat binary")]


async def wait_auth(session, wanted, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = await session.call_tool("check_login", {})
        if res.structuredContent["auth"] == wanted:
            return res.structuredContent
        await asyncio.sleep(0.3)
    raise AssertionError(f"auth never became {wanted}: {res.structuredContent}")


async def test_interactive_mcp_handshake_login_and_tools():
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SHOPLENS_BROWSER_PATH", "CAMOUCAT_EXECUTABLE_PATH")}
    script = Path(__file__).parent / "stdio_interactive_server.py"
    params = StdioServerParameters(command=sys.executable, args=[str(script)], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        started = time.monotonic()
        await s.initialize()
        assert time.monotonic() - started < 6
        # The browser start takes over 6 s here: the handshake did not wait for it.
        assert (await s.call_tool("check_login", {})).structuredContent["auth"] == "starting"

        tools = {t.name: t for t in (await s.list_tools()).tools}
        assert set(tools) == {"check_login", "search_products", "get_product_detail", "take_screenshot", "start_login"}
        assert tools["start_login"].annotations.readOnlyHint is False
        assert tools["search_products"].annotations.readOnlyHint is True

        res = await s.call_tool("search_products", {"query": "合成卡片", "limit": 5})
        assert res.isError and res.structuredContent["status"] == "login_in_progress"
        await wait_auth(s, "login_in_progress")
        res = await s.call_tool("get_product_detail", {"item": "600000000201"})
        assert res.isError and res.structuredContent["reason"] == "login_tab_open"

        status = await wait_auth(s, "logged_in")
        assert status["logged_in"] is True and status["verified_live"] is True
        res = await s.call_tool("search_products", {"query": "合成卡片", "limit": 5})
        first = res.structuredContent["candidates"][0]
        res = await s.call_tool("get_product_detail", {"item": first["url"]})
        assert not res.isError and res.structuredContent["item_id"] == first["item_id"]
        res = await s.call_tool("take_screenshot", {"item": first["url"]})
        image = next(c for c in res.content if c.type == "image")
        assert base64.b64decode(image.data)[:2] == b"\xff\xd8"

        # Explicit same-session retry.
        res = await s.call_tool("start_login", {})
        assert not res.isError and res.structuredContent["auth"] == "login_in_progress"
        res = await s.call_tool("search_products", {"query": "合成卡片", "limit": 5})
        assert res.structuredContent["status"] == "login_in_progress"
        await wait_auth(s, "logged_in")
