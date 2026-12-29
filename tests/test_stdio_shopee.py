"""`shoplens-mcp --platform shopee` over stdio with the official MCP client; no browser, no network.

The default (no flag) must stay the Taobao server.
"""

import json
import os
import shutil
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _server(tmp_path: Path, args: list[str]) -> StdioServerParameters:
    exe = shutil.which("shoplens-mcp", path=str(Path(sys.executable).parent))
    assert exe, "console entry point not installed"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "SHOPLENS_BROWSER_PATH": str(tmp_path / "no-browser"),  # any launch would fail loudly
    }
    return StdioServerParameters(command=exe, args=args, env=env)


async def test_shopee_server_over_stdio(tmp_path):
    async with stdio_client(_server(tmp_path, ["serve", "--platform", "shopee"])) as (read, write), \
            ClientSession(read, write) as session:
        init = await session.initialize()
        assert "蝦皮台灣" in init.instructions and "taobao://" not in init.instructions
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert set(tools) == {"check_login", "search_products", "get_product_detail", "take_screenshot"}
        assert all("蝦皮" in t.description and t.annotations.readOnlyHint is True for t in tools.values())
        assert "shopee.tw" in tools["get_product_detail"].inputSchema["properties"]["item"]["description"]

        res = await session.call_tool("check_login", {})
        assert not res.isError and res.structuredContent["state"] == "missing"
        assert "--platform shopee" in res.structuredContent["message"]

        for bad in ("7890001", "https://item.taobao.com/item.htm?id=600000000001",
                    "https://shopee.sg/x-i.123456.7890001", "shopeetw://product/123456/7890001"):
            res = await session.call_tool("get_product_detail", {"item": bad})
            assert res.isError and res.structuredContent["status"] == "invalid_input"
            assert "shopee.tw" in res.structuredContent["message"]
            assert bad not in json.dumps(res.structuredContent, ensure_ascii=False)  # input is never echoed

        res = await session.call_tool("take_screenshot", {"item": "https://shopee.tw/x-i.123456.7890001?sp_atk=x"})
        assert res.isError and res.structuredContent["status"] == "browser_unavailable"
        assert str(tmp_path) not in json.dumps(res.structuredContent)
    assert not (tmp_path / "state" / "shoplens-mcp" / "taobao-storage-state.json").exists()


async def test_default_server_is_still_taobao(tmp_path):
    async with stdio_client(_server(tmp_path, [])) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.instructions.startswith("ShopLens 唯讀查詢淘寶/天貓")
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert tools["search_products"].annotations.title == "搜尋淘寶商品"
        res = await session.call_tool("get_product_detail", {"item": "https://shopee.tw/product/123456/7890001"})
        assert res.isError and res.structuredContent["status"] == "invalid_input"
        assert "淘寶" in res.structuredContent["message"]
