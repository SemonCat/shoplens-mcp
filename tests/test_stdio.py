"""Talk to the real console entry point over stdio with the official MCP client.

No browser is launched: only offline paths (input rejection, offline login check)
are exercised. A protocol error here would mean something wrote to stdout.
"""

import json
import os
import shutil
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _server(tmp_path: Path) -> StdioServerParameters:
    exe = shutil.which("shoplens-mcp", path=str(Path(sys.executable).parent))
    assert exe, "console entry point not installed"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "SHOPLENS_BROWSER_PATH": str(tmp_path / "no-browser"),  # any launch would fail loudly
    }
    return StdioServerParameters(command=exe, args=[], env=env)


async def test_stdio_tools_and_offline_calls(tmp_path):
    async with stdio_client(_server(tmp_path)) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.serverInfo.name == "shoplens"
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert set(tools) == {"check_login", "search_products", "get_product_detail", "take_screenshot"}
        for tool in tools.values():
            a = tool.annotations
            assert a.readOnlyHint is True and a.destructiveHint is False and a.idempotentHint is True

        res = await session.call_tool("check_login", {})
        assert not res.isError
        assert res.structuredContent["state"] == "missing"

        res = await session.call_tool("get_product_detail", {"item": "https://evil.example/item.htm?id=600000000001"})
        assert res.isError and res.structuredContent["status"] == "invalid_input"
        assert "evil" not in json.dumps(res.structuredContent)

        res = await session.call_tool("take_screenshot", {"item": "file:///etc/passwd"})
        assert res.isError and res.structuredContent["status"] == "invalid_input"
        assert all(c.type == "text" for c in res.content)

        res = await session.call_tool("search_products", {"query": "a\u202eb", "limit": 5})
        assert res.isError and res.structuredContent["status"] == "invalid_input"

        res = await session.call_tool("search_products", {"query": "合成", "limit": 50})
        assert res.isError and res.structuredContent["status"] == "invalid_input"

        # A valid request needs the browser; the bogus path must surface as browser_unavailable.
        res = await session.call_tool("get_product_detail", {"item": "600000000001"})
        assert res.isError and res.structuredContent["status"] == "browser_unavailable"
        assert str(tmp_path) not in json.dumps(res.structuredContent)
