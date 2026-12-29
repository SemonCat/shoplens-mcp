"""Taobao / Tmall provider: strict input parsing, guarded navigation, verified extraction.

Everything read from a page is untrusted: the probe script only returns plain
strings and flags, and Python re-validates, sanitizes and bounds all of it.
Nothing here logs URLs, query strings, cookies or page text.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from .browser import BrowserSession
from .config import load_state, state_domains, state_path
from .errors import ShopLensError

log = logging.getLogger("shoplens_mcp")

# --------------------------------------------------------------------------- URLs

INPUT_HOSTS = ("item.taobao.com", "detail.tmall.com")
# Hosts Taobao itself may redirect an item to; accepted only as a final page URL.
REDIRECT_DETAIL_PATHS = {
    ("item.taobao.com", "/item.htm"),
    ("detail.tmall.com", "/item.htm"),
    ("chaoshi.detail.tmall.com", "/item.htm"),
    ("detail.tmall.hk", "/hk/item.htm"),
}
SEARCH_PAGE = ("s.taobao.com", "/search")
IMAGE_HOST_SUFFIXES = ("alicdn.com", "taobaocdn.com", "tbcdn.cn")
LOGIN_HOSTS = ("login.taobao.com", "login.tmall.com", "passport.taobao.com", "havanalogin.taobao.com")

_ID_RE = re.compile(r"[1-9][0-9]{5,19}")
_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f\\]")


TAOBAO_APP_ITEM = "taobao://item.taobao.com/item.htm?id="


def taobao_app_url(item_id: object) -> str:
    """Taobao App deep link for a product, built only from a validated numeric item ID.

    The same form is used for Tmall products (the item ID is shared). This is an output
    for people to tap; it is never accepted as a tool input or navigated to.
    """
    if not isinstance(item_id, str) or not _ID_RE.fullmatch(item_id):
        raise ValueError("invalid item id")
    return TAOBAO_APP_ITEM + item_id


@dataclass(frozen=True)
class ItemRef:
    item_id: str
    host: str = "item.taobao.com"
    path: str = "/item.htm"

    @property
    def app_url(self) -> str:
        return taobao_app_url(self.item_id)

    @property
    def url(self) -> str:
        return f"https://{self.host}{self.path}?id={self.item_id}"


def _split_allowlisted(url: str) -> tuple[str, str, dict[str, list[str]]] | None:
    if not isinstance(url, str) or len(url) > 2048 or _BAD_CHARS.search(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("https", "http"):
        return None
    netloc = parts.netloc.lower()
    # Exact host: rejects userinfo, ports, trailing dots and look-alike hosts.
    if not netloc or netloc != (parts.hostname or ""):
        return None
    try:
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=False)
    except ValueError:
        return None
    return netloc, parts.path, query


def _item_id_from_query(query: dict[str, list[str]]) -> str | None:
    values = query.get("id", [])
    if not values or len(set(values)) != 1 or not _ID_RE.fullmatch(values[0]):
        return None
    return values[0]


def parse_item(value: object) -> ItemRef:
    """A product reference from a bare item ID or an allowlisted product URL.

    The returned URL is rebuilt from the ID; every other input parameter is dropped.
    """
    if not isinstance(value, str):
        raise ShopLensError("invalid_input", "item_not_string")
    text = value.strip()
    if _ID_RE.fullmatch(text):
        return ItemRef(text)
    split = _split_allowlisted(text)
    if split is None:
        raise ShopLensError("invalid_input", "item_not_allowlisted")
    host, path, query = split
    if host not in INPUT_HOSTS or path != "/item.htm":
        raise ShopLensError("invalid_input", "item_not_allowlisted")
    item_id = _item_id_from_query(query)
    if item_id is None:
        raise ShopLensError("invalid_input", "item_id_invalid")
    return ItemRef(item_id, host)


def parse_final_item_url(url: str) -> ItemRef | None:
    """The product a loaded page is on, if its URL is an allowlisted product page."""
    split = _split_allowlisted(url)
    if split is None or not url.lower().startswith("https://"):
        return None
    host, path, query = split
    if (host, path) not in REDIRECT_DETAIL_PATHS:
        return None
    item_id = _item_id_from_query(query)
    return ItemRef(item_id, host, path) if item_id else None


def is_allowed_main_url(url: str) -> bool:
    if url == "about:blank":
        return True
    split = _split_allowlisted(url)
    if split is None or not url.lower().startswith("https://"):
        return False
    host, path, _ = split
    return (host, path) in REDIRECT_DETAIL_PATHS or (host, path) == SEARCH_PAGE


# Interactive login: main-frame navigations (login tab, its popups, any tab of that context)
# may only go to first-party login and account sites over https.
LOGIN_NAV_DOMAINS = ("taobao.com", "tmall.com", "tmall.hk", "alipay.com")


def is_login_nav_allowed(url: str) -> bool:
    if url == "about:blank":
        return True
    split = _split_allowlisted(url)
    if split is None or not url.lower().startswith("https://"):
        return False
    host = split[0]
    return any(host == d or host.endswith("." + d) for d in LOGIN_NAV_DOMAINS)


def categorize_blocked(url: str) -> str:
    """A fixed category for a navigation that was not allowed (the URL is discarded)."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        path = parts.path.lower()
    except ValueError:
        return "offsite"
    if host in LOGIN_HOSTS or host.startswith("login."):
        return "login"
    if "_____tmd_____" in path or "punish" in path or "captcha" in path or host.startswith("sec."):
        return "challenge"
    first_party = any(host == d or host.endswith("." + d) for d in ("taobao.com", "tmall.com", "tmall.hk"))
    if first_party and any(k in path for k in ("noitem", "error", "notfound", "404")):
        return "unavailable"
    return "offsite"


