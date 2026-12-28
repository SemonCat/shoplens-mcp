"""Taobao App deep links (app_url): built only from validated item IDs, never accepted as input."""

import json

import pytest

from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.server import _ok
from shoplens_mcp.taobao import (
    ItemRef,
    classify_detail,
    classify_search,
    is_allowed_main_url,
    is_login_nav_allowed,
    parse_final_item_url,
    parse_item,
    screenshot_meta,
    taobao_app_url,
)

APP = "taobao://item.taobao.com/item.htm?id="


def test_app_url_form():
    assert taobao_app_url("600000000001") == APP + "600000000001"
    assert ItemRef("600000000001").app_url == APP + "600000000001"
    # Tmall products use the same Taobao form with their (shared) item ID.
    tmall = ItemRef("600000000002", "detail.tmall.com")
    assert tmall.app_url == APP + "600000000002"
    assert tmall.url == "https://detail.tmall.com/item.htm?id=600000000002"  # HTTPS form unchanged
    for host, path in (("chaoshi.detail.tmall.com", "/item.htm"), ("detail.tmall.hk", "/hk/item.htm")):
        assert ItemRef("600000000003", host, path).app_url == APP + "600000000003"


@pytest.mark.parametrize(
    "bad",
    [None, 600000000001, "", "abc", "12345", "0600000000001", "1" * 21, "600000000001&spm=x",
     "600000000001\n", " 600000000001", "600000000001#x", "６００００００００００１", "-600000000001"],
)
def test_app_url_rejects_anything_but_a_validated_id(bad):
    with pytest.raises(ValueError):
        taobao_app_url(bad)


@pytest.mark.parametrize(
    "link",
    [
        "taobao://item.taobao.com/item.htm?id=600000000001",
        "TAOBAO://item.taobao.com/item.htm?id=600000000001",
        "taobao:item.taobao.com/item.htm?id=600000000001",
        "tbopen://m.taobao.com/tbopen/index.html?action=ali.open.nav&h5Url=https%3A%2F%2Fitem.taobao.com",
        "tmall://page.tm/itemDetail?id=600000000001",
        "intent://item.taobao.com/item.htm?id=600000000001#Intent;scheme=taobao;end",
    ],
)
def test_app_links_are_never_tool_inputs_or_navigation_targets(link):
    with pytest.raises(ShopLensError) as exc:
        parse_item(link)
    assert exc.value.status == "invalid_input" and "taobao://" not in json.dumps(exc.value.to_dict())
    assert parse_final_item_url(link) is None
    assert not is_allowed_main_url(link) and not is_login_nav_allowed(link)


def test_search_candidates_carry_app_url_and_keep_https_url():
    items = [
        {"href": "https://item.taobao.com/item.htm?id=600000000001&spm=a.b&ali_trackid=x", "title": "A"},
        {"href": "https://detail.tmall.com/item.htm?id=600000000002&skuId=9", "title": "B"},
    ]
    a, b = classify_search({"search": {"items": items}}, 5)["candidates"]
    assert a["url"] == "https://item.taobao.com/item.htm?id=600000000001"
    assert a["app_url"] == APP + "600000000001"  # no tracking or other parameters
    assert b["url"] == "https://detail.tmall.com/item.htm?id=600000000002"
    assert b["app_url"] == APP + "600000000002"
    assert a["verified"] is False and b["verified"] is False


def tmall_probe():
    url = "https://detail.tmall.com/item.htm?id=600000000002"
    return {"url": url + "&spm=x", "detail": {"title": "合成天猫商品", "price_text": "¥9.90", "image": "",
                                               "shop": "合成店", "canonical": url, "og_url": ""}}


def test_verified_detail_and_screenshot_meta_carry_app_url():
    ref = parse_item("https://detail.tmall.com/item.htm?id=600000000002")
    out = classify_detail(tmall_probe(), ref)
    assert out["canonical_url"] == "https://detail.tmall.com/item.htm?id=600000000002"
    assert out["app_url"] == APP + "600000000002"
    assert out["verified"] is True and out["verification"]["final_url_item_id_match"] is True
    meta = screenshot_meta(out, 400.4, 300.6)
    assert (meta["canonical_url"], meta["app_url"]) == (out["canonical_url"], out["app_url"])
    assert meta["crop"] == {"width": 400, "height": 301}


def test_app_url_in_json_text_matches_structured_output():
    out = classify_detail(tmall_probe(), ItemRef("600000000002", "detail.tmall.com"))
    res = _ok(out)
    assert json.loads(res.content[0].text) == res.structuredContent
    assert res.structuredContent["app_url"] == APP + "600000000002"


def test_failures_carry_no_app_url():
    probe = tmall_probe()
    probe["url"] = "https://detail.tmall.com/item.htm?id=600000000999"
    with pytest.raises(ShopLensError) as exc:
        classify_detail(probe, ItemRef("600000000002", "detail.tmall.com"))
    assert "app_url" not in exc.value.to_dict()
