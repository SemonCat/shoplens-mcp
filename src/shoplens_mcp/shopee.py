"""Shopee Taiwan (shopee.tw) provider: strict URL parsing, guarded navigation, verified extraction.

A Shopee product is identified by two IDs, the shop ID and the item ID; both are kept
through search, detail and screenshot, and every check compares both. Only shopee.tw is
supported. As for Taobao, everything read from a page is untrusted: the probe returns
plain strings and flags, and Python re-validates, sanitizes and bounds all of it.
Nothing here logs URLs, query strings, cookies or page text.

Shopee is a single-page app: content, login walls and "not found" notices can appear
without a navigation, and the URL can change through the History API. The page URL is
therefore re-checked before every read, and the probe looks for walls and notices in
the rendered DOM rather than trusting the URL alone.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote, urlsplit

from .errors import ShopLensError
from .taobao import (
    TaobaoProvider,
    _flag,
    _Guard,
    _split_allowlisted,
    clean_text,
)

HOST = "shopee.tw"
LOGIN_URL = "https://shopee.tw/buyer/login"
SEARCH_PATH = "/search"
IMAGE_HOSTS = ("cf.shopee.tw",)
IMAGE_HOST_SUFFIXES = ("img.susercontent.com",)
# Cookies whose presence (with a real value) suggests a saved login. Never proof of one.
AUTH_COOKIES = frozenset({"SPC_EC", "SPC_ST"})
LOGIN_PROBE_QUERY = "手機殼"
PUBLIC_SIGNED_OUT_MESSAGE = ("線上驗證未通過：蝦皮商品頁未登入也能公開瀏覽，這次讀取成功，但頁首顯示登入／註冊連結（未登入）。"
                             "這不代表讀取商品需要登入。")
ACCOUNT_UNKNOWN_MESSAGE = "無法確認登入：蝦皮商品頁讀取成功，但頁首看不出是否已登入，因此不判定為已登入。"

_SHOP_ID = r"[1-9][0-9]{2,14}"
_ITEM_ID = r"[1-9][0-9]{2,19}"
_PRODUCT_PATH = re.compile(rf"/product/(?P<shop>{_SHOP_ID})/(?P<item>{_ITEM_ID})")
# "/<slug>-i.<shopid>.<itemid>"; the slug is untrusted display text and is discarded.
_SLUG_PATH = re.compile(rf"/(?P<slug>[^/?#]{{0,600}})-i\.(?P<shop>{_SHOP_ID})\.(?P<item>{_ITEM_ID})")


def _ids_from_path(path: str) -> tuple[str, str] | None:
    m = _PRODUCT_PATH.fullmatch(path) or _SLUG_PATH.fullmatch(path)
    return (m.group("shop"), m.group("item")) if m else None


def shopee_app_url(shop_id: object, item_id: object) -> str:
    """HTTPS product link on shopee.tw, built only from validated IDs.

    shopee.tw product URLs are the links Shopee's app registers for (universal link /
    app link): on a device with the app it may open there, otherwise the web page opens.
    No custom URL scheme is ever produced or accepted.
    """
    if not (isinstance(shop_id, str) and re.fullmatch(_SHOP_ID, shop_id)
            and isinstance(item_id, str) and re.fullmatch(_ITEM_ID, item_id)):
        raise ValueError("invalid shopee ids")
    return f"https://{HOST}/product/{shop_id}/{item_id}"


@dataclass(frozen=True)
class ShopeeRef:
    shop_id: str
    item_id: str
    host: str = HOST

    @property
    def url(self) -> str:
        return shopee_app_url(self.shop_id, self.item_id)

    @property
    def app_url(self) -> str:
        return shopee_app_url(self.shop_id, self.item_id)


def _https_shopee(url: object) -> tuple[str, str] | None:
    """(path, query) of an exact https://shopee.tw URL, or None."""
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co") for ch in url):
        return None  # bidi marks, zero-width and other invisible characters
    split = _split_allowlisted(url)
    if split is None or split[0] != HOST:
        return None
    return split[1], urlsplit(url).query


def parse_item(value: object) -> ShopeeRef:
    """A product from a strict https://shopee.tw product URL; rebuilt from the two IDs only.

    Query strings (tracking such as sp_atk / xptdk) and fragments are dropped. Bare IDs,
    other hosts (including www. and other Shopee countries), http://, short links and
    app schemes are refused.
    """
    if not isinstance(value, str):
        raise ShopLensError("invalid_input", "item_not_string")
    parsed = _https_shopee(value.strip())
    if parsed is None:
        raise ShopLensError("invalid_input", "item_not_allowlisted")
    ids = _ids_from_path(parsed[0])
    if ids is None:
        raise ShopLensError("invalid_input", "item_id_invalid")
    return ShopeeRef(*ids)