def search_url(query: str) -> str:
    return f"https://s.taobao.com/search?q={quote(query, safe='')}"


def validate_query(query: object) -> str:
    if not isinstance(query, str):
        raise ShopLensError("invalid_input", "query_not_string")
    q = " ".join(query.split())
    if not q or len(q) > 100 or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in q):
        raise ShopLensError("invalid_input", "query_invalid")
    return q


def validate_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ShopLensError("invalid_input", "limit_out_of_range")
    return limit


# ------------------------------------------------------------- sanitizing page data

# Control, format (bidi marks, soft hyphen, zero-width, tag characters), surrogate and private-use.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co"})


def clean_text(value: object, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    visible = "".join(" " if unicodedata.category(ch) in _HIDDEN_CATEGORIES else ch for ch in value)
    text = " ".join(visible.split())[:limit].strip()
    return text or None


def clean_image_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1000:
        return None
    if value.startswith("//"):
        value = "https:" + value
    split = _split_allowlisted(value)
    if split is None:
        return None
    host, path, _ = split
    if not any(host == s or host.endswith("." + s) for s in IMAGE_HOST_SUFFIXES):
        return None
    if not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]{1,400}", path):
        return None
    return f"https://{host}{path}"  # query and fragment dropped


_CURRENCIES = (
    ("NT$", "TWD"), ("HK$", "HKD"), ("US$", "USD"), ("S$", "SGD"), ("RMB", "CNY"), ("RM", "MYR"),
    ("¥", "CNY"), ("￥", "CNY"), ("元", "CNY"),
)
_NUM = r"([0-9]{1,9}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)"


def parse_price(value: object) -> dict | None:
    text = clean_text(value, 80)
    if not text:
        return None
    # Integer and fraction often sit in separate elements: "¥\n17\n.79" -> "¥ 17 .79".
    text = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", text)
    currency = next((code for sym, code in _CURRENCIES if sym in text), None)
    pattern = re.compile(_NUM + r"(?:\s*[-~～—]\s*[¥￥]?\s*" + _NUM + ")?")
    prefixes = [i for i in (text.find(s) for s, _ in _CURRENCIES if s != "元") if i >= 0]
    m = None
    if not prefixes and "元" in text:
        # "元" is a suffix: take the amount written right before it ("39.9元 2件8折").
        m = re.search(pattern.pattern + r"\s*元", text)
    m = m or pattern.search(text, min(prefixes, default=0)) or pattern.search(text)
    if not m:
        return None
    try:
        lo = Decimal(m.group(1).replace(",", ""))
        hi = Decimal(m.group(2).replace(",", "")) if m.group(2) else None
    except InvalidOperation:
        return None
    if lo <= 0 or (hi is not None and hi < lo):
        return None
    return {
        "amount": f"{lo:.2f}",
        "amount_max": f"{hi:.2f}" if hi is not None else None,
        "currency": currency,
        "text": text,
    }


# --------------------------------------------------------------------- page probe

