"""app_url in actual MCP stdio output (JSON text and structured content), with no browser."""

import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

APP = "taobao://item.taobao.com/item.htm?id="


def text_json(res):
    return json.loads(next(c for c in res.content if c.type == "text").text)


async def test_stdio_outputs_carry_app_url_and_https_fallback(tmp_path):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    script = Path(__file__).parent / "stdio_stub_server.py"
    params = StdioServerParameters(command=sys.executable, args=[str(script)], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        init = await s.initialize()
        assert "app_url" in init.instructions and "HTTPS" in init.instructions
        tools = {t.name: t for t in (await s.list_tools()).tools}
        assert set(tools) == {"check_login", "search_products", "get_product_detail", "take_screenshot"}
        assert "app_url" in tools["search_products"].description

        res = await s.call_tool("search_products", {"query": "合成", "limit": 5})
        assert not res.isError and text_json(res) == res.structuredContent
        a, b = res.structuredContent["candidates"]
        assert (a["url"], a["app_url"]) == ("https://item.taobao.com/item.htm?id=600000000001", APP + "600000000001")
        assert (b["url"], b["app_url"]) == ("https://detail.tmall.com/item.htm?id=600000000002", APP + "600000000002")

        # Tool calls use the HTTPS url; the Tmall host is kept and the App link uses the same item ID.
        res = await s.call_tool("get_product_detail", {"item": b["url"]})
        assert not res.isError and text_json(res) == res.structuredContent
        assert res.structuredContent["canonical_url"] == b["url"] and res.structuredContent["app_url"] == b["app_url"]

        res = await s.call_tool("take_screenshot", {"item": b["url"]})
        assert not res.isError and res.structuredContent == text_json(res)
        assert res.structuredContent["app_url"] == b["app_url"]
        assert [c.type for c in res.content] == ["image", "text"]

        for tool in ("get_product_detail", "take_screenshot"):
            res = await s.call_tool(tool, {"item": b["app_url"]})  # App links are output only
            assert res.isError and res.structuredContent["status"] == "invalid_input"
            assert "taobao://" not in json.dumps(res.structuredContent)