def parse_final_item_url(url: object) -> ShopeeRef | None:
    """The product a loaded page (or a search card link) is on, if it is a shopee.tw product URL."""
    parsed = _https_shopee(url)
    if parsed is None:
        return None
    ids = _ids_from_path(parsed[0])
    return ShopeeRef(*ids) if ids else None


def is_allowed_main_url(url: str) -> bool:
    if url == "about:blank":
        return True
    parsed = _https_shopee(url)
    if parsed is None:
        return False
    return parsed[0] == SEARCH_PATH or _ids_from_path(parsed[0]) is not None


# Shopee sends guests (and suspicious traffic) here instead of to a page. It may say "please
# log in" or be a real traffic block, so it is loaded only to tell those apart: nothing on
# it is ever extracted or returned. Exactly this path; every other /verify/ path is refused.
TRAFFIC_WALL_PATH = "/verify/traffic/error"
WALL_LOGIN_TEXT = ("看起來您尚未登入", "請登入以繼續")


def is_traffic_wall(url: object) -> bool:
    """https://shopee.tw/verify/traffic/error exactly (its query, if any, is ignored and never read)."""
    parsed = _https_shopee(url)
    return parsed is not None and parsed[0] == TRAFFIC_WALL_PATH


def is_viewable_main_url(url: str) -> bool:
    """Where a tool page's main frame may be: product and search pages, plus the traffic wall."""
    return is_allowed_main_url(url) or is_traffic_wall(url)


def is_login_nav_allowed(url: str) -> bool:
    """Login tab (and its popups): https on shopee.tw or its subdomains only. Third-party sign-in is refused."""
    if url == "about:blank":
        return True
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    split = _split_allowlisted(url)
    return split is not None and (split[0] == HOST or split[0].endswith("." + HOST))