PROBE_JS = r"""
(mode) => {
  const ZW = /[\u0000-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g;
  const clean = (s, n) => String(s == null ? '' : s).replace(ZW, ' ').replace(/\s+/g, ' ').trim().slice(0, n || 300);
  const RECO = '[class*="recommend" i],[id*="recommend" i],[class*="guess" i],[class*="similar" i],' +
               '[class*="waterfall" i],[class*="footer" i],[id*="footer" i]';
  const inReco = (el) => !!el.closest(RECO);
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0.05;
  };
  const all = (sel, root) => { try { return Array.from((root || document).querySelectorAll(sel)); } catch (e) { return []; } };
  const docTop = (el) => el.getBoundingClientRect().top + window.scrollY;
  const text = (el, n) => el ? clean(el.innerText || el.textContent, n) : '';
  const pick = (sels, ok) => {
    for (const s of sels) for (const el of all(s)) if (!inReco(el) && shown(el) && (!ok || ok(el))) return el;
    return null;
  };
  const imgSrc = (el) => {
    const img = !el ? null : (el.tagName === 'IMG' ? el : el.querySelector('img'));
    return img ? (img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '') : '';
  };
  const body = document.body ? clean(document.body.innerText, 40000) : '';
  const hasText = (arr) => arr.some((t) => body.includes(t));
  const anyShown = (sel) => all(sel).some(shown);
  // Page-level notices only: ignore phrases inside reviews, descriptions or recommendations.
  const USER_TEXT = RECO + ',[class*="comment" i],[class*="review" i],[class*="rateContent" i],[class*="rate-" i],' +
                    '[class*="evaluat" i],[class*="desc" i],[id*="desc" i]';
  const pageText = (arr) => {
    if (!hasText(arr) || !document.body) return false;
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const el = n.parentElement;
      if (el && arr.some((t) => n.nodeValue.includes(t)) && !el.closest(USER_TEXT) && shown(el)) return true;
    }
    return false;
  };
  // A modal counts only if it is actually on top: hit-test points inside it.
  // Login frames that are embedded but offscreen, hidden or covered do not count.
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
  const srcHost = (s) => { try { return new URL(s, location.href).hostname.toLowerCase(); } catch (e) { return ''; } };
  const isLoginSrc = (f) => /^(login\.(taobao|tmall)\.com|havanalogin\.taobao\.com|passport\.(taobao|tmall)\.com)$/
    .test(srcHost(f.getAttribute('src') || ''));
  // Path only: login frames carry words like "captcha" inside their query (redirectURL=...).
  const isChallengeSrc = (f) => {
    try { return /_____tmd_____|punish|captcha/i.test(new URL(f.getAttribute('src') || '', location.href).pathname); }
    catch (e) { return false; }
  };
  const topFrames = all('iframe').filter(modal);
  const slider = all('#nc_1_wrapper,#nc_1_n1z,.nc_wrapper,.nc-container,[class*="captcha" i],#baxia-punish').some(modal);
  let baxiaLogin = false, baxiaOther = false;
  for (const d of all('.baxia-dialog,[id^="baxia-dialog"],#J_MIDDLEWARE_FRAME_WIDGET').filter(modal)) {
    const fs = d.tagName === 'IFRAME' ? [d] : all('iframe', d);
    if (fs.some(isLoginSrc) && !fs.some(isChallengeSrc)) baxiaLogin = true; else baxiaOther = true;
  }

  const out = {
    url: location.href,
    challenge_strong: slider || baxiaOther || topFrames.some(isChallengeSrc),
    challenge_text: hasText(['滑动验证', '拖动到最右边', '请按住滑块', '请拖动下方滑块', '访问被拒绝',
                             '亲，访问受限了', '验证失败，请刷新', '请完成安全验证']),
    login_overlay: baxiaLogin || topFrames.some(isLoginSrc) ||
                   all('#login-form,#fm-login-id,.login-box,.login-dialog,[class*="loginDialog" i],' +
                       '[class*="login-dialog" i],[class*="loginPopup" i]').some(modal),
    login_text: hasText(['请登录后', '登录后查看', '请先登录', '亲，请登录']),
    loading: hasText(['加载中']),
    unavailable: pageText(['您查看的宝贝不存在', '宝贝不存在', '此宝贝已下架', '宝贝已下架', '商品已下架',
                           '您查看的商品找不到了', '该商品已下柜', '商品已经下架', '此商品已下架']),
    empty: anyShown('[class*="emptyResult" i],[class*="noResult" i],[class*="searchEmpty" i]') ||
           hasText(['没有找到相关宝贝', '没有找到与', '抱歉，没有找到', '未找到相关宝贝', '没有找到相关的宝贝']),
  };

  if (mode === 'search') {
    const items = [];
    for (const a of all('a[href]')) {
      const href = a.href || '';
      if (!/^https?:\/\/(item\.taobao\.com|detail\.tmall\.com)\/item\.htm\?/i.test(href) || inReco(a)) continue;
      let card = a;
      for (let i = 0; i < 6 && card.parentElement; i++) {
        if (card.querySelector('img') && clean(card.innerText).length > 6) break;
        card = card.parentElement;
      }
      const q = (sels) => { for (const s of sels) { const el = all(s, card)[0]; if (el && text(el)) return el; } return null; };
      const t = q(['[class*="title" i]']);
      const img = all('img[class*="mainImg" i],img[class*="mainPic" i]', card)[0] || card.querySelector('img');
      items.push({
        href,
        title: t ? text(t, 200) : clean(a.getAttribute('title') || (img && img.getAttribute('alt')) || a.innerText, 200),
        price_text: text(q(['[class*="priceWrapper" i]', '[class*="price" i]']), 80),
        shop: text(q(['[class*="shopName" i]', '[class*="shop" i]']), 80),
        image: imgSrc(img),
      });
      if (items.length >= 80) break;
    }
    out.search = { items };
    return out;
  }

  const titleEl = pick(['[class*="mainTitle--"]', '[class*="ItemTitle--"] h1', '[class*="ItemHeader--mainTitle"]',
                        '#J_Title .tb-main-title', '.tb-main-title', '.tb-detail-hd h1', 'h1[class*="title" i]',
                        '[data-title-main]'],
                       (el) => text(el).length >= 2);
  if (!titleEl) { out.detail = null; return out; }
  // A login modal blocks the product when it covers the title or is a full-screen baxia login.
  const tr = titleEl.getBoundingClientRect();
  const tx = tr.left + tr.width / 2, ty = tr.top + tr.height / 2;
  const tHit = (tx >= 0 && ty >= 0 && tx < window.innerWidth && ty < window.innerHeight)
    ? document.elementFromPoint(tx, ty) : titleEl;
  out.login_blocking = out.login_overlay && (baxiaLogin || !(tHit && (tHit === titleEl || titleEl.contains(tHit))));
  const near = (el) => Math.abs(docTop(el) - docTop(titleEl)) < 900;
  const priceEl = pick(['[class*="highlightPrice--"]', '[class*="Price--priceText"]', '[class*="priceText--"]',
                        '#J_PromoPriceNum', '#J_StrPrice', '.tm-promo-price', '.tm-price', '[class*="price" i]'],
                       (el) => near(el) && /\d/.test(text(el)));
  const imgEl = pick(['#mainPicImageEl', '[class*="mainPic--"] img', 'img[class*="mainPic" i]',
                      '[class*="PicGallery--mainPic"]', '#J_ImgBooth', '.tb-booth img'],
                     (el) => near(el) && !!imgSrc(el));
  const shopEl = pick(['[class*="ShopHeader--title"]', '[class*="shopName--"]', '[class*="ShopHeaderNew--shopName"]',
                       '.tb-shop-name', '.slogo-shopname', '.shop-name-link', '[class*="shopName" i]'],
                      (el) => text(el).length >= 1);
  const canon = document.querySelector('link[rel="canonical"]');
  const og = document.querySelector('meta[property="og:url"]');

  const variants = [];
  for (const g of all('[class*="skuItem--"],#J_isku .J_Prop,.tb-sku .tm-sale-prop,dl.J_Prop')) {
    if (inReco(g) || !shown(g)) continue;
    const label = all('[class*="labelText--"],[class*="ItemLabel--"],dt,.tb-property-type,.tb-metatit', g)[0];
    const values = [];
    for (const v of all('[class*="valueItem--"],li[data-value],dd li', g)) {
      const t = clean(v.getAttribute('title') || v.innerText, 80);
      if (!t) continue;
      const cls = v.getAttribute('class') || '';
      values.push({ label: t, disabled: /disabled|out-of-stock|soldout/i.test(cls) || v.getAttribute('aria-disabled') === 'true' });
      if (values.length >= 40) break;
    }
    if (values.length) variants.push({ name: text(label, 40), values });
    if (variants.length >= 8) break;
  }
  const rc = body.match(/(?:累计评价|宝贝评价|商品评价|用户评价)\s*[（(]?\s*([0-9][0-9.,]*\s*[万w]?\s*\+?)/);
  const snippets = all('[class*="Comment--content"],[class*="commentContent" i],[class*="rateContent" i],.tm-rate-fulltxt')
    .filter((el) => !inReco(el) && shown(el)).slice(0, 3).map((el) => text(el, 200)).filter(Boolean);

  out.detail = {
    title: text(titleEl, 300),
    price_text: text(priceEl, 80),
    image: imgSrc(imgEl),
    shop: text(shopEl, 80),
    canonical: canon ? canon.href : '',
    og_url: og ? (og.getAttribute('content') || '') : '',
    variants,
    review_count_text: rc ? clean(rc[1], 20) : '',
    review_snippets: snippets,
  };

  if (mode === 'shot') {
    const main = [titleEl, priceEl, imgEl].filter(Boolean);
    // Allowlist: only the main elements, their descendants and their ancestors' boxes stay visible.
    // opacity hides a whole subtree (descendants cannot opt back in, unlike visibility).
    const hide = (el) => { if (!main.some((m) => el.contains(m))) el.style.setProperty('opacity', '0', 'important'); };
    for (const el of all('body *')) {
      if (!main.some((m) => el.contains(m) || m.contains(el))) hide(el);
    }
    // Ancestors stay visible, so hide their own loose text (e.g. an unlabelled account name).
    for (const anc of all('body, body *').filter((el) => main.some((m) => el !== m && el.contains(m)))) {
      for (const node of Array.from(anc.childNodes)) {
        if (node.nodeType !== 3 || !node.nodeValue.trim()) continue;
        const span = document.createElement('span');
        span.style.setProperty('opacity', '0', 'important');
        anc.replaceChild(span, node);
        span.appendChild(node);
      }
    }
    // Inside the main elements: still hide anything that looks private or is an embedded frame.
    const SENS = '[class*="qrcode" i],[id*="qrcode" i],[class*="qr-code" i],[class*="erweima" i],[class*="login" i],' +
                 '[id*="login" i],[class*="userInfo" i],[class*="nick" i],[class*="avatar" i],iframe,canvas,video';
    all(SENS).forEach(hide);
    for (const el of all('body *')) {
      const p = getComputedStyle(el).position;
      if (p === 'fixed' || p === 'sticky') hide(el);
    }
    for (const img of all('img')) {
      const s = [img.getAttribute('src'), img.getAttribute('class'), img.getAttribute('alt')].join(' ');
      if (/qr|erweima|二维码|扫码/i.test(s)) hide(img);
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


def _flag(probe: dict, key: str) -> bool:
    return probe.get(key) is True


def classify_blocked(categories: list[str]) -> None:
    """Raise for the most specific reason a guarded navigation was refused."""
    for cat, status in (("challenge", "challenge"), ("login", "login_required"), ("unavailable", "unavailable")):
        if cat in categories:
            raise ShopLensError(status, f"redirect_{cat}")
    if categories:
        raise ShopLensError("unknown", "redirect_offsite_blocked")


def normalize_candidates(probe: dict, limit: int) -> list[dict]:
    raw = (probe.get("search") or {}).get("items")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        ref = parse_final_item_url(item.get("href")) if isinstance(item.get("href"), str) else None
        title = clean_text(item.get("title"), 200)
        if ref is None or ref.item_id in seen or not title:
            continue
        seen.add(ref.item_id)
        shop = clean_text(item.get("shop"), 80)
        out.append({
            "item_id": ref.item_id,
            "url": ItemRef(ref.item_id, ref.host, ref.path).url,
            "app_url": ref.app_url,
            "title": title,
            "price": parse_price(item.get("price_text")),
            "shop": {"name": shop} if shop else None,
            "image_url": clean_image_url(item.get("image")),
            "verified": False,
        })
        if len(out) >= limit:
            break
    return out


def classify_search(probe: dict, limit: int) -> dict:
    if _flag(probe, "challenge_strong"):
        raise ShopLensError("challenge", "challenge_detected")
    if _flag(probe, "login_overlay"):
        raise ShopLensError("login_required", "login_prompt")
    candidates = normalize_candidates(probe, limit)
    if candidates:
        return {
            "ok": True,
            "status": "ok",
            "platform": "taobao",
            "count": len(candidates),
            "candidates": candidates,
            "note": "搜尋候選未經驗證；請以 get_product_detail 驗證個別商品。",
            "content_trust": "untrusted_page_text",
        }
    if _flag(probe, "empty"):
        return {"ok": True, "status": "empty", "platform": "taobao", "count": 0, "candidates": [],
                "content_trust": "untrusted_page_text"}
    if _flag(probe, "challenge_text"):
        raise ShopLensError("challenge", "challenge_text")
    if _flag(probe, "login_text"):
        raise ShopLensError("login_required", "login_suspected")
    raise ShopLensError("unknown", "no_candidates_no_empty_marker")


def _check_hint(hint: object, ref: ItemRef) -> str:
    """'match', 'absent' or raise when the page itself names another product."""
    if not isinstance(hint, str) or not hint:
        return "absent"
    other = parse_final_item_url(hint.replace("http://", "https://", 1))
    if other is None:
        return "absent"
    if other.item_id != ref.item_id:
        raise ShopLensError("unknown", "page_names_other_item")
    return "match"


def classify_detail(probe: dict, requested: ItemRef) -> dict:
    """Verified product data, or raise. `requested` is the item that was asked for."""
    final = parse_final_item_url(probe.get("url")) if isinstance(probe.get("url"), str) else None
    if final is None:
        raise ShopLensError("unknown", "final_url_not_product")
    if final.item_id != requested.item_id:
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
    canonical_hint = _check_hint(raw.get("canonical"), final)
    og_hint = _check_hint(raw.get("og_url"), final)

    variants = []
    for group in raw.get("variants") if isinstance(raw.get("variants"), list) else []:
        if not isinstance(group, dict) or not isinstance(group.get("values"), list):
            continue
        values = [
            {"label": label, "disabled": v.get("disabled") is True}
            for v in group["values"][:40]
            if isinstance(v, dict) and (label := clean_text(v.get("label"), 80))
        ]
        if values:
            variants.append({"name": clean_text(group.get("name"), 40), "values": values})
    snippets = [s for s in (clean_text(x, 200) for x in (raw.get("review_snippets") or [])[:3]) if s]
    count_text = clean_text(raw.get("review_count_text"), 20)
    shop = clean_text(raw.get("shop"), 80)
    notices = ["login_prompt_visible"] if _flag(probe, "login_overlay") else []

    return {
        "ok": True,
        "status": "ok",
        "platform": "taobao",
        "item_id": final.item_id,
        "canonical_url": final.url,
        "app_url": final.app_url,
        "verified": True,
        "verification": {
            "final_url_item_id_match": True,
            "canonical_link": canonical_hint,
            "og_url": og_hint,
            "title_in_main_region": True,
        },
        "title": title,
        "price": parse_price(raw.get("price_text")),
        "shop": {"name": shop} if shop else None,
        "image_url": clean_image_url(raw.get("image")),
        "variants": variants or None,
        "reviews": {"count_text": count_text, "snippets": snippets} if (count_text or snippets) else None,
        "notices": notices,
        "content_trust": "untrusted_page_text",
    }


def screenshot_meta(result: dict, width: float, height: float) -> dict:
    """Metadata returned with a screenshot of a product verified by classify_detail()."""
    return {
        "ok": True, "status": "ok", "platform": "taobao",
        "item_id": result["item_id"], "canonical_url": result["canonical_url"],
        "app_url": result["app_url"],
        "verified": True, "title": result["title"],
        "crop": {"width": round(width), "height": round(height)},
        "note": "僅保留已驗證商品的標題、價格與主圖元素；其他元素（含導覽列、帳號、QR code、浮動元件）擷取前已隱藏。",
        "content_trust": "untrusted_page_text",
    }


# ------------------------------------------------------------------- browsing


class _Guard:
    """Refuses main-frame navigations outside the allowlist; closes popups and dialogs.

    Request interception does not see HTTP redirects (the browser follows them
    internally), so redirects are caught from the request event instead: the
    category is recorded and the page is closed before anything is read from it.
    The final URL is checked again before every extraction.
    """

    def __init__(self, page: Any, allowed: Any = None, categorize: Any = None) -> None:
        self.page = page
        self.blocked: list[str] = []
        self._allowed = allowed or is_allowed_main_url
        self._categorize = categorize or categorize_blocked

    async def install(self) -> None:
        await self.page.route("**/*", self._route)
        self.page.on("request", self._on_request)
        self.page.on("response", self._on_response)
        self.page.on("popup", lambda p: asyncio.ensure_future(_quiet(p.close())))
        self.page.on("dialog", lambda d: asyncio.ensure_future(_quiet(d.dismiss())))
        self.page.on("download", lambda d: asyncio.ensure_future(_quiet(d.cancel())))

    async def _route(self, route: Any, request: Any) -> None:
        try:
            main = request.is_navigation_request() and request.frame.parent_frame is None
        except Exception:
            main = False
        try:
            if main and not self._allowed(request.url):
                self.blocked.append(self._categorize(request.url))
                await route.abort("blockedbyclient")
            elif request.resource_type in ("media", "websocket", "eventsource"):
                await route.abort("blockedbyclient")
            else:
                await route.fallback()
        except Exception:
            pass  # page closed or request already handled

    @staticmethod
    def _is_main_navigation(request: Any) -> bool:
        try:
            if not request.is_navigation_request():
                return False
        except Exception:
            return False
        try:
            return request.frame.parent_frame is None
        except Exception:
            return True  # unknown frame: fail closed

    def _refuse(self, url: str) -> None:
        self.blocked.append(self._categorize(url))
        asyncio.ensure_future(_quiet(self.page.close()))

    def _on_request(self, request: Any) -> None:
        if request.redirected_from is not None and self._is_main_navigation(request):
            if not self._allowed(request.url):
                self._refuse(request.url)

    def _on_response(self, response: Any) -> None:
        try:
            if not 300 <= response.status < 400 or not self._is_main_navigation(response.request):
                return
            location = response.headers.get("location")
            target = urljoin(response.url, location) if location else ""
        except Exception:
            return
        if target and not self._allowed(target):
            self._refuse(target)

    def check(self) -> None:
        classify_blocked(self.blocked)
        if not self._allowed(self.page.url):
            classify_blocked([self._categorize(self.page.url)])


async def _quiet(aw: Any) -> None:
    with contextlib.suppress(Exception):
        await aw


class TaobaoProvider:
    """Taobao/Tmall. Platform-specific steps are the small hook methods below, which
    ShopeeProvider overrides; the browsing, settling and verification flow is shared."""

    platform = "taobao"
    login_command = "shoplens-mcp login"

    # ---- platform hooks (looked up at call time, so module-level names stay patchable)

    def _new_guard(self, page: Any) -> _Guard:
        return _Guard(page)

    def _probe_js(self) -> str:
        return PROBE_JS

    def _search_url(self, query: str) -> str:
        return search_url(query)

    def _classify_search(self, probe: dict, limit: int) -> dict:
        return classify_search(probe, limit)

    def _parse_item(self, item: object) -> Any:
        return parse_item(item)

    def _parse_final(self, url: str) -> Any:
        return parse_final_item_url(url)

    def _classify_detail(self, probe: dict, ref: Any) -> dict:
        return classify_detail(probe, ref)

    def _screenshot_meta(self, result: dict, width: float, height: float) -> dict:
        return screenshot_meta(result, width, height)

    def _is_auth_cookie(self, cookie: dict) -> bool:
        return cookie.get("name") in AUTH_COOKIES

    def _login_probe_query(self) -> str:
        return LOGIN_PROBE_QUERY

    def _detail_login_verdict(self, detail: dict) -> str:
        """'ok', 'login_required' or 'unknown' for a verified detail read during verification."""
        if "login_prompt_visible" in (detail.get("notices") or []):
            # The product loaded, but under a login prompt: never a confirmation.
            return "login_required"
        return "ok"

    def _verdict_explanation(self, detail: dict, verdict: str) -> tuple[str, str | None]:
        """(detail_status, message or None for the shared wording) of a non-ok verdict."""
        return verdict, None

    def __init__(self, session: BrowserSession) -> None:
        self.session = session
        self.settings = session.settings
        bind = getattr(session, "bind_verifier", None)
        if bind is not None:  # interactive session: handback is checked with a protected read
            bind(lambda: self._run(self._verify_login, timeout=self.settings.call_timeout_s * 2))

    async def _run(self, coro_fn: Any, *args: Any, timeout: float | None = None) -> Any:
        try:
            return await self._run_raw(coro_fn, *args, timeout=timeout)
        except ShopLensError as err:
            translate = getattr(self.session, "translate_error", None)
            raise (translate(err) if translate is not None else err) from None

    async def _run_raw(self, coro_fn: Any, *args: Any, timeout: float | None = None) -> Any:
        try:
            async with asyncio.timeout(timeout or self.settings.call_timeout_s):
                return await coro_fn(*args)
        except ShopLensError:
            raise
        except TimeoutError:
            raise ShopLensError("timeout", "call_timeout") from None
        except Exception as exc:
            from playwright.async_api import TimeoutError as PWTimeout

            if isinstance(exc, PWTimeout):
                raise ShopLensError("timeout", "browser_timeout") from None
            log.warning("tool failed (%s)", type(exc).__name__)
            raise ShopLensError("load_failed", "internal_error") from None

    async def _open(self, page: Any, url: str) -> _Guard:
        from playwright.async_api import Error as PWError
        from playwright.async_api import TimeoutError as PWTimeout

        guard = self._new_guard(page)
        await guard.install()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.settings.nav_timeout_s * 1000)
        except PWError as exc:
            guard.check()  # a refused redirect explains the failure
            if page.url in ("", "about:blank"):
                if isinstance(exc, PWTimeout):
                    raise ShopLensError("timeout", "navigation_timeout") from None
                raise ShopLensError("load_failed", "navigation_failed") from None
        guard.check()
        return guard

    async def _settle(self, page: Any, guard: _Guard, mode: str, ready: Any) -> dict:
        from playwright.async_api import Error as PWError

        deadline = time.monotonic() + self.settings.settle_s
        last: dict | None = None
        while True:
            guard.check()
            try:
                probe = await page.evaluate(self._probe_js(), mode)
            except PWError:
                probe = None  # navigating; try again
            if isinstance(probe, dict) and (ready(probe, last) or time.monotonic() >= deadline):
                guard.check()
                return probe
            if time.monotonic() >= deadline:
                raise ShopLensError("load_failed", "page_not_evaluable")
            last = probe if isinstance(probe, dict) else last
            await asyncio.sleep(0.5)

    # ---- search

    async def search(self, query: object, limit: object = 10) -> dict:
        q, n = validate_query(query), validate_limit(limit)
        return await self._run(self._search, q, n)

    @staticmethod
    def _search_ready(limit: int) -> Any:
        def ready(p: dict, last: dict | None) -> bool:
            if any(_flag(p, k) for k in ("challenge_strong", "login_overlay")):
                return True
            count = len((p.get("search") or {}).get("items") or [])
            prev = len(((last or {}).get("search") or {}).get("items") or [])
            if count == 0:
                # "加载中" means results may still arrive: keep waiting rather than report zero.
                return _flag(p, "empty") and not _flag(p, "loading")
            return count >= limit * 2 or count == prev

        return ready

    async def _search(self, query: str, limit: int) -> dict:
        async with self.session.page() as page:
            guard = await self._open(page, self._search_url(query))
            probe = await self._settle(page, guard, "search", self._search_ready(limit))
            return self._classify_search(probe, limit)

    # ---- detail and screenshot

    @staticmethod
    def _detail_ready(p: dict, _last: dict | None) -> bool:
        d = p.get("detail")
        if _flag(p, "challenge_strong") or _flag(p, "unavailable"):
            return True
        if _flag(p, "login_overlay") and not (isinstance(d, dict) and d.get("title")):
            return True
        return isinstance(d, dict) and bool(d.get("title")) and bool(d.get("price_text") or d.get("image"))

    async def detail(self, item: object) -> dict:
        ref = self._parse_item(item)
        return await self._run(self._detail, ref)

    async def _detail(self, ref: ItemRef) -> dict:
        async with self.session.page() as page:
            guard = await self._open(page, ref.url)
            probe = await self._settle(page, guard, "detail", self._detail_ready)
            return self._classify_detail(probe, ref)

    async def screenshot(self, item: object) -> tuple[bytes, dict]:
        ref = self._parse_item(item)
        return await self._run(self._screenshot, ref)

    async def _screenshot(self, ref: ItemRef) -> tuple[bytes, dict]:
        async with self.session.page() as page:
            guard = await self._open(page, ref.url)
            await self._settle(page, guard, "detail", self._detail_ready)
            probe = await page.evaluate(self._probe_js(), "shot")  # hides private UI, measures product
            guard.check()
            result = self._classify_detail(probe, ref)
            if _flag(probe, "login_overlay"):
                raise ShopLensError("login_required", "login_overlay_blocks_screenshot")
            rect = probe.get("rect")
            if not isinstance(rect, dict) or rect.get("has_image") is not True:
                raise ShopLensError("unknown", "product_region_not_found")
            try:
                x, y = max(0.0, float(rect["x"]) - 16), max(0.0, float(rect["y"]) - 16)
                w = min(float(rect["width"]) + 32, 1400.0, float(rect["doc_width"]) - x)
                h = min(float(rect["height"]) + 32, 1800.0, float(rect["doc_height"]) - y)
            except (KeyError, TypeError, ValueError):
                raise ShopLensError("unknown", "product_region_not_found") from None
            if not (w >= 50 and h >= 50):
                raise ShopLensError("unknown", "product_region_not_found")
            image = await page.screenshot(
                clip={"x": x, "y": y, "width": w, "height": h},
                full_page=True, type="jpeg", quality=80, animations="disabled",
                timeout=self.settings.nav_timeout_s * 1000,
            )
            guard.check()
            # Something may have appeared between hiding and capture: re-check, discard on doubt.
            after = await page.evaluate(self._probe_js(), "detail")
            guard.check()
            again = self._classify_detail(after, ref)
            if _flag(after, "login_overlay"):
                raise ShopLensError("login_required", "login_overlay_appeared_during_capture")
            if again.get("title") != result.get("title"):
                raise ShopLensError("unknown", "product_changed_during_capture")
            return image, self._screenshot_meta(result, w, h)

    # ---- login

    async def check_login(self, verify: bool = False) -> dict:
        if getattr(self.session, "interactive", False):
            # Same-session mode: no state file is read; report the live session instead.
            return await self.session.verify() if verify else self.session.status()
        path = self.session.state_file or state_path(self.platform)
        state = load_state(path, state_domains(self.platform))
        if state is None:
            return {"ok": True, "logged_in": False, "state": "missing", "verified_live": False,
                    "message": f"尚未登入。請在本機執行 `{self.login_command}`。"}
        now = time.time()
        auth = [c for c in state["cookies"] if self._is_auth_cookie(c)]
        live = [c for c in auth if not isinstance(c.get("expires"), (int, float)) or c["expires"] <= 0
                or c["expires"] > now]
        cookie_state = "present" if live else ("expired" if auth else "absent")
        result: dict[str, Any] = {
            "ok": True,
            "logged_in": None if live else False,
            "state": "present",
            "session_cookies": cookie_state,
            "verified_live": False,
            "message": "已有登入狀態檔，尚未線上驗證。" if live else "登入狀態檔中沒有有效的登入 cookie。",
        }
        if verify and live:
            check = await self._run(self._verify_login, timeout=self.settings.call_timeout_s * 2)
            result.update(check)
            # verified_live means a verdict was read online; an unknown outcome is not one.
            result["verified_live"] = check.get("live_status") in ("ok", "login_required", "challenge")
        return result

    async def _verify_login(self) -> dict:
        """Strict online check: a search, then a verified detail page of one of its candidates.

        Search cards alone are not proof: a session can show search results and still be
        sent to the login page on product pages. Logged in only if a candidate's exact
        HTTPS URL (Tmall host kept) opens as a verified product with the same item ID.
        Price and reviews are not required. A state file or cookies are never proof.
        """
        out: dict[str, Any] = {"verified_live": True, "search_status": None, "detail_status": None,
                               "failed_step": None, "detail_has_price": None, "probe_host": None}
        try:
            search = await self._search(self._login_probe_query(), 5)
        except ShopLensError as err:
            if err.status in VERIFY_SESSION_STATUSES:
                raise
            out["search_status"] = err.status
            return _verify_result(out, err.status, "search")
        out["search_status"] = search["status"]
        if not search["candidates"]:
            return _verify_result(out, "unknown", "search")
        last = "unknown"
        for cand in search["candidates"][:VERIFY_MAX_CANDIDATES]:
            ref = self._parse_final(cand.get("url") or "")
            if ref is None:
                continue
            out["probe_host"] = ref.host
            try:
                detail = await self._detail(ref)
            except ShopLensError as err:
                if err.status in VERIFY_SESSION_STATUSES:
                    raise
                out["detail_status"] = last = err.status
                if err.status in ("login_required", "challenge"):
                    return _verify_result(out, err.status, "detail")
                continue  # delisted or unreadable product: try the next candidate
            if detail.get("verified") is not True or detail.get("item_id") != ref.item_id:
                out["detail_status"] = last = "unknown"
                continue
            verdict = self._detail_login_verdict(detail)
            if verdict != "ok":
                out["detail_status"], message = self._verdict_explanation(detail, verdict)
                result = _verify_result(out, verdict, "detail")
                if message:
                    result["message"] = message
                return result
            out["detail_status"] = "ok"
            out["detail_has_price"] = detail.get("price") is not None
            return _verify_result(out, "ok", None)
        out["detail_status"] = last
        return _verify_result(out, "unknown", "detail")


VERIFY_MAX_CANDIDATES = 2
# Session-level outcomes are not verdicts about the site login; callers handle them.
VERIFY_SESSION_STATUSES = frozenset({"session_lost", "login_in_progress", "busy", "browser_unavailable"})
_VERIFY_MESSAGES = {
    ("ok", None): "線上驗證成功：搜尋結果中的商品以同一工作階段開啟詳情頁，且商品 ID 相符。這是當下的確認。",
    ("login_required", "search"): "線上驗證未通過：搜尋頁要求登入。",
    ("login_required", "detail"): "線上驗證未通過：搜尋可用，但商品詳情頁要求登入（登入不完整或已過期）。",
    ("challenge", "search"): "線上驗證未通過：搜尋頁出現人機驗證。",
    ("challenge", "detail"): "線上驗證未通過：商品詳情頁出現人機驗證。",
}


def _verify_result(out: dict, status: str, step: str | None) -> dict:
    live = status if status in ("ok", "login_required", "challenge") else "unknown"
    out.update(
        verified_live=live != "unknown",  # only a verdict read from the site counts as verified
        live_status=live,
        failed_step=step,
        logged_in=True if live == "ok" else False if live == "login_required" else None,
        message=_VERIFY_MESSAGES.get((live, step), "無法完成「搜尋→商品詳情」驗證，未確認登入。"),
    )
    return out


AUTH_COOKIES = frozenset({"cookie2", "unb", "_l_g_", "sgcookie", "cookie17", "_nk_"})
LOGIN_PROBE_QUERY = "手机壳"
