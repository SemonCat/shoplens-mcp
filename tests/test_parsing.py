import pytest

from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.taobao import (
    categorize_blocked,
    clean_image_url,
    clean_text,
    is_allowed_main_url,
    parse_final_item_url,
    parse_item,
    parse_price,
    search_url,
    validate_limit,
    validate_query,
)


@pytest.mark.parametrize(
    ("value", "url"),
    [
        ("600000000001", "https://item.taobao.com/item.htm?id=600000000001"),
        ("  600000000001 ", "https://item.taobao.com/item.htm?id=600000000001"),
        (
            "https://item.taobao.com/item.htm?spm=a1z10&id=600000000001&ns=1#detail",
            "https://item.taobao.com/item.htm?id=600000000001",
        ),
        ("http://item.taobao.com/item.htm?id=600000000001", "https://item.taobao.com/item.htm?id=600000000001"),
        ("https://detail.tmall.com/item.htm?id=600000000002&skuId=9", "https://detail.tmall.com/item.htm?id=600000000002"),
        ("https://DETAIL.TMALL.COM/item.htm?id=600000000002", "https://detail.tmall.com/item.htm?id=600000000002"),
        ("https://item.taobao.com/item.htm?id=600000000001&id=600000000001", "https://item.taobao.com/item.htm?id=600000000001"),
    ],
)
def test_parse_item_accepts_and_rebuilds(value, url):
    assert parse_item(value).url == url


@pytest.mark.parametrize(
    "value",
    [
        None, 600000000001, "", "abc", "12345", "0600000000001", "1" * 25,
        "https://evil.example/item.htm?id=600000000001",
        "https://item.taobao.com.evil.example/item.htm?id=600000000001",
        "https://evil.example/?u=https://item.taobao.com/item.htm?id=600000000001",
        "https://user:pw@item.taobao.com/item.htm?id=600000000001",
        "https://item.taobao.com:8443/item.htm?id=600000000001",
        "https://item.taobao.com./item.htm?id=600000000001",
        "https://item.taobao.com/item.htm",
        "https://item.taobao.com/item.htm?id=abc",
        "https://item.taobao.com/item.htm?id=600000000001&id=600000000002",
        "https://item.taobao.com/other.htm?id=600000000001",
        "https://item.taobao.com/item.htm/../x?id=600000000001",
        "https://s.taobao.com/search?q=x",
        "https://world.taobao.com/item/600000000001.htm",
        "ftp://item.taobao.com/item.htm?id=600000000001",
        "javascript:alert(1)//item.taobao.com/item.htm?id=600000000001",
        "file:///etc/passwd",
        "//item.taobao.com/item.htm?id=600000000001",
        "https://item.taobao.com/item.htm?id=600000000001 https://evil.example",
        "https://item.taobao.com\\@evil.example/item.htm?id=600000000001",
        "https://item.taobao.com/item.htm?\nid=600000000001",
        "https://item.taobao.com/item.htm?id=%36%30%30",
        "https://xn--item-taobao.com/item.htm?id=600000000001",
        "https://item.taobao.com/item.htm?id=" + "1" * 3000,
    ],
)
def test_parse_item_rejects(value):
    with pytest.raises(ShopLensError) as exc:
        parse_item(value)
    assert exc.value.status == "invalid_input"
    # Error text never echoes the input.
    assert "evil" not in str(exc.value.to_dict())


def test_final_url_accepts_known_redirect_hosts_only():
    assert parse_final_item_url("https://detail.tmall.hk/hk/item.htm?id=600000000001").item_id == "600000000001"
    assert parse_final_item_url("https://chaoshi.detail.tmall.com/item.htm?id=600000000001")
    assert parse_final_item_url("http://item.taobao.com/item.htm?id=600000000001") is None
    assert parse_final_item_url("https://item.taobao.com/_____tmd_____/punish?id=600000000001") is None


