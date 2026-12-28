"""The real stdio server with a browserless stub provider (used by test_stdio_app_links.py).

The stub feeds synthetic probe results through the real input parsing,
classification and screenshot metadata, so MCP output shapes are tested
without a browser or network.
"""

from shoplens_mcp import server
from shoplens_mcp.taobao import (
    classify_detail,
    classify_search,
    parse_item,
    screenshot_meta,
    validate_limit,
    validate_query,
)

JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")
SEARCH_PROBE = {"search": {"items": [
    {"href": "https://item.taobao.com/item.htm?id=600000000001&spm=a.b", "title": "合成商品 A", "price_text": "¥1"},
    {"href": "https://detail.tmall.com/item.htm?id=600000000002&ali_trackid=x", "title": "合成商品 B"},
]}}


def detail_probe(ref):
    return {"url": ref.url, "detail": {"title": "合成商品", "price_text": "¥9.90", "image": "", "shop": "合成店",
                                       "canonical": ref.url, "og_url": ""}}


class _Session:
    async def close(self):
        pass


class StubProvider:
    session = _Session()

    async def check_login(self, verify=False):
        return {"ok": True, "logged_in": False, "state": "missing", "verified_live": False}

    async def search(self, query, limit=10):
        validate_query(query)
        return classify_search(SEARCH_PROBE, validate_limit(limit))

    async def detail(self, item):
        ref = parse_item(item)
        return classify_detail(detail_probe(ref), ref)

    async def screenshot(self, item):
        ref = parse_item(item)
        return JPEG, screenshot_meta(classify_detail(detail_probe(ref), ref), 400, 300)


server._provider = StubProvider()
server.serve()
