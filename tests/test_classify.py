"""Classification of synthetic probe results (what the in-page script returns)."""

import pytest

from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.taobao import ItemRef, classify_blocked, classify_detail, classify_search

REF = ItemRef("600000000001")
URL = REF.url


def detail_probe(**over):
    probe = {
        "url": URL + "&spm=x",
        "detail": {
            "title": "合成商品",
            "price_text": "¥10",
            "image": "//img.alicdn.com/a.jpg",
            "shop": "合成店",
            "canonical": URL,
            "og_url": "",
            "variants": [{"name": "颜色", "values": [{"label": "红", "disabled": False}, {"label": 5}]}],
            "review_count_text": "100+",
            "review_snippets": ["好", 7, ""],
        },
    }
    probe.update(over)
    return probe


def status_of(fn, *args):
    with pytest.raises(ShopLensError) as exc:
        fn(*args)
    return exc.value.status, exc.value.reason


def test_detail_ok_is_verified_and_sanitized():
    out = classify_detail(detail_probe(), REF)
    assert out["verified"] and out["item_id"] == REF.item_id
    assert out["canonical_url"] == URL
    assert out["price"]["amount"] == "10.00"
    assert out["image_url"] == "https://img.alicdn.com/a.jpg"
    assert out["variants"] == [{"name": "颜色", "values": [{"label": "红", "disabled": False}]}]
    assert out["reviews"] == {"count_text": "100+", "snippets": ["好"]}
    assert out["verification"]["canonical_link"] == "match"


def test_tmall_redirect_with_same_id_is_ok():
    out = classify_detail(detail_probe(url="https://detail.tmall.com/item.htm?id=600000000001"), REF)
    assert out["canonical_url"] == "https://detail.tmall.com/item.htm?id=600000000001"


@pytest.mark.parametrize(
    ("over", "expected"),
    [
        ({"url": "https://item.taobao.com/item.htm?id=600000000002"}, ("unknown", "final_item_id_mismatch")),
        ({"url": "https://evil.example/item.htm?id=600000000001"}, ("unknown", "final_url_not_product")),
        ({"url": 5}, ("unknown", "final_url_not_product")),
        ({"challenge_strong": True}, ("challenge", "challenge_detected")),
        ({"detail": None}, ("unknown", "product_content_not_found")),
        ({"detail": None, "unavailable": True}, ("unavailable", "unavailable_marker")),
        ({"detail": None, "login_text": True}, ("login_required", "login_prompt")),
        ({"detail": None, "challenge_text": True}, ("challenge", "challenge_text")),
        ({"unavailable": True}, ("unavailable", "unavailable_marker")),
        ({"detail": {"title": "\u200b \n"}}, ("unknown", "product_content_not_found")),
        ({"detail": "<script>"}, ("unknown", "product_content_not_found")),
    ],
)
def test_detail_failures_never_succeed(over, expected):
    assert status_of(classify_detail, detail_probe(**over), REF) == expected


def test_canonical_naming_other_item_is_rejected():
    probe = detail_probe()
    probe["detail"]["canonical"] = "https://item.taobao.com/item.htm?id=600000000777"
    assert status_of(classify_detail, probe, REF) == ("unknown", "page_names_other_item")


def test_truthy_non_bool_flags_are_ignored():
    out = classify_detail(detail_probe(challenge_strong="yes", unavailable=1), REF)
    assert out["status"] == "ok"


def test_search_ok_empty_unknown():
    items = [
        {"href": "https://item.taobao.com/item.htm?id=600000000001&spm=1", "title": "A", "price_text": "¥1"},
        {"href": "https://item.taobao.com/item.htm?id=600000000001", "title": "dup"},
        {"href": "https://evil.example/item.htm?id=600000000005", "title": "bad"},
        {"href": "https://detail.tmall.com/item.htm?id=600000000002", "title": ""},
        {"href": "https://detail.tmall.com/item.htm?id=600000000003", "title": "C", "shop": "s"},
        "junk",
    ]
    out = classify_search({"search": {"items": items}}, 10)
    assert [c["item_id"] for c in out["candidates"]] == ["600000000001", "600000000003"]
    assert all(c["verified"] is False for c in out["candidates"])
    assert classify_search({"search": {"items": items}}, 1)["count"] == 1
    assert classify_search({"empty": True, "search": {"items": []}}, 5)["status"] == "empty"
    assert status_of(classify_search, {"search": {"items": []}}, 5) == ("unknown", "no_candidates_no_empty_marker")
    assert status_of(classify_search, {"login_overlay": True}, 5)[0] == "login_required"
    assert status_of(classify_search, {"challenge_strong": True, "empty": True}, 5)[0] == "challenge"


def test_blocked_categories_priority():
    assert status_of(classify_blocked, ["offsite", "login"]) == ("login_required", "redirect_login")
    assert status_of(classify_blocked, ["login", "challenge"]) == ("challenge", "redirect_challenge")
    assert status_of(classify_blocked, ["offsite"]) == ("unknown", "redirect_offsite_blocked")
    classify_blocked([])


def test_blocking_login_modal_refuses_detail_even_with_title():
    assert status_of(classify_detail, detail_probe(login_overlay=True, login_blocking=True), REF) == (
        "login_required", "login_modal_blocks_product")