def categorize_blocked(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        path = parts.path.lower()
    except ValueError:
        return "offsite"
    first_party = host == HOST or host.endswith("." + HOST)
    if not first_party:
        return "offsite"
    if path.startswith("/buyer/") or host.startswith("accounts.") or host.startswith("login."):
        return "login"
    if path.startswith("/verify/") or "captcha" in path:
        return "challenge"
    # Whole path segments only: numeric IDs such as /shop/14045 must not read as "404".
    if any(seg in ("404", "not-found", "notfound", "error") for seg in path.split("/")):
        return "unavailable"
    return "offsite"


def search_url(query: str) -> str:
    return f"https://{HOST}/search?keyword={quote(query, safe='')}"


def clean_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1000:
        return None
    if value.startswith("//"):
        value = "https:" + value
    if not value.startswith("https://"):
        return None
    split = _split_allowlisted(value)
    if split is None:
        return None
    host, path, _ = split
    if host not in IMAGE_HOSTS and not any(host == s or host.endswith("." + s) for s in IMAGE_HOST_SUFFIXES):
        return None
    if not re.fullmatch(r"/file/[A-Za-z0-9._@~-]{6,200}", path):
        return None
    return f"https://{host}{path}"


_TWD_NUM = r"([0-9]{1,9}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"
_TWD_RE = re.compile(r"(?:NT\$|\$)\s*" + _TWD_NUM + r"(?:\s*[-~～—–]\s*(?:NT\$|\$)?\s*" + _TWD_NUM + ")?")
_OTHER_CURRENCY = re.compile(r"(?:US|HK|S|A|C|R)\$|[¥￥€£₱฿₫]|RM|RMB")


def parse_price(value: object) -> dict | None:
    """A TWD price or range ("$1,299", "$199 - $399", "NT$88"); anything else is None."""
    text = clean_text(value, 80)
    if not text or _OTHER_CURRENCY.search(text):
        return None
    m = _TWD_RE.search(text)
    if not m:
        return None
    try:
        lo = Decimal(m.group(1).replace(",", ""))
        hi = Decimal(m.group(2).replace(",", "")) if m.group(2) else None
    except InvalidOperation:
        return None
    if lo <= 0 or (hi is not None and hi < lo):
        return None
    return {"amount": f"{lo:.2f}", "amount_max": f"{hi:.2f}" if hi is not None and hi != lo else None,
            "currency": "TWD", "text": text}


_COUNT = re.compile(r"[0-9][0-9.,]{0,8}\s*萬?\+?")


def _clean_count(value: object) -> str | None:
    text = clean_text(value, 20)
    return text if text and _COUNT.fullmatch(text) else None


def _clean_rating(raw: dict) -> dict | None:
    score = clean_text(raw.get("rating_score"), 8)
    try:
        ok = score is not None and re.fullmatch(r"[0-5](?:\.[0-9])?", score) and Decimal(score) <= 5
    except InvalidOperation:
        ok = False
    out = {"score": score if ok else None, "count_text": _clean_count(raw.get("rating_count_text")),
           "sold_text": _clean_count(raw.get("sold_text"))}
    return out if any(out.values()) else None


# --------------------------------------------------------------------- page probe

PROBE_JS = r"""
(mode) => {
  const ZW = /[\u0000-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g;
  const clean = (s, n) => String(s == null ? '' : s).replace(ZW, ' ').replace(/\s+/g, ' ').trim().slice(0, n || 300);
  const all = (sel, root) => { try { return Array.from((root || document).querySelectorAll(sel)); } catch (e) { return []; } };
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0.05;
  };
  const docTop = (el) => el.getBoundingClientRect().top + window.scrollY;
  const text = (el, n) => el ? clean(el.innerText || el.textContent, n) : '';
  const body = document.body ? clean(document.body.innerText, 40000) : '';
  const hasText = (arr) => arr.some((t) => body.includes(t));
  // Sections marked by a heading (Shopee class names are generated, so headings are the stable cue).
  const sectionsHeaded = (heads) => {
    const roots = [];
    if (!document.body) return roots;
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const t = clean(n.nodeValue, 40);
      if (!t || !heads.includes(t) || !n.parentElement) continue;
      const el = n.parentElement;
      roots.push(el.closest('section') || (el.parentElement && el.parentElement.parentElement) || el);
    }
    return roots;
  };
  const RECO = '[class*="recommend" i],[id*="recommend" i],[class*="similar" i],[class*="footer" i],[id*="footer" i],' +
               'footer,[class*="you-may" i],[class*="shop-more" i]';
  const recoRoots = sectionsHeaded(['相似商品', '您可能也喜歡', '你可能也喜歡', '賣場其他好物', '賣場推薦',
                                    '推薦商品', '其他人也看了', '看了又看', '同類熱銷', '熱門商品']);
  const userRoots = sectionsHeaded(['商品評價', '商品描述', '商品詳情', '評價']);
  const inReco = (el) => !!el.closest(RECO) || recoRoots.some((r) => r.contains(el));
  const USER_SEL = '[class*="review" i],[class*="rating" i],[class*="comment" i],[class*="desc" i],[id*="desc" i]';
  const inUser = (el) => inReco(el) || !!el.closest(USER_SEL) || userRoots.some((r) => r.contains(el));
  const pageText = (arr) => {
    if (!hasText(arr) || !document.body) return false;
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const el = n.parentElement;
      if (el && arr.some((t) => n.nodeValue.includes(t)) && !inUser(el) && shown(el)) return true;
    }
    return false;
  };
  const onTop = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 20) return false;
    return [[0.5, 0.5], [0.3, 0.3], [0.7, 0.7]].some(([fx, fy]) => {
      const x = r.left + r.width * fx, y = r.top + r.height * fy;
      if (x < 0 || y < 0 || x >= window.innerWidth || y >= window.innerHeight) return false;
      const hit = document.elementFromPoint(x, y);
      return !!hit && (hit === el || el.contains(hit));
    });
  };
  const modal = (el) => shown(el) && onTop(el);
  const srcPath = (s) => { try { const u = new URL(s, location.href); return [u.hostname.toLowerCase(), u.pathname]; } catch (e) { return ['', '']; } };
  const imgSrc = (el) => {
    if (!el) return '';
    const img = el.tagName === 'IMG' ? el : el.querySelector('img');
    if (img) return img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '';
    const m = /url\(["']?([^"')]+)["']?\)/.exec(getComputedStyle(el).backgroundImage || '');
    return m ? m[1] : '';
  };

  const PW = 'input[type="password"],input[name="loginKey"],input[autocomplete="current-password"]';
  const loginForm = all(PW).some(shown);  // product and search pages never have a password field
  const frames = all('iframe').filter(modal);
  const loginFrame = frames.some((f) => /^\/buyer\/(login|signup)/.test(srcPath(f.getAttribute('src') || '')[1]));
  const DIALOG = '[role="dialog"],[aria-modal="true"],[class*="modal" i],[class*="popup" i],[class*="login" i]';
  const loginDialog = all(DIALOG).filter(modal).some((d) =>
    all(PW, d).length > 0 || all('a[href*="/buyer/login"],a[href*="/buyer/signup"]', d).some(shown) ||
    (/登入/.test(text(d, 600)) && /註冊|密碼|手機號碼|驗證碼/.test(text(d, 600))));
  const CH_TEXT = ['請完成驗證', '拖動滑塊', '向右滑動', '請滑動', '安全驗證', '人機驗證', '異常流量', '流量異常', '驗證您是真人'];
  const challengeModal = all('[class*="captcha" i],[id*="captcha" i]').some(modal) ||
    frames.some((f) => /captcha|^\/verify\//i.test(srcPath(f.getAttribute('src') || '')[1])) ||
    all(DIALOG).filter(modal).some((d) => CH_TEXT.some((t) => text(d, 600).includes(t)));
  if (location.hostname === 'shopee.tw' && location.pathname === '/verify/traffic/error') {
    // Classification only: flags, never page content (no items, title, price or rect).
    return { url: location.href, traffic_wall: true, challenge_strong: challengeModal,
             wall_login: hasText(['看起來您尚未登入', '請登入以繼續']) };
  }
  // The account area of the header, as booleans only: no name or text is ever returned.
  const inHeader = (el) => docTop(el) < 140;
  const signedOut = all('a[href*="/buyer/login"],a[href*="/buyer/signup"]').some((a) => shown(a) && inHeader(a));
  const signedIn = !signedOut && all('[class*="navbar__username" i],[class*="navbar__avatar" i],' +
    '[class*="account" i] [class*="avatar" i],a[href^="/user/account"],a[href*="shopee.tw/user/account"]')
    .some((el) => shown(el) && inHeader(el));

  const out = {
    url: location.href,
    challenge_strong: challengeModal,
    challenge_text: hasText(CH_TEXT),
    login_overlay: loginForm || loginFrame || loginDialog,
    login_form: loginForm,
    login_text: hasText(['請先登入', '登入後即可', '登入以查看', '登入後查看', '請登入後']),
    loading: hasText(['載入中']),
    unavailable: pageText(['此商品不存在', '商品不存在', '該商品不存在', '找不到此商品', '找不到該商品',
                           '此商品已下架', '商品已下架', '此商品已被刪除', '商品已被刪除', '無法查看此商品']),
    empty: all('[class*="no-result" i],[class*="noResult" i],[class*="empty-result" i],[class*="search-empty" i]').some(shown) ||
           hasText(['找不到符合', '查無相關商品', '沒有找到相關', '找不到相關商品', '未找到相關商品', '搜尋結果為 0']),
    header_signed_out: signedOut,
    header_signed_in: signedIn,
  };

  // "已售出 1,234" first: in "$1,299 已售出 1,234" the number before the label is the price.
  const soldOf = (t) => /已售出\s*([0-9][0-9.,]*\s*萬?\+?)/.exec(t) || /([0-9][0-9.,]*\s*萬?\+?)\s*已售出/.exec(t);
  const PRICE_RE = /^(?:NT)?\$\s?[0-9][0-9,]*(?:\.[0-9]{1,2})?(?:\s*[-~～–—]\s*(?:NT)?\$?\s?[0-9][0-9,]*(?:\.[0-9]{1,2})?)?$/;
  const struck = (el) => /line-through/.test(getComputedStyle(el).textDecorationLine || '') || !!el.closest('del,s,strike');
  const priceIn = (root, ok) => {
    let best = null, size = 0;
    for (const el of all('div,span,p,strong,b', root)) {
      if (el.children.length > 4 || inReco(el) || !shown(el) || struck(el)) continue;
      const t = text(el, 60);
      if (!PRICE_RE.test(t) || (ok && !ok(el))) continue;
      const fs = parseFloat(getComputedStyle(el).fontSize) || 0;
      if (fs > size) { best = el; size = fs; }
    }
    return best;
  };

  if (mode === 'search') {
    const PRODUCT = /^https:\/\/shopee\.tw\/(?:product\/[1-9][0-9]*\/[1-9][0-9]*|[^\/?#]*-i\.[1-9][0-9]*\.[1-9][0-9]*)(?:[?#]|$)/;
    const items = [];
    for (const a of all('a[href]')) {
      const href = a.href || '';
      if (!PRODUCT.test(href) || inReco(a)) continue;
      let card = a;
      for (let i = 0; i < 4 && card.parentElement; i++) {
        if (card.querySelector('img') && clean(card.innerText).length > 6) break;
        card = card.parentElement;
      }
      const img = card.querySelector('img');
      const t = all('[class*="line-clamp-2" i],[class*="title" i],[class*="name" i]', card).find((el) => text(el).length >= 2);
      const sold = soldOf(text(card, 400));
      items.push({
        href,
        title: t ? text(t, 200) : clean((img && img.getAttribute('alt')) || a.getAttribute('title') || '', 200),
        price_text: text(priceIn(card), 80),
        image: imgSrc(img),
        sold_text: sold ? clean(sold[1], 20) : '',
      });
      if (items.length >= 80) break;
    }
    out.search = { items };
    return out;
  }

  const titleEl = all('h1,[class*="product-title" i],[class*="productTitle" i],[data-testid*="title" i]')
    .find((el) => !inReco(el) && shown(el) && text(el).length >= 2 && docTop(el) < 1500);
  if (!titleEl) { out.detail = null; return out; }
  const near = (el) => Math.abs(docTop(el) - docTop(titleEl)) < 700;
  const priceEl = priceIn(document, near);
  // The product briefing: the smallest ancestor of the title that also holds the price.
  let brief = titleEl.parentElement || titleEl;
  if (priceEl) while (brief.parentElement && !brief.contains(priceEl)) brief = brief.parentElement;
  let imgEl = null, area = 0;
  for (const el of all('img,[style*="background-image"]')) {
    // A background-image element counts only as a leaf: a wrapper would widen the screenshot
    // allowlist to everything inside it. Every candidate is size-capped to a product image.
    if (el.tagName !== 'IMG' && el.children.length > 0) continue;
    if (inReco(el) || !shown(el) || !near(el) || !imgSrc(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 200 || r.height < 200 || r.width > 1000 || r.height > 1000) continue;
    if (r.width * r.height > area) { imgEl = el; area = r.width * r.height; }
  }
  const tr = titleEl.getBoundingClientRect();
  const tx = tr.left + Math.min(tr.width / 2, 40), ty = tr.top + tr.height / 2;
  const tHit = (tx >= 0 && ty >= 0 && tx < window.innerWidth && ty < window.innerHeight)
    ? document.elementFromPoint(tx, ty) : titleEl;
  out.login_blocking = out.login_overlay && (loginForm || !(tHit && (tHit === titleEl || titleEl.contains(tHit))));

  // Shop: the section around "查看賣場"; only a short, non-statistic line counts as its name.
  let shop = '';
  const shopBtn = all('a,button,div,span').find((el) => !inReco(el) && shown(el) && clean(el.innerText, 20) === '查看賣場');
  if (shopBtn) {
    let sec = shopBtn;
    for (let i = 0; i < 5 && sec.parentElement && !/聊聊/.test(text(sec, 400)); i++) sec = sec.parentElement;
    const walk = document.createTreeWalker(sec, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const t = clean(n.nodeValue, 80);
      if (!t || t.length > 60 || !n.parentElement || n.parentElement.closest('button') || !shown(n.parentElement)) continue;
      if (/上線|聊聊|查看賣場|評價|商品|回應|加入|粉絲|分鐘|小時|天前|%|^[0-9.,萬k]+$/i.test(t)) continue;
      shop = t; break;
    }
  }
  if (!shop) {
    const s = all('[class*="shop-name" i],[class*="shopName" i]').find((el) => !inReco(el) && shown(el) && text(el));
    shop = s ? text(s, 80) : '';
  }

  const bt = text(brief, 3000);
  const scoreEl = all('div,span', brief).find((el) => el.children.length === 0 && shown(el) &&
    /^[0-5]\.[0-9]$/.test(text(el, 8)) && docTop(el) <= docTop(priceEl || titleEl) + 10);
  const rc = /([0-9][0-9.,]*\s*萬?\+?)\s*(?:則)?評價/.exec(bt);
  const sold = soldOf(bt);

  const SKIP = /^(數量|加入購物車|直接購買|聊聊|查看賣場|分享|喜歡|[+\-−])$/;
  const groups = new Map();
  for (const b of all('button,[role="radio"]', brief)) {
    if (inReco(b) || !shown(b)) continue;
    const label = clean(b.getAttribute('aria-label') || b.innerText, 80);
    if (!label || SKIP.test(label)) continue;
    const box = b.parentElement;
    if (!box) continue;
    if (!groups.has(box)) groups.set(box, []);
    groups.get(box).push({ label, disabled: b.disabled || b.getAttribute('aria-disabled') === 'true' ||
                                            /disabled|sold-?out/i.test(b.getAttribute('class') || '') });
  }
  const variants = [];
  for (const [box, values] of groups) {
    const head = box.previousElementSibling;
    const name = head ? text(head, 40) : '';
    if (!name || SKIP.test(name) || name.length > 20) continue;
    variants.push({ name, values: values.slice(0, 40) });
    if (variants.length >= 8) break;
  }

  let ld = '';
  for (const s of all('script[type="application/ld+json"]')) {
    try {
      const data = JSON.parse(s.textContent || '');
      for (const d of Array.isArray(data) ? data : [data]) {
        if (d && d['@type'] === 'Product' && typeof d.url === 'string') { ld = d.url; break; }
      }
    } catch (e) {}
    if (ld) break;
  }
  const canon = document.querySelector('link[rel="canonical"]');
  const og = document.querySelector('meta[property="og:url"]');
  out.detail = {
    title: text(titleEl, 300),
    price_text: text(priceEl, 80),
    image: imgSrc(imgEl),
    shop,
    canonical: canon ? canon.href : '',
    og_url: og ? (og.getAttribute('content') || '') : '',
    ld_url: ld,
    variants,
    rating_score: scoreEl ? text(scoreEl, 8) : '',
    rating_count_text: rc ? clean(rc[1], 20) : '',
    sold_text: sold ? clean(sold[1], 20) : '',
  };

  if (mode === 'shot') {
    const main = [titleEl, priceEl, imgEl].filter(Boolean);
    const hide = (el) => { if (!main.some((m) => el.contains(m))) el.style.setProperty('opacity', '0', 'important'); };
    for (const el of all('body *')) {
      if (!main.some((m) => el.contains(m) || m.contains(el))) hide(el);
    }
    for (const anc of all('body, body *').filter((el) => main.some((m) => el !== m && el.contains(m)))) {
      for (const node of Array.from(anc.childNodes)) {
        if (node.nodeType !== 3 || !node.nodeValue.trim()) continue;
        const span = document.createElement('span');
        span.style.setProperty('opacity', '0', 'important');
        anc.replaceChild(span, node);
        span.appendChild(node);
      }
    }
    const SENS = '[class*="qrcode" i],[id*="qrcode" i],[class*="qr-code" i],[class*="login" i],[id*="login" i],' +
                 '[class*="user" i],[class*="account" i],[class*="nick" i],[class*="avatar" i],[class*="navbar" i],' +
                 'iframe,canvas,video,input,form';
    all(SENS).forEach(hide);
    for (const el of all('body *')) {
      const p = getComputedStyle(el).position;
      if (p === 'fixed' || p === 'sticky') hide(el);
    }
    for (const img of all('img')) {
      const s = [img.getAttribute('src'), img.getAttribute('class'), img.getAttribute('alt')].join(' ');
      if (/qr|二維碼|二维码|掃碼|avatar/i.test(s)) hide(img);
    }
    let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
    for (const el of main) {
      const r = el.getBoundingClientRect();
      x1 = Math.min(x1, r.left + window.scrollX); y1 = Math.min(y1, r.top + window.scrollY);
      x2 = Math.max(x2, r.right + window.scrollX); y2 = Math.max(y2, r.bottom + window.scrollY);
    }
    out.rect = { x: x1, y: y1, width: x2 - x1, height: y2 - y1,
                 doc_width: document.documentElement.scrollWidth, doc_height: document.documentElement.scrollHeight,
                 has_image: !!imgEl };
  }
  return out;
}
"""

# --------------------------------------------------------------- classification


def normalize_candidates(probe: dict, limit: int) -> list[dict]:
    raw = (probe.get("search") or {}).get("items")
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        ref = parse_final_item_url(item.get("href"))
        title = clean_text(item.get("title"), 200)
        if ref is None or (ref.shop_id, ref.item_id) in seen or not title:
            continue
        seen.add((ref.shop_id, ref.item_id))
        out.append({
            "shop_id": ref.shop_id,
            "item_id": ref.item_id,
            "url": ref.url,
            "app_url": ref.app_url,
            "title": title,
            "price": parse_price(item.get("price_text")),
            "shop": None,  # search cards do not reliably show the shop
            "image_url": clean_image_url(item.get("image")),
            "sold_text": _clean_count(item.get("sold_text")),
            "verified": False,
        })
        if len(out) >= limit:
            break
    return out


def classify_traffic_wall(probe: dict) -> None:
    """Always raises: the wall page is never a successful result.

    login_required only when Shopee's own "not logged in" sentence is shown and no
    verification box is on top; anything else on this page (an unexplained traffic
    error, a captcha, a page that never finished rendering) stays a challenge.
    """
    if _flag(probe, "challenge_strong"):
        raise ShopLensError("challenge", "traffic_wall_challenge")
    if _flag(probe, "wall_login"):
        raise ShopLensError("login_required", "traffic_wall_login")
    raise ShopLensError("challenge", "traffic_wall")


def _on_traffic_wall(probe: dict) -> bool:
    return is_traffic_wall(probe.get("url")) or _flag(probe, "traffic_wall")


def classify_search(probe: dict, limit: int) -> dict:
    if _on_traffic_wall(probe):
        classify_traffic_wall(probe)
    if _flag(probe, "challenge_strong"):
        raise ShopLensError("challenge", "challenge_detected")
    if _flag(probe, "login_overlay"):
        raise ShopLensError("login_required", "login_prompt")
    candidates = normalize_candidates(probe, limit)
    if candidates:
        return {
            "ok": True, "status": "ok", "platform": "shopee", "count": len(candidates), "candidates": candidates,
            "note": "搜尋候選未經驗證；請以 get_product_detail 驗證個別商品（shop_id 與 item_id 皆須相符）。",
            "content_trust": "untrusted_page_text",
        }
    if _flag(probe, "empty") and not _flag(probe, "loading"):
        return {"ok": True, "status": "empty", "platform": "shopee", "count": 0, "candidates": [],
                "content_trust": "untrusted_page_text"}
    if _flag(probe, "challenge_text"):
        raise ShopLensError("challenge", "challenge_text")
    if _flag(probe, "login_text"):
        raise ShopLensError("login_required", "login_suspected")
    raise ShopLensError("unknown", "no_candidates_no_empty_marker")


def _check_hint(hint: object, ref: ShopeeRef) -> str:
    """'match', 'absent' or raise when the page itself names another product (either ID differs)."""
    if not isinstance(hint, str) or not hint:
        return "absent"
    other = parse_final_item_url(hint.replace("http://", "https://", 1))
    if other is None:
        return "absent"
    if (other.shop_id, other.item_id) != (ref.shop_id, ref.item_id):
        raise ShopLensError("unknown", "page_names_other_item")
    return "match"


def classify_detail(probe: dict, requested: ShopeeRef) -> dict:
    if _on_traffic_wall(probe):
        classify_traffic_wall(probe)
    final = parse_final_item_url(probe.get("url"))
    if final is None:
        raise ShopLensError("unknown", "final_url_not_product")
    if (final.shop_id, final.item_id) != (requested.shop_id, requested.item_id):
        raise ShopLensError("unknown", "final_item_id_mismatch")
    if _flag(probe, "challenge_strong"):
        raise ShopLensError("challenge", "challenge_detected")
    raw = probe.get("detail")
    title = clean_text(raw.get("title"), 300) if isinstance(raw, dict) else None
    if not title:
        if _flag(probe, "unavailable"):
            raise ShopLensError("unavailable", "unavailable_marker")
        if _flag(probe, "login_overlay") or _flag(probe, "login_text"):
            raise ShopLensError("login_required", "login_prompt")
        if _flag(probe, "challenge_text"):
            raise ShopLensError("challenge", "challenge_text")
        raise ShopLensError("unknown", "product_content_not_found")
    if _flag(probe, "unavailable"):
        raise ShopLensError("unavailable", "unavailable_marker")
    if _flag(probe, "login_blocking"):
        raise ShopLensError("login_required", "login_modal_blocks_product")
    hints = {key: _check_hint(raw.get(src), final)
             for key, src in (("canonical_link", "canonical"), ("og_url", "og_url"), ("ld_json_url", "ld_url"))}
    price = parse_price(raw.get("price_text"))
    image = clean_image_url(raw.get("image"))
    if price is None and image is None:
        # A heading alone is not a product page (e.g. a shell or an error page that kept the URL).
        raise ShopLensError("unknown", "product_content_not_found")

    variants = []
    for group in raw.get("variants") if isinstance(raw.get("variants"), list) else []:
        if not isinstance(group, dict) or not isinstance(group.get("values"), list):
            continue
        values = [
            {"label": label, "disabled": v.get("disabled") is True}
            for v in group["values"][:40]
            if isinstance(v, dict) and (label := clean_text(v.get("label"), 80))
        ]
        name = clean_text(group.get("name"), 40)
        if values and name:
            variants.append({"name": name, "values": values})
    shop = clean_text(raw.get("shop"), 80)
    header = ("signed_out" if _flag(probe, "header_signed_out")
              else "signed_in" if _flag(probe, "header_signed_in") else "unknown")
    return {
        "ok": True,
        "status": "ok",
        "platform": "shopee",
        "shop_id": final.shop_id,
        "item_id": final.item_id,
        "canonical_url": final.url,
        "app_url": final.app_url,
        "verified": True,
        "verification": {
            "final_url_ids_match": True,
            **hints,
            "title_in_main_region": True,
            "account_header": header,
        },
        "title": title,
        "price": price,
        "shop": {"name": shop} if shop else None,
        "image_url": image,
        "variants": variants or None,
        "rating": _clean_rating(raw),
        "notices": ["login_prompt_visible"] if _flag(probe, "login_overlay") else [],
        "content_trust": "untrusted_page_text",
    }


def screenshot_meta(result: dict, width: float, height: float) -> dict:
    return {
        "ok": True, "status": "ok", "platform": "shopee",
        "shop_id": result["shop_id"], "item_id": result["item_id"],
        "canonical_url": result["canonical_url"], "app_url": result["app_url"],
        "verified": True, "title": result["title"],
        "crop": {"width": round(width), "height": round(height)},
        "note": "僅保留已驗證商品的標題、價格與主圖元素；其他元素（含導覽列、帳號、QR code、表單、浮動元件）擷取前已隱藏。",
        "content_trust": "untrusted_page_text",
    }


# ------------------------------------------------------------------- provider


class ShopeeProvider(TaobaoProvider):
    """Shopee Taiwan on the shared browsing flow; only the platform hooks differ."""

    platform = "shopee"
    login_command = "shoplens-mcp login --platform shopee"

    def _new_guard(self, page: Any) -> _Guard:
        return _Guard(page, is_viewable_main_url, categorize_blocked)

    @staticmethod
    def _wall_ready(p: dict) -> bool | None:
        """None off the wall. On it: ready once it reads as login or challenge; an unexplained
        wall waits for the settle deadline (the login sentence may still render), then is a challenge."""
        if not _flag(p, "traffic_wall"):
            return None
        return _flag(p, "wall_login") or _flag(p, "challenge_strong")

    @staticmethod
    def _search_ready(limit: int) -> Any:
        base = TaobaoProvider._search_ready(limit)

        def ready(p: dict, last: dict | None) -> bool:
            wall = ShopeeProvider._wall_ready(p)
            return base(p, last) if wall is None else wall

        return ready

    @staticmethod
    def _detail_ready(p: dict, last: dict | None) -> bool:
        wall = ShopeeProvider._wall_ready(p)
        return TaobaoProvider._detail_ready(p, last) if wall is None else wall

    def _probe_js(self) -> str:
        return PROBE_JS

    def _search_url(self, query: str) -> str:
        return search_url(query)

    def _classify_search(self, probe: dict, limit: int) -> dict:
        return classify_search(probe, limit)

    def _parse_item(self, item: object) -> ShopeeRef:
        return parse_item(item)

    def _parse_final(self, url: str) -> ShopeeRef | None:
        return parse_final_item_url(url)

    def _classify_detail(self, probe: dict, ref: Any) -> dict:
        return classify_detail(probe, ref)

    def _screenshot_meta(self, result: dict, width: float, height: float) -> dict:
        return screenshot_meta(result, width, height)

    def _is_auth_cookie(self, cookie: dict) -> bool:
        return cookie.get("name") in AUTH_COOKIES and cookie.get("value") not in (None, "", "-")

    def _login_probe_query(self) -> str:
        return LOGIN_PROBE_QUERY

    def _detail_login_verdict(self, detail: dict) -> str:
        """Shopee shows products to signed-out visitors, so a readable page proves nothing.

        Logged in only when the verified detail page's header shows a signed-in account
        area and no sign-in links; signed-out header or a login prompt is login_required;
        anything else stays unknown.
        """
        if "login_prompt_visible" in (detail.get("notices") or []):
            return "login_required"
        header = (detail.get("verification") or {}).get("account_header")
        if header == "signed_out":
            return "login_required"
        return "ok" if header == "signed_in" else "unknown"

    def _verdict_explanation(self, detail: dict, verdict: str) -> tuple[str, str | None]:
        if "login_prompt_visible" in (detail.get("notices") or []):
            return "login_required", None  # the shared "detail page asked for login" wording is accurate
        if verdict == "login_required":
            return "public_signed_out", PUBLIC_SIGNED_OUT_MESSAGE
        return "account_unknown", ACCOUNT_UNKNOWN_MESSAGE
