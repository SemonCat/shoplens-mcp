"""MCP stdio client against the server process while it drives the (offline) browser."""

import base64
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from shoplens_mcp.config import resolve_browser_executable
from shoplens_mcp.errors import ShopLensError

try:
    resolve_browser_executable()
    HAVE_BROWSER = True
except ShopLensError:
    HAVE_BROWSER = False

pytestmark = [pytest.mark.browser, pytest.mark.skipif(not HAVE_BROWSER, reason="no local Camoucat binary")]


async def test_stdio_with_browser(tmp_path):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SHOPLENS_BROWSER_PATH", "CAMOUCAT_EXECUTABLE_PATH")}
    script = Path(__file__).parent / "stdio_offline_server.py"
    params = StdioServerParameters(command=sys.executable, args=[str(script), str(tmp_path / "none.json")], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        res = await session.call_tool("get_product_detail", {"item": "600000000001"})
        assert not res.isError and res.structuredContent["verified"] is True

        res = await session.call_tool("search_products", {"query": "合成测试", "limit": 5})
        assert res.structuredContent["count"] == 2

        res = await session.call_tool("take_screenshot", {"item": "600000000001"})
        assert not res.isError
        image = next(c for c in res.content if c.type == "image")
        assert image.mimeType == "image/jpeg" and base64.b64decode(image.data)[:2] == b"\xff\xd8"

        res = await session.call_tool("get_product_detail", {"item": "600000000003"})
        assert res.isError and res.structuredContent["status"] == "login_required"