def test_navigation_allowlist_and_categories():
    assert is_allowed_main_url("https://s.taobao.com/search?q=x")
    assert is_allowed_main_url("about:blank")
    assert not is_allowed_main_url("https://www.taobao.com/")
    assert not is_allowed_main_url("https://i.taobao.com/my_itaobao")
    assert categorize_blocked("https://login.taobao.com/member/login.jhtml?redirect=x") == "login"
    assert categorize_blocked("https://item.taobao.com/_____tmd_____/punish?x5secdata=1") == "challenge"
    assert categorize_blocked("https://sec.taobao.com/query.htm") == "challenge"
    assert categorize_blocked("https://item.taobao.com/error/noitem.htm") == "unavailable"
    assert categorize_blocked("https://evil.example/") == "offsite"
    assert categorize_blocked("::::") == "offsite"


def test_search_url_encodes_query():
    assert search_url("a&b=c #d") == "https://s.taobao.com/search?q=a%26b%3Dc%20%23d"
    assert search_url("保温杯") .startswith("https://s.taobao.com/search?q=%E4%BF%9D")


@pytest.mark.parametrize("q", [None, 3, "", "   ", "x" * 101, "a\x00b", "a\u202eb", "a\u200bb"])
def test_bad_queries(q):
    with pytest.raises(ShopLensError):
        validate_query(q)


def test_query_whitespace_normalized():
    assert validate_query("  保温杯 \t 500ml ") == "保温杯 500ml"


@pytest.mark.parametrize("n", [0, 21, -1, True, "5", 2.5, None])
def test_bad_limits(n):
    with pytest.raises(ShopLensError):
        validate_limit(n)


def test_clean_text_strips_controls_and_bidi():
    assert clean_text("a\u202eb\u200b c\n\n d") == "a b c d"
    assert clean_text(None) is None
    assert clean_text("   ") is None
    assert len(clean_text("x" * 1000, 10)) == 10


def test_image_urls():
    assert clean_image_url("//img.alicdn.com/a/b.jpg?x=1#y") == "https://img.alicdn.com/a/b.jpg"
    assert clean_image_url("https://gw.alicdn.com/a.png") == "https://gw.alicdn.com/a.png"
    for bad in ("data:image/png;base64,AA", "https://evil.example/a.png", "https://alicdn.com.evil.example/a.png",
                "javascript:x", "https://img.alicdn.com/a b.png", None, "https://u@img.alicdn.com/a.png"):
        assert clean_image_url(bad) is None


@pytest.mark.parametrize(
    ("text", "amount", "amount_max", "currency"),
    [
        ("¥39.90", "39.90", None, "CNY"),
        ("￥ 1,299", "1299.00", None, "CNY"),
        ("199.00-259.00", "199.00", "259.00", None),
        ("¥199 - ¥259", "199.00", "259.00", "CNY"),
        ("NT$ 450", "450.00", None, "TWD"),
        ("券后 ¥12.5 起", "12.50", None, "CNY"),
    ],
)
def test_parse_price(text, amount, amount_max, currency):
    p = parse_price(text)
    assert (p["amount"], p["amount_max"], p["currency"]) == (amount, amount_max, currency)


@pytest.mark.parametrize("text", [None, "", "价格待定", "¥0", "¥30-10"])
def test_parse_price_rejects(text):
    assert parse_price(text) is None


def test_parse_price_split_elements():
    p = parse_price("¥\n17\n.79\n1000+人付款")
    assert (p["amount"], p["amount_max"], p["currency"]) == ("17.79", None, "CNY")
    assert parse_price("满2件 ¥ 17 . 79")["amount"] == "17.79"


def test_clean_text_drops_all_hidden_categories():
    hidden = "\u061c\u00ad\U000e0041\U000e0042\ud800\ue000\u2066"
    assert clean_text(f"a{hidden}b") == "a b"
    assert clean_text("合成\U000e0069\U000e0067\U000e006e商品") == "合成 商品"


def test_parse_price_rmb_and_yuan_suffix():
    p = parse_price("RMB 39")
    assert (p["amount"], p["currency"]) == ("39.00", "CNY")
    assert parse_price("RM 12.50")["currency"] == "MYR"
    p = parse_price("39.9元 2件8折")
    assert (p["amount"], p["currency"]) == ("39.90", "CNY")
