"""Price and restock watcher for a small personal watchlist.

Run what's due:      python watch.py        (each item/shop has its own "every")
Check everything:    python watch.py --all
Test one URL:        python watch.py --test <url>
Test a shop search:  python watch.py --search "geek zone"
Compare with imports: python watch.py --compare
Show price history:  python watch.py --history <url>
Send a test alert:   python watch.py --test-alert
Keep running:        python watch.py --loop     (start_watcher.bat; stop with --stop, check with --status)
Send the summary:    python watch.py --summary
Show cinema sessions: python watch.py --cinemas          (or --cinemas "エンドゲーム" to try another film)
Scan a shop sitemap: python watch.py --sitemap takealot  (finds listings the shop hides from search)

Reads watchlist.yaml, checks each product, stores results in history.db,
and alerts (ntfy, Discord and/or email) only when something changes. Also watches
Japanese cinemas for a film's showtimes (the "cinemas" section of watchlist.yaml).
"""

import argparse
import gzip
import html
import json
import os
import random
import re
import smtplib
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
import yaml

HERE = Path(__file__).resolve().parent
WATCHLIST = HERE / "watchlist.yaml"
DB_PATH = HERE / "history.db"
LOG_PATH = HERE / "watch.log"
SECRETS = HERE / "secrets.yaml"  # private settings, git-ignored

# Settings that identify you or let someone read or send your alerts.
SECRET_KEYS = {"ntfy": ["topic", "server"], "email": ["from", "to", "app_password"],
               "discord": ["webhook"]}
# The Gmail app password is read straight from WATCHER_GMAIL_APP_PASSWORD in notify().
SECRET_ENV = {("ntfy", "topic"): "WATCHER_NTFY_TOPIC", ("discord", "webhook"): "WATCHER_DISCORD_WEBHOOK"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"
    ),
    "Accept-Language": "en-ZA,en;q=0.9",
}


@dataclass
class Result:
    title: str | None = None
    price: float | None = None
    in_stock: bool | None = None
    note: str = ""  # e.g. "pre-order", or which parser was used
    source: str = ""
    cart_url: str | None = None  # a link to buy the chosen offer (Amazon: that seller pinned)


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


_cfg_now = {}     # the last config load_config() read, for alerts raised deep in get()
_blocked = {}     # host -> [first refusal, rang] for hosts under ring_when_blocked
_blocked_lock = threading.Lock()


def note_answer(url, status):
    """ring_when_blocked: {host: minutes} in watchlist.yaml. EKD shuts the watcher out with
    403s right around its drops (10 and 12 Nov 2026), so a host that keeps refusing for that
    many minutes rings the phone once ("check it yourself"), and says so when it answers again."""
    rules = _cfg_now.get("ring_when_blocked") or {}
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if host not in rules:
        return
    alert = None
    with _blocked_lock:
        if status in (403, 429):
            b = _blocked.setdefault(host, [time.time(), False])
            mins = (time.time() - b[0]) / 60
            if not b[1] and mins >= float(rules[host] or 10):
                b[1] = True
                alert = "blocked"
        elif 200 <= status < 300 and host in _blocked:
            since, rang = _blocked.pop(host)
            mins = (time.time() - since) / 60
            alert = "back" if rang else None
    if alert == "blocked":
        log(f"BLOCKED {host}: refusing the watcher for {mins:.0f} minutes, ringing")
        notify(_cfg_now, f"{host} is blocking the watcher - check it yourself now",
               f"{host} has refused every read for {mins:.0f} minutes (HTTP {status}). It has done "
               "this right as stock went up before, so a drop may be live and the watcher can't see it.",
               url=f"https://{host}/", urgent=True, ring=True)
    elif alert == "back":
        log(f"UNBLOCKED {host}: answering again after {mins:.0f} minutes")
        notify(_cfg_now, f"{host} is answering the watcher again",
               f"Blocked for {mins:.0f} minutes; reads are back to normal.", error=True)


def get(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=30, **kw)
    note_answer(url, r.status_code)
    r.raise_for_status()
    # requests assumes Latin-1 when the server names no charset; shop pages are UTF-8.
    if "charset" not in r.headers.get("content-type", "").lower():
        r.encoding = "utf-8"
    return r


def to_price(value):
    """Turn '1,299.90', 'R 899,90', '899.9' or 89990 (cents, handled by caller) into a float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d,.]", "", str(value))
    if not s:
        return None
    # "899,90" -> decimal comma; "2,650.00" -> thousands comma
    if "," in s and "." not in s and re.search(r",\d{2}$", s):
        s = s.replace(",", ".")
    s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Shop adapters
# --------------------------------------------------------------------------

def fetch_shopify(url):
    """Shopify exposes /products/<handle>.js with prices in cents and availability."""
    base = url.split("?")[0].rstrip("/")
    try:
        data = get(base + ".js").json()
        price = data.get("price")
        return Result(
            title=data.get("title"),
            price=price / 100 if price is not None else None,
            in_stock=bool(data.get("available")),
            source="shopify-json",
        )
    except Exception:
        # Some Shopify stores block the .js endpoint; fall back to the page.
        return fetch_html(url)


def fetch_woocommerce(url):
    """WooCommerce Store API: /wp-json/wc/store/v1/products?slug=<slug>."""
    m = re.search(r"/product/([^/?#]+)", url)
    if m:
        p = urlparse(url)
        api = f"{p.scheme}://{p.netloc}/wp-json/wc/store/v1/products"
        try:
            items = get(api, params={"slug": m.group(1)}).json()
            if items:
                return woo_result(items[0])
        except Exception:
            pass
    return fetch_html(url)


def parse_jsonld(page):
    """Find a schema.org Product in JSON-LD blocks."""
    for block in re.findall(
        r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I
    ):
        try:
            data = json.loads(block.strip())
        except Exception:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            if "@graph" in node:
                stack.append(node["@graph"])
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" in types or "ProductGroup" in types:
                offers = node.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                if not offers and node.get("hasVariant"):
                    # ProductGroup (e.g. Toy Kingdom): offers live on each variant.
                    # Use the cheapest variant, preferring ones in stock.
                    variants = [v.get("offers") for v in node["hasVariant"]
                                if isinstance(v, dict) and isinstance(v.get("offers"), dict)]
                    variants = [o for o in variants if to_price(o.get("price")) is not None]
                    if variants:
                        stocked = [o for o in variants
                                   if re.search(r"InStock|PreOrder", str(o.get("availability", "")))]
                        offers = min(stocked or variants, key=lambda o: to_price(o["price"]))
                if offers.get("@type") == "AggregateOffer":
                    price = offers.get("lowPrice") or offers.get("price")
                else:
                    price = offers.get("price")
                    if price is None:
                        spec = offers.get("priceSpecification") or {}
                        if isinstance(spec, list):
                            spec = spec[0] if spec else {}
                        price = spec.get("price")
                avail = str(offers.get("availability", ""))
                in_stock = None
                note = ""
                if avail:
                    in_stock = bool(re.search(r"InStock|LimitedAvailability|OnlineOnly", avail))
                    if "PreOrder" in avail:
                        in_stock, note = True, "pre-order"
                return Result(
                    title=node.get("name"),
                    price=to_price(price),
                    in_stock=in_stock,
                    note=note,
                    source="json-ld",
                )
    return None


def meta(page, prop):
    m = re.search(
        rf'<meta[^>]+(?:property|name|itemprop)=["\']{re.escape(prop)}["\'][^>]*content=["\']([^"\']*)',
        page, re.I,
    ) or re.search(
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name|itemprop)=["\']{re.escape(prop)}["\']',
        page, re.I,
    )
    return html.unescape(m.group(1)) if m else None


def stock_from_text(page):
    """Last-resort stock guess from the main product area of the page."""
    # Magento: <div class="stock available"> / <div class="stock unavailable">
    if re.search(r'class="[^"]*\bstock\s+unavailable\b', page):
        return False
    if re.search(r'class="[^"]*\bstock\s+available\b', page):
        return True
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).lower()
    if re.search(r"\b(out of stock|sold out|currently unavailable|notify me when)\b", text):
        return False
    if re.search(r"\b(add to cart|add to basket|in stock)\b", text):
        return True
    return None


def parse_html(page):
    res = parse_jsonld(page) or Result(source="html")
    if res.title is None:
        res.title = meta(page, "og:title")
    if res.title is None:
        m = re.search(r"<title>([^<|]+)", page)
        res.title = html.unescape(m.group(1)).strip() if m else None
    if res.price is None:
        res.price = to_price(
            meta(page, "product:price:amount")
            or meta(page, "og:price:amount")
            or meta(page, "price")
        )
        if res.price is not None and res.source == "html":
            res.source = "meta-tags"
    if res.price is None:
        # Target embeds its product data as JSON in the page.
        m = re.search(r'\\?"current_retail\\?"\s*:\s*([\d.]+)', page)
        if m:
            res.price, res.source = float(m.group(1)), "embedded-json"
    # Next.js shops (e.g. Mithril Vault) embed each variant's stock count in the page data.
    variants = re.findall(r'\\?"price\\?":([\d.]+),\\?"compareAt\\?":[^,]*,\\?"quantity\\?":(\d+)', page)
    if variants and res.in_stock is None:
        res.in_stock = any(int(q) > 0 for _, q in variants)
        if res.price is None:
            # The shown price, so cents vs rand in the data doesn't matter; none while sold out.
            body = re.sub(r"<script.*?</script>|<[^>]+>", " ", page.split("<h1", 1)[-1], flags=re.S)
            m = re.search(r"\bR\s?(\d[\d ,]*(?:\.\d\d)?)", body)
            res.price = to_price(m.group(1)) if m else None
        res.source = "embedded-json"
    if res.in_stock is None:
        # WooCommerce: <p class="stock out-of-stock"> under the product, or its own buy button
        # (single_add_to_cart_button, which reads "Pre-Order Now!" at some shops). Related
        # products further down use other classes, so they don't count.
        woo = re.search(r'<p class="stock ([a-z-]+)', page)
        button = re.search(r'<button[^>]*\bsingle_add_to_cart_button\b[^>]*>\s*([^<]*)', page)
        if woo:
            res.in_stock = woo.group(1) in ("in-stock", "available-on-backorder")
        elif button:
            res.in_stock = True
        if res.in_stock and button and re.search(r"pre-?order", button.group(1), re.I):
            res.note = "pre-order"
    if res.in_stock is None:
        m = re.search(r'\\?"availability_status\\?"\s*:\s*\\?"([A-Z_]+)', page)
        if m:
            res.in_stock = m.group(1) in ("IN_STOCK", "LIMITED_STOCK", "PRE_ORDER_SELLABLE")
            if m.group(1).startswith("PRE_ORDER"):
                res.note = "pre-order"
    if re.search(r"exclusively in stores|in-store only|available in stores only", page, re.I):
        res.in_stock, res.note = False, "in-store only"
    if res.in_stock is None:
        avail = (meta(page, "product:availability") or meta(page, "og:availability") or "").lower()
        if avail:
            res.in_stock = avail.replace(" ", "") in ("instock", "in_stock", "available", "preorder")
        else:
            res.in_stock = stock_from_text(page)
    if not res.note and re.search(r"pre-?order now|available for pre-?order", page, re.I):
        res.note = "pre-order"
    if res.in_stock and res.note == "pre-order" and re.search(
            r"notify me when (it'?s )?(back )?in stock", re.sub(r"<[^>]+>", " ", page), re.I):
        # Marked PreOrder in the hidden data, but the page offers "notify me" instead of a
        # buy button (e.g. Multiverse): pre-orders are full.
        res.in_stock = False
    return res


def fetch_html(url):
    return parse_html(get(url).text)


def fetch_rendered(url):
    """For JavaScript-heavy pages. Needs: pip install playwright && playwright install chromium"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=HEADERS["User-Agent"])
        page.goto(url, wait_until="networkidle", timeout=60000)
        content = page.content()
        browser.close()
    res = parse_html(content)
    res.source = "playwright+" + res.source
    return res


TARGET_API = "https://redsky.target.com/redsky_aggregations/v1/web"
TARGET_KEY = "9f36aeafbe60771e321a7cc95a78140772ab3e96"  # the public key target.com's own pages use


def fetch_target(url):
    """Target builds its pages with JavaScript; read its product API instead.

    Stock is the ship-to-home status, which is what a forwarder address needs.
    """
    m = re.search(r"/A-(\d+)", url)
    if not m:
        return fetch_html(url)
    tcin = m.group(1)
    p = get(f"{TARGET_API}/pdp_client_v1", params={
        "key": TARGET_KEY, "tcin": tcin, "pricing_store_id": "3991"}).json()["data"]["product"]
    price = (p.get("price") or {}).get("current_retail")
    title = ((p.get("item") or {}).get("product_description") or {}).get("title")
    res = Result(title=html.unescape(title) if title else None, price=to_price(price), source="target-api")
    try:
        f = get(f"{TARGET_API}/product_fulfillment_v1", params={
            "key": TARGET_KEY, "tcin": tcin, "store_id": "1263", "required_store_id": "1263",
            "zip": "19801", "state": "DE", "is_bot": "false"}).json()["data"]["product"]["fulfillment"]
        status = (f.get("shipping_options") or {}).get("availability_status", "")
        res.in_stock = status in ("IN_STOCK", "LIMITED_STOCK", "PRE_ORDER_SELLABLE")
        if status.startswith("PRE_ORDER"):
            res.note = "pre-order"
    except Exception:
        pass
    return res


def target_stock(fulfillment):
    """Ship-to-home status: (in stock, pre-order, how many Target says it can sell, or None)."""
    ship = (fulfillment or {}).get("shipping_options") or {}
    status = ship.get("availability_status", "")
    return (status in ("IN_STOCK", "LIMITED_STOCK", "PRE_ORDER_SELLABLE"), status.startswith("PRE_ORDER"),
            ship.get("available_to_promise_quantity"))


def search_target(s, pause):
    """A fixed list of Target TCINs (the number after /A- in the link), read 20 at a time
    in one request each. Target's own search leaves out what it has sold out of, and fills
    up with marketplace resellers, so items are watched by TCIN, like Amazon's ASINs."""
    found = {}
    tcins = [str(t) for t in as_list(s.get("tcins"))]
    for i in range(0, len(tcins), 20):
        if i:
            pause()
        r = get(f"{TARGET_API}/product_summary_with_fulfillment_v1", params={
            "key": TARGET_KEY, "tcins": ",".join(tcins[i:i + 20]), "store_id": "1263",
            "required_store_id": "1263", "zip": "19801", "state": "DE", "channel": "WEB"})
        for p in ((r.json().get("data") or {}).get("product_summaries")) or []:
            title = ((p.get("item") or {}).get("product_description") or {}).get("title")
            in_stock, pre_order, qty = target_stock(p.get("fulfillment"))
            note = "pre-order" if pre_order else f"{int(qty)} available" if in_stock and qty else ""
            url = f"https://www.target.com/p/-/A-{p['tcin']}"
            res = Result(title=html.unescape(title) if title else None, in_stock=in_stock, note=note,
                         price=to_price((p.get("price") or {}).get("current_retail")), source="target-api")
            if keep(s, url, res):
                found[url] = res
    return found


TAKEALOT_API = "https://api.takealot.com/rest/v-1-14-0"


_seller_names = {}  # Takealot seller id -> name, as seen so far (buybox items carry only the id)


def takealot_offers(d):
    """Every offer on a Takealot product: (seller name or None, price, buyable, pre-order,
    selected). The buybox winner is named in seller_detail, other sellers in other_offers."""
    detail = d.get("seller_detail") or {}
    if detail.get("seller_id"):
        _seller_names[str(detail["seller_id"])] = detail.get("display_name")
    offers = []
    for c in (d.get("other_offers") or {}).get("conditions") or []:
        for o in c.get("items") or []:
            seller = o.get("seller") or {}
            if seller.get("seller_id"):
                _seller_names[str(seller["seller_id"])] = seller.get("display_name")
            if c.get("condition", "New") == "New":
                offers.append((seller.get("display_name"), to_price(o.get("price")), True, False, False))
    for i in (d.get("buybox") or {}).get("items") or []:
        seller_id = (i.get("sponsored_ads_seller_id") or "").lstrip("MR")
        offers.insert(0, (_seller_names.get(seller_id), to_price(i.get("price")),
                          bool(i.get("is_add_to_cart_available")), bool(i.get("is_preorder")),
                          bool(i.get("is_selected"))))
    return offers


def excluded_seller(name, exclude):
    return bool(name) and any(x.lower() in name.lower() for x in exclude or [])


def fetch_takealot(url, exclude_sellers=None):
    """Takealot's product API. A listing stays readable here after it drops out of search,
    which is what happens while it can't be bought. Offers from exclude_sellers (e.g. a
    scalper) are skipped for the cheapest offer from anyone else; with none left, the
    listing counts as not in stock."""
    m = re.search(r"PLID(\d+)", url, re.I)
    if not m:
        return fetch_html(url)
    d = get(f"{TAKEALOT_API}/product-details/PLID{m.group(1)}", params={"platform": "desktop"}).json()
    title = (d.get("core") or {}).get("title") or d.get("title")
    offers = takealot_offers(d)
    buy = next((o for o in offers if o[4]), offers[0] if offers else (None, None, False, False, False))
    if excluded_seller(buy[0], exclude_sellers):
        rest = [o for o in offers if o[2] and o[1] is not None and not excluded_seller(o[0], exclude_sellers)]
        if not rest:
            return Result(title=title, in_stock=False, note=f"only {buy[0]}", source="takealot-api")
        buy = min(rest, key=lambda o: o[1])
    seller, price, buyable, preorder, _ = buy
    note = "pre-order" if preorder else f"sold by {seller}" if seller and buyable else ""
    return Result(title=title, price=price, in_stock=buyable, note=note, source="takealot-api")


class Refused(requests.HTTPError):
    """A shop answered with a bot check instead of the page; counts as HTTP 429 for back-off."""
    def __init__(self, msg):
        super().__init__(msg)
        self.response = type("R", (), {"status_code": 429})()


AOD_OFFER_RE = re.compile(r'<div id="(aod-pinned-offer|aod-offer|aod-footer)"')


def amazon_offers(page):
    """Each offer in Amazon's offer list: (seller, price, buyable, seller id), the pinned
    one first. Offers sold by Amazon itself may have no seller id."""
    starts = [m.start() for m in AOD_OFFER_RE.finditer(page)] + [len(page)]
    offers = []
    for a, b in zip(starts, starts[1:]):
        block = page[a:b]
        if block.startswith('<div id="aod-footer"'):
            break
        whole = re.search(r'class="a-price-whole">([^<]+)<', block)
        frac = re.search(r'class="a-price-fraction">(\d+)<', block)
        seller = re.search(r'id="aod-offer-soldBy".*?Sold by\s*(?:<[^>]+>\s*)*([^<]+?)\s*<', block, re.S)
        seller_id = re.search(r'[?&]seller=([A-Z0-9]+)', block)
        offers.append((html.unescape(seller.group(1)) if seller else None,
                       to_price(f"{whole.group(1)}.{frac.group(1) if frac else '00'}") if whole else None,
                       "submit.addToCart" in block,
                       seller_id.group(1) if seller_id else None))
    return offers


def fetch_amazon(url, exclude_sellers=None, only_sellers=None):
    """Amazon's offer list for one ASIN (about 11 KB, where the product page is 1.4 MB).
    Amazon hides sold-out listings from its search, so listings are watched by ASIN.
    Offers from exclude_sellers are skipped for the cheapest one from anyone else; with
    none left, the listing counts as not in stock. only_sellers keeps just those sellers'
    offers (amazon.com: [Amazon.com], as resellers there always have stock at a mark-up)."""
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", url)
    if not m:
        return fetch_html(url)
    host = urlparse(url).netloc
    page = get(f"https://{host}/gp/product/ajax/aodAjaxMain/",
               params={"asin": m.group(1), "pc": "dp"}).text
    if "validateCaptcha" in page or "api-services-support@amazon.com" in page:
        raise Refused(f"Amazon answered with a robot check for {m.group(1)}")
    title = re.search(r'id="aod-asin-title-text"[^>]*>\s*([^<]+?)\s*<', page)
    title = html.unescape(title.group(1)) if title else None
    offers = amazon_offers(page)
    buyable = [o for o in offers if o[2] and o[1] is not None]
    allowed = [o for o in buyable if not excluded_seller(o[0], exclude_sellers)
               and (not only_sellers or excluded_seller(o[0], only_sellers))]
    if offers and offers[0] in allowed:
        buy = offers[0]  # the offer Amazon pins on top, as before
    elif allowed:
        buy = min(allowed, key=lambda o: o[1])
    else:
        return Result(title=title, in_stock=False,
                      note=f"only {buyable[0][0]}" if buyable else "", source="amazon-offers")
    # amazon.co.za has no add-to-cart link (/gp/aws/cart/add.html is a 404, and its cart
    # only adds on a POST with a CSRF token), so this opens the product page with the chosen
    # seller's offer in the buy box, one tap from the basket.
    cart = f"https://{host}/dp/{m.group(1)}" + (f"?smid={buy[3]}" if buy[3] else "")
    return Result(title=title, price=buy[1], in_stock=True,
                  note=f"sold by {buy[0]}" if buy[0] else "", source="amazon-offers", cart_url=cart)


ADAPTERS = {
    "amazon": fetch_amazon,
    "takealot": fetch_takealot,
    "target": fetch_target,
    "shopify": fetch_shopify,
    "woocommerce": fetch_woocommerce,
    "html": fetch_html,
    "browser": fetch_rendered,
}

# Which adapter each known shop uses. Anything else falls back to "html".
SHOPS = {
    "toykingdom.co.za": "shopify",      # Toy Kingdom (Shopify)
    "ekdonline.com": "woocommerce",     # EKD Online (WordPress + WooCommerce)
    "toysrus.co.za": "html",            # Toys R Us SA (Magento; price in meta tags)
    "sealed.aniware.co.za": "shopify",
    "bigbangshop.co.za": "shopify",     # The Big Bang Shop
    "levelupstore.co.za": "shopify",
    "gstopza.co.za": "shopify",         # Geekstop ZA
    "vitikaimports.co.za": "shopify",
    "geek-zone.co.za": "woocommerce",
    "geekhome.co.za": "woocommerce",    # The Geek Home
    "wizardsworld.co.za": "woocommerce",  # Wizards Books and Games
    "pokestore.co.za": "woocommerce",
    "rocketgrunttcg.co.za": "woocommerce",
    "takealot.com": "takealot",
    "amazon.co.za": "amazon",
    "amazon.com": "amazon",             # US; like Target, it needs a parcel forwarder
    # US shops. None ship to South Africa, so these need a US parcel forwarder.
    "target.com": "target",
    "gamestop.com": "html",
    "pokemoncenter.com": "browser",     # blocks plain requests; needs Playwright
}

# Shops that don't price in rand. Prices from these are converted to a landed rand cost.
CURRENCY = {"target.com": "USD", "amazon.com": "USD", "gamestop.com": "USD", "pokemoncenter.com": "USD"}


def shop_for(url):
    host = urlparse(url).netloc.lower().removeprefix("www.")
    for domain, adapter in SHOPS.items():
        if host == domain or host.endswith("." + domain):
            return domain, adapter
    return host, "html"


def check(url, force_adapter=None, exclude_sellers=None):
    shop, adapter = shop_for(url)
    if (force_adapter or adapter) == "takealot":
        res = fetch_takealot(url, exclude_sellers)
    elif (force_adapter or adapter) == "amazon":
        res = fetch_amazon(url, exclude_sellers)
    else:
        res = ADAPTERS[force_adapter or adapter](url)
    if is_challenge(res.title):
        raise Refused(f"{shop} answered with a bot check")
    # If nothing useful came back, try a real browser if Playwright is installed. Not when a
    # WooCommerce page already said whether it's in stock (EKD shows R 0.00 until a product
    # launches, and its host bot-checks headless browsers).
    if res.price is None and adapter not in ("browser", "amazon", "takealot") and not force_adapter \
            and not (adapter == "woocommerce" and res.in_stock is not None):
        try:
            rendered = fetch_rendered(url)
            if not is_challenge(rendered.title):
                res = rendered
        except ImportError:
            pass
    return shop, res


def is_challenge(title):
    return bool(title) and re.search(r"checking your browser|just a moment|attention required|robot check",
                                     title, re.I) is not None


# --------------------------------------------------------------------------
# Shop-wide searches (find every matching product, including new listings)
# --------------------------------------------------------------------------

def matches(s, title, url):
    text = f"{title or ''} {url}".lower()
    for pattern in s.get("match") or []:
        if not re.search(pattern, text, re.I):
            return False
    for pattern in s.get("exclude") or []:
        if re.search(pattern, text, re.I):
            return False
    return True


def keep(s, url, res):
    if not matches(s, res.title, url):
        return False
    min_price = s.get("min_price")
    return not (min_price and res.price is not None and res.price < min_price)


def shopify_product(base, p):
    variants = p.get("variants") or []
    prices = [to_price(v.get("price")) for v in variants if v.get("price") is not None]
    return f"{base}/products/{p['handle']}", Result(
        title=p.get("title"),
        price=min(prices) if prices else None,
        in_stock=any(v.get("available") for v in variants),
        source="shopify-collection",
    )


def search_shopify_collection(s, pause):
    base = s["shop"].rstrip("/")
    found = {}
    for handle in as_list(s.get("collection")):
        for page in range(1, 6):
            if page > 1:
                pause()
            data = get(f"{base}/collections/{handle}/products.json",
                       params={"limit": 250, "page": page}).json()
            products = data.get("products") or []
            for p in products:
                url, res = shopify_product(base, p)
                if keep(s, url, res):
                    found[url] = res
            if len(products) < 250:
                break
    return found


def search_shopify_suggest(s, pause):
    """Shopify predictive search. Returns at most 10 products per query, so keep queries specific."""
    base = s["shop"].rstrip("/")
    found = {}
    for i, q in enumerate(as_list(s.get("query"))):
        if i:
            pause()
        data = get(f"{base}/search/suggest.json", params={
            "q": q, "resources[type]": "product", "resources[limit]": 10,
            "resources[options][unavailable_products]": "last",
        }).json()
        for p in (data.get("resources", {}).get("results", {}).get("products") or []):
            url = base + p["url"].split("?")[0]
            res = Result(title=html.unescape(p.get("title", "")), price=to_price(p.get("price")),
                         in_stock=bool(p.get("available")), source="shopify-search")
            if keep(s, url, res):
                found[url] = res
    return found


def woo_result(d):
    prices = d.get("prices", {})
    minor = int(prices.get("currency_minor_unit", 2))
    raw = prices.get("price")
    words = f"{(d.get('stock_availability') or {}).get('text', '')} " \
            f"{(d.get('add_to_cart') or {}).get('text', '')} {d.get('name', '')}"
    return Result(
        title=html.unescape(d.get("name", "")),
        price=int(raw) / 10**minor if raw not in (None, "") else None,
        in_stock=bool(d.get("is_in_stock")) and bool(d.get("is_purchasable", True)),
        note="pre-order" if re.search(r"pre-?order", words, re.I) else "",
        source="woo-store-api",
    )


def search_woocommerce(s, pause):
    base = s["shop"].rstrip("/")
    found = {}
    api_worked = False
    for i, q in enumerate(as_list(s.get("query"))):
        if i:
            pause()
        for page in range(1, 6):
            if page > 1:
                pause()
            try:
                r = get(f"{base}/wp-json/wc/store/v1/products",
                        params={"search": q, "per_page": 100, "page": page})
                items = r.json()
            except Exception:
                items = None
            if not isinstance(items, list):
                break
            api_worked = api_worked or bool(items)
            for d in items:
                url = d.get("permalink")
                res = woo_result(d)
                if url and keep(s, url, res):
                    found[url] = res
            if len(items) < 100:
                break
    if api_worked:
        return found
    # Some shops switch the Store API off or return nothing; use the normal search page instead.
    pages = [f"{base}/?s={requests.utils.quote(q)}&post_type=product" for q in as_list(s.get("query"))]
    return search_listing({**s, "listing": pages}, pause)


LINK_RE = re.compile(r'<a\b[^>]*?href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', re.S | re.I)


def search_listing(s, pause):
    """Read category or search pages, pick product links that match, then check each product."""
    candidates = {}
    for i, page_url in enumerate(as_list(s.get("listing"))):
        if i:
            pause()
        page = get(page_url).text
        host = urlparse(page_url).netloc
        for href, text in LINK_RE.findall(page):
            href = requests.compat.urljoin(page_url, html.unescape(href)).split("?")[0]
            if urlparse(href).netloc != host:
                continue
            if s.get("link_pattern") and not re.search(s["link_pattern"], href):
                continue
            label = re.sub(r"<[^>]+>|\s+", " ", text).strip()
            if matches(s, label, href):
                candidates.setdefault(href, label)
    found = {}
    for url in list(candidates)[: s.get("max_products", 40)]:
        pause()
        try:
            _, res = check(url, s.get("adapter"))
        except Exception as e:
            log(f"FAIL  {url}  ({e})")
            continue
        res.title = res.title or candidates[url]
        if keep(s, url, res):
            found[url] = res
    return found


def search_takealot(s, pause):
    """Takealot's own search API. Buyable = an offer you can add to cart now (Takealot's
    warehouse or a marketplace seller who ships in a few days)."""
    found = {}
    for i, q in enumerate(as_list(s.get("query"))):
        if i:
            pause()
        data = get(f"{TAKEALOT_API}/searches/products",
                   params={"qsearch": q}).json()
        for r in ((data.get("sections") or {}).get("products") or {}).get("results") or []:
            pv = r.get("product_views") or {}
            core, buy = pv.get("core") or {}, pv.get("buybox_summary") or {}
            stock = pv.get("stock_availability_summary") or {}
            if not core.get("id"):
                continue
            url = f"https://www.takealot.com/{core.get('slug', 'product')}/PLID{core['id']}"
            prices = buy.get("prices") or []
            status = stock.get("status") or ""
            res = Result(title=core.get("title"), price=to_price(prices[0]) if prices else None,
                         in_stock=bool(buy.get("is_add_to_cart_available")),
                         note="pre-order" if re.search(r"pre-?order", status, re.I) else "",
                         source="takealot-api")
            if res.in_stock and s.get("exclude_sellers"):
                # Search doesn't say who sells it; the product page does.
                pause()
                checked = fetch_takealot(url, s["exclude_sellers"])
                checked.title = checked.title or res.title
                res = checked
            if keep(s, url, res):
                found[url] = res
    return found


_amazon_turn = {}  # where each Amazon search's next batch of ASINs starts


def search_amazon(s, pause):
    """A fixed list of ASINs (Amazon's search needs JavaScript, and leaves out what's sold
    out anyway). Find an ASIN in the product link: amazon.co.za/dp/<ASIN>.
    per_pass: read only that many ASINs per check, taking turns, as Amazon answers HTTP 503
    when asked for all of them every minute."""
    found = {}
    asins = as_list(s.get("asins"))
    n = s.get("per_pass") or len(asins)
    if n < len(asins):
        start = _amazon_turn.get(s.get("name"), 0)
        _amazon_turn[s.get("name")] = (start + n) % len(asins)
        asins = (asins + asins)[start:start + n]
    for i, asin in enumerate(asins):
        if i:
            pause()
        url = f"{s['shop'].rstrip('/')}/dp/{asin}"
        res = fetch_amazon(url, s.get("exclude_sellers"), s.get("only_sellers"))
        if keep(s, url, res):
            found[url] = res
    return found


_amazon_page_turn = {}  # which watched product page each Amazon search reads next for discovery


def amazon_discover(s, con, name, pause):
    """Amazon's search is behind a bot check, but its product pages load and link related
    products. Every `discover_every`, read one watched product page (taking turns) and look
    at the products it links: any new one whose name fits (search_defaults) is read once,
    alerted as a new listing, and tracked like an item. The first time only records them.
    Weak on its own: a page links only a handful of products."""
    key = "amazon-discover:" + name
    if not s.get("discover_every") or not is_due(con, key, {"every": s["discover_every"]}, {}, datetime.now()):
        return {}
    mark_run(con, key, datetime.now())
    asins = as_list(s.get("asins"))
    if not asins:
        return {}
    first = con.execute("SELECT 1 FROM seen WHERE url=?", (key,)).fetchone() is None
    turn = _amazon_page_turn.get(name, random.randrange(len(asins)))
    _amazon_page_turn[name] = turn + 1
    host = urlparse(s["shop"]).netloc
    pause()
    page = get(f"https://{host}/dp/{asins[turn % len(asins)]}").text
    if "validateCaptcha" in page or "api-services-support@amazon.com" in page:
        raise Refused(f"Amazon answered with a robot check for a product page")
    known = set(asins)
    for (u,) in con.execute("SELECT url FROM seen WHERE search=? UNION SELECT url FROM tracked", (name,)):
        known.update(re.findall(r"/dp/([A-Z0-9]{10})", u))
    found = {}
    links = dict((a, slug) for slug, a in re.findall(r'href="/([^"/?#]+)/dp/([A-Z0-9]{10})', page))
    for asin, slug in links.items():
        words = unquote(slug).replace("-", " ")
        url = f"https://{host}/dp/{asin}"
        if asin in known or not matches(s, words, url):
            continue
        pause()
        res = fetch_amazon(url, s.get("exclude_sellers"), s.get("only_sellers"))
        res.title = res.title or words
        if not keep(s, url, res):
            continue
        con.execute("INSERT OR IGNORE INTO tracked (url, name, every, found_by, added) VALUES (?,?,?,?,?)",
                    (url, f"{res.title} ({name})", s.get("discover_track_every", "5m"), name,
                     datetime.now().isoformat(timespec="seconds")))
        res.seed = first
        found[url] = res
    if first:
        con.execute("INSERT OR IGNORE INTO seen (url, search, first_seen) VALUES (?,?,?)",
                    (key, name, datetime.now().isoformat(timespec="seconds")))
    con.commit()
    log(f"Amazon discovery '{name}': {len(links)} linked products on {asins[turn % len(asins)]}, "
        f"{len(found)} new" + (" (first run, no alerts)" if first and found else ""))
    return found


CHECKERS = "https://www.checkers.co.za"


def search_checkers(s, pause):
    """Checkers Sixty60. Stock is per store, so `locations: {name: [lat, lon]}` picks the
    stores that deliver to each place, as the app does from your address. A listing counts
    as in stock if you can order it now in any of them; the note says where."""
    hdrs = {**HEADERS, "Origin": CHECKERS, "Referer": CHECKERS + "/"}

    def post(path, body):
        r = requests.post(CHECKERS + path, json=body, headers=hdrs, timeout=30)
        r.raise_for_status()
        return r.json()

    locations = s.get("locations") or {"": s["location"]}
    found, first = {}, True
    for place, (lat, lon) in locations.items():
        if not first:
            pause()
        first = False
        stores = post("/api/store/fetch-store-contexts?update=true",
                      {"address": {"coordinates": {"latitude": lat, "longitude": lon}}})["storeContexts"]
        if not stores:
            raise ValueError(f"Sixty60 has no store delivering to {place or ''} ({lat}, {lon})")
        for q in as_list(s.get("query")):
            pause()
            data = post("/api/catalogue/get-products-filter", {"storeContexts": stores, "filterData": {
                "filter": {"showAllDisplayVariants": False, "showNotRangedProducts": True,
                           "productListSource": {"search": q},
                           "paginationOptions": {"page": 0, "pageSize": 60},
                           "filterOptions": {"dealsOnly": False, "serviceOptions": []}}}})
            for d in data.get("products") or []:
                url = f"{CHECKERS}/product/{d['id']}"
                in_stock = bool(d.get("isStockAvailable")) and not d.get("outOfStock")
                # Price is 0 for a product the nearby stores don't carry yet.
                res = Result(title=d.get("name"), price=to_price(d.get("price")) or None,
                             in_stock=in_stock, source="sixty60-api",
                             note=" ".join(x for x in (place and f"at {place}", in_stock and
                                           d.get("stockOnHand") and f"({d['stockOnHand']} left)") if x)
                             if in_stock else "")
                if not keep(s, url, res):
                    continue
                old = found.get(url)
                if old is None or (res.in_stock and not old.in_stock) or (old.price is None and not old.in_stock):
                    found[url] = res
    return found


_host_cool = {}  # host -> (resume at, strikes) for product lists, so one refusing shop doesn't stall the rest


def search_products(s, pause):
    """Check a fixed list of product pages directly (urls: plain links, or {url, adapter}).
    The cheapest read there is per product (Shopify .js, WooCommerce ?slug=), so it can run often.
    A shop that answers 403/429/503 is skipped for 2 minutes, doubling to 20, while the rest carry on."""
    found = {}
    for i, entry in enumerate(as_list(s.get("urls"))):
        url, adapter = (entry, s.get("adapter")) if isinstance(entry, str) else (entry["url"], entry.get("adapter", s.get("adapter")))
        host = urlparse(url).netloc
        if _host_cool.get(host, (0, 0))[0] > time.time():
            continue
        if i:
            pause()
        try:
            _, res = check(url, adapter, s.get("exclude_sellers"))
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in BACKOFF_CODES:
                strikes = _host_cool.get(host, (0, 0))[1] + 1
                wait = min(BACKOFF_FIRST * 2 ** (strikes - 1), BACKOFF_MAX)
                _host_cool[host] = (time.time() + wait, strikes)
                log(f"Products '{search_name(s)}': {host} answered HTTP {code}, skipping it for {wait // 60} minutes")
            else:
                log(f"FAIL  {url}  ({e})")
            continue
        if host in _host_cool:
            _host_cool.pop(host)
        if res.price is None and res.in_stock is None:
            continue
        found[url] = res
    return found


SEARCHERS = {
    "products": search_products,
    "checkers": search_checkers,
    "amazon": search_amazon,
    "takealot": search_takealot,
    "target": search_target,
    "shopify-collection": search_shopify_collection,
    "shopify-search": search_shopify_suggest,
    "woocommerce": search_woocommerce,
    "listing": search_listing,
}


def as_list(v):
    return [] if v is None else v if isinstance(v, list) else [v]


def search_shop(s, pause=lambda: None):
    return SEARCHERS[s["type"]](s, pause)


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------

def db():
    con = sqlite3.connect(DB_PATH, timeout=60)  # the loop's two lanes write at the same time
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS checks (
            url TEXT, checked_at TEXT, title TEXT, price REAL,
            in_stock INTEGER, note TEXT, error TEXT
        );
        CREATE INDEX IF NOT EXISTS checks_url ON checks(url, checked_at);
        CREATE TABLE IF NOT EXISTS state (
            url TEXT PRIMARY KEY, price REAL, in_stock INTEGER,
            lowest REAL, fails INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS seen (
            url TEXT PRIMARY KEY, search TEXT, first_seen TEXT, title TEXT
        );
        CREATE TABLE IF NOT EXISTS runs (
            key TEXT PRIMARY KEY, last_run TEXT
        );
        CREATE TABLE IF NOT EXISTS tracked (
            url TEXT PRIMARY KEY, name TEXT, every TEXT, found_by TEXT, added TEXT
        );
        CREATE TABLE IF NOT EXISTS sitemap_lastmod (
            url TEXT PRIMARY KEY, job TEXT, lastmod TEXT
        );
        CREATE TABLE IF NOT EXISTS showtimes (
            cinema TEXT, title TEXT, date TEXT, time TEXT, formats TEXT, lang TEXT,
            seats TEXT, link TEXT, first_seen TEXT, on_sale_at TEXT,
            PRIMARY KEY (cinema, title, date, time, formats)
        );
        """
    )
    return con


# --------------------------------------------------------------------------
# Importing: what a foreign price costs once it lands in South Africa
# --------------------------------------------------------------------------

_rates = {}


def exchange_rate(currency, cfg):
    """Rand per unit of currency. Live rate from open.er-api.com, else the fallback in the config."""
    imp = cfg.get("import") or {}
    if currency not in _rates:
        try:
            _rates[currency] = get(f"https://open.er-api.com/v6/latest/{currency}").json()["rates"]["ZAR"]
        except Exception:
            _rates[currency] = (imp.get("fallback_rates") or {}).get(currency, 16.5)
    return _rates[currency] * (1 + imp.get("card_fee_pct", 0) / 100)


def currency_for(url):
    return CURRENCY.get(shop_for(url)[0], "ZAR")


def landed_zar(price, url, cfg):
    """Rough rand cost to get an item to your door. ZAR prices are returned unchanged.

    SARS charges duty on the item's value and VAT at 15% on (value + 10% + duty).
    Shipping and the forwarder's fee are added on top. All rates are set in watchlist.yaml.
    """
    currency = currency_for(url)
    if price is None or currency == "ZAR":
        return price
    imp = cfg.get("import") or {}
    rate = exchange_rate(currency, cfg)
    goods = price * (1 + imp.get("us_sales_tax_pct", 0) / 100) * rate
    duty = goods * imp.get("duty_pct", 20) / 100
    vat = (goods * 1.10 + duty) * 0.15
    shipping = imp.get("shipping_per_item", 25) * rate
    return round(goods + duty + vat + shipping + imp.get("clearance_fee_zar", 0), 2)


def latest_listings(con):
    """Every product seen so far: url, title, price, in_stock, note."""
    return con.execute(
        """SELECT s.url, s.price, s.in_stock,
                  (SELECT title FROM checks c WHERE c.url=s.url AND title IS NOT NULL
                   ORDER BY checked_at DESC LIMIT 1) AS title,
                  (SELECT note FROM checks c WHERE c.url=s.url AND error IS NULL
                   ORDER BY checked_at DESC LIMIT 1) AS note
           FROM state s WHERE s.url LIKE 'http%' AND s.price IS NOT NULL""").fetchall()


def compare_groups(cfg, con):
    """For each comparison group: every matching listing with its landed rand price, cheapest first."""
    rows = latest_listings(con)
    out = {}
    for g in cfg.get("compare") or []:
        listed = []
        for url, price, in_stock, title, note in rows:
            text = f"{title or ''} {url}"
            if not re.search(g["match"], text, re.I):
                continue
            if g.get("exclude") and re.search(g["exclude"], text, re.I):
                continue
            listed.append({
                "url": url, "title": title or url, "shop": shop_for(url)[0],
                "currency": currency_for(url), "price": price,
                "landed": landed_zar(price, url, cfg),
                "in_stock": None if in_stock is None else bool(in_stock), "note": note or "",
            })
        out[g["name"]] = sorted(listed, key=lambda x: x["landed"])
    return out


def compare_alerts(cfg, con):
    """Alert when importing an in-stock item beats the best South African price by the set margin."""
    margin = (cfg.get("import") or {}).get("alert_margin_pct", 10)
    for name, listed in compare_groups(cfg, con).items():
        imports = [x for x in listed if x["currency"] != "ZAR" and x["in_stock"]]
        local = [x for x in listed if x["currency"] == "ZAR"]
        if not imports or not local:
            continue
        # Compare against what you can buy locally now, else anything listed locally.
        local_buyable = [x for x in local if x["in_stock"]] or local
        best_us, best_sa = imports[0], local_buyable[0]
        key = f"compare:{name}"
        prev = con.execute("SELECT price FROM state WHERE url=?", (key,)).fetchone()
        wins = best_us["landed"] <= best_sa["landed"] * (1 - margin / 100)
        if wins and (prev is None or prev[0] is None or best_us["landed"] < prev[0]):
            saving = best_sa["landed"] - best_us["landed"]
            body = (f"{best_us['shop']}: {best_us['currency']} {best_us['price']:.2f}, about "
                    f"{money(best_us['landed'])} landed. Cheapest here: {best_sa['shop']} "
                    f"{money(best_sa['landed'])}{'' if best_sa['in_stock'] else ' (not in stock)'}. "
                    f"Saves about {money(saving)}.")
            log(f"ALERT Import is cheaper: {name}")
            notify(cfg, f"Cheaper to import: {name}", body, best_us["url"], urgent=True)
        con.execute(
            "INSERT INTO state (url, price) VALUES (?, ?) ON CONFLICT(url) DO UPDATE SET price=excluded.price",
            (key, best_us["landed"] if wins else None))
    con.commit()


def print_compare(cfg, con):
    for name, listed in compare_groups(cfg, con).items():
        print(f"\n{name}")
        if not listed:
            print("  nothing matched yet")
        for x in listed:
            stock = {True: "in stock", False: "out", None: "?"}[x["in_stock"]]
            native = "" if x["currency"] == "ZAR" else f"  ({x['currency']} {x['price']:.2f})"
            print(f"  {money(x['landed']):>12}  {stock:8} {x['note']:13} {x['shop']:22} {x['title'][:60]}{native}")


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------

def loud_tier(cfg, title):
    """The first `loud:` tier whose match the title fits, e.g. {label: UPC, match: ultra.?premium}."""
    for tier in cfg.get("loud") or []:
        if tier and tier.get("match") and re.search(tier["match"], title or "", re.I):
            return tier
    return None


def loud_highlight(cfg, title, highlight):
    """(highlight, mention) for an alert: a loud tier's label and ping beat the shop's own."""
    tier = loud_tier(cfg, title)
    if tier:
        return tier.get("label") or "WANTED", tier.get("mention")
    return highlight, None


def ntfy_address(ntfy):
    """(server, topic) from the ntfy settings."""
    server = ntfy.get("server", "https://ntfy.sh").rstrip("/")
    topic = str(ntfy["topic"]).strip()
    if "/" in topic:  # a full topic URL was pasted (e.g. https://ntfy.sh/name): use it as is
        server, topic = topic.rstrip("/").rsplit("/", 1)
        if "://" not in server:
            server = "https://" + server
    return server, topic


def notify(cfg, title, body, url=None, urgent=False, highlight=None, cart_url=None, error=False,
           mention=None, ring=False):
    """ring: something you can buy right now at a South African shop. It goes to ntfy at
    urgent priority (5), so the ntfy app can alarm; with ntfy: only_ring: true, ntfy gets
    nothing else.
    highlight: the shop name, for a shop with `highlight: true`, or a loud tier's label
    (UPC, FIGURE COLLECTION...). Its alerts get the loudest ntfy priority, their own Discord
    colour and the label up front.
    cart_url: a link that opens the chosen offer ready to buy, shown as "Buy this offer".
    error: a problem with the watcher itself (a page it can't read, a shop refusing it).
    mention: who to ping, instead of the usual one for this kind of alert.
    Who Discord pings for each kind is set under discord: mentions: in watchlist.yaml."""
    if highlight:
        title = f"🚨 {highlight.upper()}: {title}"
    ntfy = cfg.get("ntfy") or {}
    if ntfy.get("topic") and "CHANGE-ME" not in ntfy["topic"] and (ring or not ntfy.get("only_ring")):
        headers = {"Title": title.encode("utf-8"),
                   "Tags": "rotating_light,shopping_cart" if highlight else "shopping_cart"}
        if url:
            headers["Click"] = url
        if cart_url:
            headers["Actions"] = f"view, Buy this offer, {cart_url}"
        if ring or highlight:
            headers["Priority"] = "5"  # urgent/max
        elif urgent:
            headers["Priority"] = "high"
        server, topic = ntfy_address(ntfy)
        try:
            r = requests.post(f"{server}/{topic}", data=body.encode("utf-8"),
                              headers=headers, timeout=20)
            if r.status_code >= 300:
                log(f"ntfy failed: HTTP {r.status_code} {r.text[:200]}")
        except Exception as e:
            log(f"ntfy failed: {e}")

    webhook = (cfg.get("discord") or {}).get("webhook")
    if webhook:
        desc = body[:3000] + (f"\n\n**[🛒 Buy this offer]({cart_url})**" if cart_url else "")
        embed = {"title": title[:256], "description": desc[:4096],
                 "color": 0xFF9800 if highlight else 0xE53935 if urgent else 0x3B82F6}
        if url:
            embed["url"] = url
        payload = {"username": "Price Watcher", "embeds": [embed]}
        discord = cfg.get("discord") or {}
        mentions = discord.get("mentions") or {}
        kind = "error" if error else "highlight" if highlight else "stock" if urgent else None
        if mention is None:
            mention = mentions.get(kind) or (discord.get("highlight_mention") if kind == "highlight" else None)
        if highlight or mention:
            # Plain text shows in the phone notification; a mention makes it ping.
            payload["content"] = f"{mention + ' ' if mention else ''}{title}"[:2000]
        try:
            r = requests.post(webhook, json=payload, timeout=20)
            if r.status_code >= 300:
                log(f"discord failed: HTTP {r.status_code} {r.text[:200]}")
        except Exception as e:
            log(f"discord failed: {e}")

    email = cfg.get("email") or {}
    password = os.environ.get("WATCHER_GMAIL_APP_PASSWORD") or email.get("app_password")
    if email.get("enabled") and password:
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = email["from"]
        msg["To"] = email.get("to", email["from"])
        msg.set_content(body + (f"\n\n{url}" if url else "") +
                        (f"\n\nBuy this offer: {cart_url}" if cart_url else ""))
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
                s.login(email["from"], password)
                s.send_message(msg)
        except Exception as e:
            log(f"email failed: {e}")


def money(p, currency="ZAR"):
    if p is None:
        return "?"
    return f"R {p:,.2f}" if currency == "ZAR" else f"{currency} {p:,.2f}"


def decide_alerts(item, res, prev, stale_hours=None):
    """Return a list of (title, body, urgent) for what changed since last check.
    stale_hours: hours since the last clean read when that is over the stale limit. Then an
    in-stock read counts as a restock even if the old state was in stock too (the shop may have
    sold out and restocked while the watcher couldn't see it, e.g. Toys R Us 25 Nov)."""
    alerts = []
    name = item.get("name") or res.title or item["url"]
    target = item.get("target_price")
    want_restock = item.get("restock", True)
    want_drops = item.get("any_price_drop", False)
    stock_word = "pre-order open" if res.note == "pre-order" else "in stock"
    cur = currency_for(item["url"]) if item.get("url") else "ZAR"
    m = lambda p: money(p, cur)

    was_in = None if prev is None else (None if prev["in_stock"] is None else bool(prev["in_stock"]))
    old_price = None if prev is None else prev["price"]

    if want_restock and res.in_stock and (was_in is False or (was_in and stale_hours)):
        seller = f", {res.note}" if res.note.startswith(("sold by", "at ")) else ""
        unseen = f" (not read for {stale_hours:.0f} h)" if was_in else ""
        alerts.append((f"Back in stock: {name}",
                       f"{name} is {stock_word} at {m(res.price)}{seller}{unseen}.", True))

    if res.price is not None:
        hit_target = target is not None and res.price <= target
        was_hit = old_price is not None and target is not None and old_price <= target
        if hit_target and not was_hit and res.in_stock is not False:
            alerts.append((f"Target price: {name}",
                           f"{name} is {m(res.price)} (target {m(target)}).", True))
        elif want_drops and old_price is not None and res.price < old_price:
            alerts.append((f"Price drop: {name}",
                           f"{name}: {m(old_price)} -> {m(res.price)}.", False))
    return alerts


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def split_secrets(cfg):
    """Split cfg into (shareable settings, private settings for secrets.yaml)."""
    public, secret = dict(cfg), {}
    for section, keys in SECRET_KEYS.items():
        values = dict(public.get(section) or {})
        private = {k: values.pop(k) for k in keys if values.get(k) not in (None, "")}
        if private:
            secret[section] = private
        if section in public:
            public[section] = values
    return public, secret


def save_secrets(secret):
    with open(SECRETS, "w", encoding="utf-8") as f:
        f.write("# Private settings. Kept out of git (see .gitignore); never commit this file.\n")
        yaml.safe_dump(secret, f, sort_keys=False, allow_unicode=True)


def load_config():
    with open(WATCHLIST, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg.setdefault("items", [])
    # Private values live in secrets.yaml or environment variables, never in watchlist.yaml.
    if SECRETS.exists():
        with open(SECRETS, encoding="utf-8") as f:
            for section, values in (yaml.safe_load(f) or {}).items():
                cfg[section] = {**(cfg.get(section) or {}), **(values or {})}
    for (section, key), var in SECRET_ENV.items():
        if os.environ.get(var):
            cfg.setdefault(section, {})[key] = os.environ[var]
    # Shops added later (e.g. from the GUI): {domain: {adapter: ..., currency: ...}}
    for domain, info in (cfg.get("shops") or {}).items():
        info = info or {}
        SHOPS[domain.lower().removeprefix("www.")] = info.get("adapter", "html")
        if info.get("currency", "ZAR") != "ZAR":
            CURRENCY[domain.lower().removeprefix("www.")] = info["currency"]
    global _cfg_now
    _cfg_now = cfg
    return cfg


def detect_platform(url):
    """Work out how a shop can be read. Returns {platform, adapter, search_type, note}."""
    p = urlparse(url if "://" in url else "https://" + url)
    base = f"{p.scheme}://{p.netloc}"
    try:
        data = get(base + "/products.json", params={"limit": 1}).json()
        if isinstance(data, dict) and "products" in data:
            return {"platform": "Shopify", "adapter": "shopify", "search_type": "shopify-search",
                    "note": "Shopify product JSON works."}
    except Exception:
        pass
    try:
        data = get(base + "/wp-json/wc/store/v1/products", params={"per_page": 1}).json()
        if isinstance(data, list):
            return {"platform": "WooCommerce", "adapter": "woocommerce", "search_type": "woocommerce",
                    "note": "WooCommerce Store API works." if data else
                            "WooCommerce, but the Store API returns nothing; the search page is used instead."}
    except Exception:
        pass
    try:
        page = get(base).text
    except Exception as e:
        return {"platform": "unreachable", "adapter": "html", "search_type": "listing", "note": str(e)}
    if "cdn.shopify.com" in page:
        return {"platform": "Shopify (JSON blocked)", "adapter": "html", "search_type": "listing",
                "note": "Read from category pages and product pages."}
    if re.search(r"woocommerce|wp-content", page, re.I):
        return {"platform": "WooCommerce", "adapter": "woocommerce", "search_type": "woocommerce",
                "note": "Store API unavailable; the search page is used instead."}
    if re.search(r"Magento|mage/|/static/version\d+/frontend/", page):
        return {"platform": "Magento", "adapter": "html", "search_type": "listing",
                "note": "Read from category pages and product pages."}
    return {"platform": "unknown", "adapter": "html", "search_type": "listing",
            "note": "Generic reader. Test a product page; if the price is missing, try the browser adapter."}


def save(con, cfg, item, url, shop, res, prev, quiet=False):
    """Log a result, send any alerts, and store it. quiet: only log it if something changed."""
    now = datetime.now().isoformat(timespec="seconds")
    stock = {True: "in stock", False: "OUT", None: "stock ?"}[res.in_stock]
    cur = currency_for(url)
    shown = money(res.price) if cur == "ZAR" else f"{cur} {res.price or 0:.2f} ~{money(landed_zar(res.price, url, cfg))}"
    # A sold-out Amazon listing shows no price; the last known one is kept, so that's no change.
    unchanged = prev is not None and res.price in (None, prev["price"]) and prev["in_stock"] == (
        None if res.in_stock is None else int(res.in_stock))
    if not (quiet and unchanged):
        log(f"{shop:22} {shown:>12}  {stock:8} {res.note:9} {res.title or url}  [{res.source}]")

    stale = None
    if res.in_stock and prev is not None and prev["in_stock"]:
        last = con.execute("SELECT checked_at FROM checks WHERE url=? AND error IS NULL "
                           "ORDER BY checked_at DESC LIMIT 1", (url,)).fetchone()
        if last and last[0]:
            hours = (datetime.now() - datetime.fromisoformat(last[0])).total_seconds() / 3600
            # A slow item (every: 1d) is meant to go unread for hours; only a gap well past its own
            # interval means the watcher was blind.
            try:
                every_h = (parse_every(item.get("every") or cfg.get("default_every") or DEFAULT_EVERY) or 0) / 60
            except ValueError:
                every_h = 0
            if hours >= max(float(cfg.get("stale_hours", 3)), 4 * every_h):
                stale = hours
    for title, body, urgent in decide_alerts(item, res, prev, stale):
        highlight, mention = loud_highlight(cfg, res.title or item.get("name"), item.get("highlight"))
        log(f"ALERT {title}" + (f" [{highlight}]" if highlight else ""))
        notify(cfg, title, body, url, urgent, highlight=highlight,
               cart_url=res.cart_url if res.in_stock else None, mention=mention,
               ring=bool(urgent and res.in_stock and cur == "ZAR"))

    lowest = res.price
    if prev and prev["lowest"] is not None:
        lowest = min(prev["lowest"], res.price) if res.price is not None else prev["lowest"]
    in_stock = None if res.in_stock is None else int(res.in_stock)
    con.execute(
        "INSERT INTO checks (url, checked_at, title, price, in_stock, note) VALUES (?,?,?,?,?,?)",
        (url, now, res.title, res.price, in_stock, res.note))
    con.execute(
        "INSERT INTO state (url, price, in_stock, lowest, fails) VALUES (?,?,?,?,0) "
        "ON CONFLICT(url) DO UPDATE SET price=COALESCE(excluded.price, price), "
        "in_stock=COALESCE(excluded.in_stock, in_stock), lowest=excluded.lowest, fails=0",
        (url, res.price, in_stock, lowest))
    con.commit()


def save_failure(con, cfg, name, url, error, prev):
    now = datetime.now().isoformat(timespec="seconds")
    fails = (prev["fails"] if prev else 0) + 1
    con.execute("INSERT INTO checks (url, checked_at, error) VALUES (?,?,?)", (url, now, str(error)[:300]))
    con.execute(
        "INSERT INTO state (url, fails) VALUES (?, ?) "
        "ON CONFLICT(url) DO UPDATE SET fails=excluded.fails", (url, fails))
    con.commit()
    log(f"FAIL  {url}  ({error})")
    if fails == cfg.get("alert_after_failures", 6):
        notify(cfg, "Watcher can't read a page",
               f"{name or url} has failed {fails} checks in a row: {error}", url, error=True)


def run_searches(cfg, searches, con, pause, now, quiet=False):
    """Scan whole shops for matching products, e.g. every 30th anniversary listing.
    Returns the errors hit, so the fast lane can back off when a shop pushes back."""
    defaults = {"exclude_sellers": cfg.get("exclude_sellers"), **(cfg.get("search_defaults") or {})}
    errors = []
    for s in searches:
        s = {**defaults, **s}
        name = s.get("name") or s["shop"]
        highlight = name if s.get("highlight") else None
        mark_run(con, "search:" + name, now)
        pause()
        try:
            found = search_shop(s, pause)
            if s["type"] == "amazon":
                found.update(amazon_discover(s, con, name, pause))
        except Exception as e:
            errors.append(e)
            if not quiet:  # the fast lane has its own back-off
                cool_down(name, e)
            prev = con.execute("SELECT * FROM state WHERE url=?", (s["shop"],)).fetchone()
            save_failure(con, cfg, name, s["shop"], e, prev)
            continue
        _cooldown.pop(name, None)
        con.execute("UPDATE state SET fails=0 WHERE url=?", (s["shop"],))
        # The first scan of a shop just records what is listed, so you don't get an alert flood.
        marker = f"search:{name}"
        first_scan = con.execute("SELECT 1 FROM seen WHERE url=?", (marker,)).fetchone() is None
        if first_scan:
            con.execute("INSERT INTO seen (url, search, first_seen) VALUES (?,?,?)",
                        (marker, name, datetime.now().isoformat(timespec="seconds")))
        con.commit()
        if not quiet or _last_count.get(name) != len(found):
            log(f"Search '{name}': {len(found)} matching products")
        _last_count[name] = len(found)

        for url, res in found.items():
            known = con.execute("SELECT 1 FROM seen WHERE url=?", (url,)).fetchone()
            if not known:
                # seen_as: a second lane on the same shop (e.g. a faster broad query) hands its
                # finds to the main lane, whose track_listings then keeps checking them.
                con.execute("INSERT INTO seen (url, search, first_seen, title) VALUES (?,?,?,?)",
                            (url, s.get("seen_as") or name, datetime.now().isoformat(timespec="seconds"), res.title))
                if not first_scan and s.get("alert_new", True) and not getattr(res, "seed", False):
                    stock = ("pre-order open" if res.note == "pre-order" else "in stock") \
                        if res.in_stock else "not in stock yet"
                    title = f"New listing at {name}"
                    hl, mention = loud_highlight(cfg, res.title, highlight)
                    log(f"ALERT {title}: {res.title}" + (f" [{hl}]" if hl else ""))
                    notify(cfg, title, f"{res.title} ({money(res.price, currency_for(url))}, {stock})",
                           url, urgent=bool(res.in_stock), highlight=hl,
                           cart_url=res.cart_url if res.in_stock else None, mention=mention,
                           ring=bool(res.in_stock) and currency_for(url) == "ZAR")
            prev = con.execute("SELECT * FROM state WHERE url=?", (url,)).fetchone()
            save(con, cfg, search_item(s, name, url, res.title), url, name, res, prev, quiet)

        if s.get("track_listings"):
            # Listings that dropped out of the shop's search (Takealot hides what can't be
            # bought) are still checked directly, so a restock is caught.
            seen = con.execute("SELECT url, title FROM seen WHERE search=? AND url LIKE 'http%'",
                               (name,)).fetchall()
            for url, title in seen:
                if url in found:
                    continue
                pause()
                prev = con.execute("SELECT * FROM state WHERE url=?", (url,)).fetchone()
                try:
                    shop, res = check(url, exclude_sellers=s.get("exclude_sellers"))
                except Exception as e:
                    errors.append(e)
                    save_failure(con, cfg, title, url, e, prev)
                    continue
                if res.price is None and res.in_stock is None:
                    continue  # gone entirely; nothing to record
                save(con, cfg, search_item(s, name, url, res.title or title), url, name, res, prev, quiet)
    return errors


_last_count = {}  # matches per search on the last pass, so the fast lane only logs changes
_cooldown = {}    # search name -> (resume at, strikes) after the shop answered 403/429/503


def cool_down(name, error):
    """A shop that is rate-limiting us is left alone for a while, doubling each time
    it happens again (Shopify answers 429 with Retry-After: 60 when we read too often)."""
    response = getattr(error, "response", None)
    if getattr(response, "status_code", None) not in BACKOFF_CODES:
        return
    try:
        retry_after = int(response.headers.get("Retry-After", 0))
    except ValueError:
        retry_after = 0
    strikes = _cooldown.get(name, (0, 0))[1] + 1
    wait = min(max(retry_after, 15 * 60) * 2 ** (strikes - 1), 60 * 60)
    _cooldown[name] = (time.time() + wait, strikes)
    log(f"Search '{name}': HTTP {response.status_code}, leaving it alone for {wait // 60} minutes")


def cooling_down(s):
    return _cooldown.get(s.get("name") or s["shop"], (0, 0))[0] > time.time()


def search_item(s, name, url, title):
    """The item settings a shop search's listing is alerted with."""
    return {"url": url, "name": f"{title} ({name})", "restock": s.get("restock", True),
            "any_price_drop": s.get("any_price_drop", False),
            "highlight": name if s.get("highlight") else None, "every": s.get("every")}


# --------------------------------------------------------------------------
# Sitemap discovery: listings a shop hides from its own search
# --------------------------------------------------------------------------
# Takealot drops a listing from search while it can't be bought, and EKD hides some
# products from search altogether, but both still list every product page in the
# sitemap they publish for search engines. A `sitemaps:` job reads those files at set
# times (Takealot rebuilds its sitemaps each morning), and any new page whose link looks
# like a wanted product is checked once, alerted as a new listing, and then tracked like
# an item (table `tracked`), so a restock is caught even though search never shows it.

SITEMAP_MATCH = r"30th-celebration|^(?=.*pok.?mon)(?=.*(30th|ultra-premium|figure-collection|ditto))"
SITEMAP_AT = ["09:45", "18:00"]
CHALLENGE_RE = re.compile(rb"just a moment|challenge-platform|cf-chl|checking your browser|captcha", re.I)
LOC_RE = re.compile(rb"<loc>\s*(.*?)\s*</loc>", re.S)
URL_BLOCK_RE = re.compile(rb"<(?:url|sitemap)>(.*?)</(?:url|sitemap)>", re.S)
LASTMOD_RE = re.compile(rb"<lastmod>\s*(.*?)\s*</lastmod>", re.S)


def sitemap_file(url):
    """One sitemap file as XML bytes (gzipped or not). A refusal or a bot check raises Refused,
    so the job stops at once rather than knocking on every file."""
    r = requests.get(url, headers=HEADERS, timeout=60)
    note_answer(url, r.status_code)
    body = r.content
    if r.status_code in (403, 429) or (CHALLENGE_RE.search(body[:4000]) and b"<loc>" not in body[:4000]):
        raise Refused(f"{url} answered HTTP {r.status_code}"
                      + ("" if r.status_code in (403, 429) else " with a bot check"))
    r.raise_for_status()
    return gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body


def sitemap_entries(xml):
    """(loc, lastmod) for each <url> or <sitemap> in a file."""
    for block in URL_BLOCK_RE.findall(xml):
        loc = LOC_RE.search(block)
        if loc:
            lastmod = LASTMOD_RE.search(block)
            yield (html.unescape(loc.group(1).decode("utf-8", "replace").strip()),
                   lastmod.group(1).decode().strip() if lastmod else "")


def listing_key(url):
    """What identifies a listing: Takealot's PLID (its link's name part can change), else the link."""
    m = re.search(r"PLID(\d+)", url, re.I)
    return f"plid{m.group(1)}" if m else url.strip().lower().rstrip("/")


def tracked_items(cfg, con):
    """Listings found by discovery, as items for the main pass (unless watchlist.yaml has them)."""
    listed = {listing_key(i["url"]) for i in cfg["items"] if i and i.get("url")}
    return [{"url": url, "name": name, "every": every, "highlight": found_by}
            for url, name, every, found_by in con.execute("SELECT url, name, every, found_by FROM tracked")
            if listing_key(url) not in listed]


def watched_keys(cfg, con, job_name):
    """Every listing the watcher already checks: items, tracked, and what the searches have seen."""
    keys = {listing_key(i["url"]) for i in cfg["items"] if i and i.get("url")}
    for s in cfg.get("searches") or []:
        for entry in (s or {}).get("urls") or []:
            keys.add(listing_key(entry if isinstance(entry, str) else entry["url"]))
    keys |= {listing_key(u) for (u,) in con.execute("SELECT url FROM tracked")}
    keys |= {listing_key(u) for (u,) in con.execute(
        "SELECT url FROM seen WHERE url LIKE 'http%' AND search != ?", (job_name,))}
    return keys


def sitemap_due(con, job, now):
    """Due once each `at` time passes (default 09:45 and 18:00), and on its very first run."""
    row = con.execute("SELECT last_run FROM runs WHERE key=?", ("sitemap:" + job["name"],)).fetchone()
    if not row:
        return True
    slots = []
    for t in as_list(job.get("at") or SITEMAP_AT):
        h, m = (int(x) for x in str(t).split(":"))
        today = now.replace(hour=h, minute=m, second=0, microsecond=0)
        slots.append(today if today <= now else today - timedelta(days=1))
    return datetime.fromisoformat(row[0]) < max(slots)


def take_candidates(cfg, job, con, candidates, first=False):
    """Check, alert and start tracking the wanted links (url -> lastmod) that are new.
    first: only track them, without checks or alerts. Returns how many were added."""
    name = job["name"]
    defaults = {"exclude_sellers": cfg.get("exclude_sellers"), **(cfg.get("search_defaults") or {}), **job}
    delay = float(job.get("delay", 3))
    known = {u for (u,) in con.execute("SELECT url FROM seen WHERE search=?", (name,))}
    watched = watched_keys(cfg, con, name)
    added = 0
    for url in candidates:
        if url in known:
            continue
        if listing_key(url) in watched:
            con.execute("INSERT OR IGNORE INTO seen (url, search, first_seen) VALUES (?,?,?)",
                        (url, name, datetime.now().isoformat(timespec="seconds")))
            continue
        res = None
        if not first:
            time.sleep(delay)
            try:
                _, res = check(url, job.get("adapter"), defaults.get("exclude_sellers"))
            except Exception as e:
                log(f"Sitemap '{name}': can't read {url} yet ({e}); trying again next run")
                continue
            if res.price is None and res.in_stock is None:
                res.title = None  # a bot check or an empty page: judge it by its link alone
        title = res.title if res else None
        con.execute("INSERT OR IGNORE INTO seen (url, search, first_seen, title) VALUES (?,?,?,?)",
                    (url, name, datetime.now().isoformat(timespec="seconds"), title))
        if not (keep(defaults, url, res) if res else matches(defaults, title, url)):
            continue
        words = title or urlparse(url).path.replace("-", " ")
        loud = loud_tier(cfg, words)
        every = job.get("loud_every", job.get("every", "10m")) if loud else job.get("every", "10m")
        label = title or urlparse(url).path.strip("/").split("/")[-1 if "/product/" in url else 0].replace("-", " ")
        con.execute("INSERT OR IGNORE INTO tracked (url, name, every, found_by, added) VALUES (?,?,?,?,?)",
                    (url, f"{label} ({name})", every, name, datetime.now().isoformat(timespec="seconds")))
        added += 1
        if first:
            log(f"Sitemap '{name}': tracking {url} every {every} (first run, no alert)")
            continue
        stock = ("pre-order open" if res.note == "pre-order" else "in stock") if res.in_stock \
            else "not in stock" if res.in_stock is False else "stock unknown"
        hl, mention = loud_highlight(cfg, words, name)
        log(f"ALERT New listing found via sitemap: {label} [{hl}], tracking every {every}")
        notify(cfg, f"New listing found via sitemap ({name})",
               f"{label} ({money(res.price, currency_for(url))}, {stock}). "
               f"Hidden from the shop's search; now checked every {every}.",
               url, urgent=bool(res.in_stock), highlight=hl,
               cart_url=res.cart_url if res.in_stock else None, mention=mention,
               ring=bool(res.in_stock) and currency_for(url) == "ZAR")
        if res.price is not None or res.in_stock is not None:
            prev = con.execute("SELECT * FROM state WHERE url=?", (url,)).fetchone()
            save(con, cfg, {"url": url, "name": label, "highlight": name}, url, name, res, prev)
    return added


def run_sitemap(cfg, job, con):
    """Read one shop's sitemaps and start tracking every new wanted listing in them.
    The first run only records what is there (no alerts), but does track it."""
    name = job["name"]
    started = time.time()
    delay = float(job.get("delay", 3))
    pattern = re.compile(job.get("url_match") or SITEMAP_MATCH, re.I)
    include = re.compile(job.get("include") or ".", re.I)
    marker = "sitemap:" + name
    first = con.execute("SELECT 1 FROM seen WHERE url=?", (marker,)).fetchone() is None
    mark_run(con, marker, datetime.now())

    files, total, candidates, stopped = 0, 0, {}, None
    try:
        index = sitemap_file(job["index"])
        files += 1
        is_index = b"<sitemapindex" in index[:3000]
        children = [loc for loc, _ in sitemap_entries(index) if include.search(loc)] if is_index else []
        for loc in children or [job["index"]]:
            if is_index:
                time.sleep(delay)
                xml = sitemap_file(loc)
                files += 1
            else:
                xml = index
            for url, lastmod in sitemap_entries(xml):
                total += 1
                if pattern.search(url):
                    candidates.setdefault(url, lastmod)
    except Exception as e:
        stopped = e
        log(f"Sitemap '{name}': stopped after {files} files: {e}")

    added = take_candidates(cfg, job, con, candidates, first)
    if first and not stopped:
        con.execute("INSERT OR IGNORE INTO seen (url, search, first_seen) VALUES (?,?,?)",
                    (marker, name, datetime.now().isoformat(timespec="seconds")))
    con.commit()
    log(f"Sitemap '{name}': {files} files, {total} links, {len(candidates)} look wanted, "
        f"{added} newly tracked, {time.time() - started:.0f} s" + (" (stopped early)" if stopped else ""))
    if isinstance(stopped, requests.HTTPError):
        notify(cfg, f"{name} refused the sitemap scan",
               f"{name} answered with a refusal or bot check after {files} files ({stopped}). "
               "It tries again at the next scheduled time.", error=True)
    return {"files": files, "links": total, "candidates": candidates, "added": added, "stopped": stopped}


def sitemap_changes(cfg, job, con):
    """Between full scans, read only the newest `changes_files` files (default 2) of a WordPress
    (Yoast) sitemap. Yoast lists products oldest edit first and gives each its last edit time,
    so a product that was just edited (price set, stock added) moves into the last file with a
    new <lastmod>. That's an early warning even while the product pages bot-check us.
    The first run reads every file and only records what's there."""
    name = job["name"]
    shop = job.get("shop_name") or re.sub(r"\s*sitemap$", "", name, flags=re.I)
    defaults = {**(cfg.get("search_defaults") or {}), **job}
    pattern = re.compile(job.get("url_match") or SITEMAP_MATCH, re.I)
    include = re.compile(job.get("include") or ".", re.I)
    delay = float(job.get("delay", 3))
    have = dict(con.execute("SELECT url, lastmod FROM sitemap_lastmod WHERE job=?", (name,)).fetchall())
    index = sitemap_file(job["index"])
    is_index = b"<sitemapindex" in index[:3000]
    children = [loc for loc, _ in sitemap_entries(index) if include.search(loc)] if is_index else []
    files = children if not have else children[-int(job.get("changes_files", 2)):]
    changed = []
    for loc in files or [job["index"]]:
        if is_index:
            time.sleep(delay)
        for url, lastmod in sitemap_entries(sitemap_file(loc) if is_index else index):
            if not pattern.search(url) or have.get(url) == lastmod:
                continue
            con.execute("INSERT INTO sitemap_lastmod (url, job, lastmod) VALUES (?,?,?) "
                        "ON CONFLICT(url) DO UPDATE SET lastmod=excluded.lastmod", (url, name, lastmod))
            if have:
                changed.append((url, lastmod, have.get(url)))
    con.commit()
    if not have:
        n = con.execute("SELECT COUNT(*) FROM sitemap_lastmod WHERE job=?", (name,)).fetchone()[0]
        log(f"Sitemap changes '{name}': watching {n} pages' last-edit times (first run, no alerts)")
    watched = watched_keys(cfg, con, name)
    for url, lastmod, old in changed:
        words = urlparse(url).path.strip("/").split("/")[-1].replace("-", " ")
        if not matches(defaults, None, url):
            continue
        if old is None and listing_key(url) not in watched:
            every = job.get("loud_every", job.get("every", "10m")) if loud_tier(cfg, words) else job.get("every", "10m")
            con.execute("INSERT OR IGNORE INTO tracked (url, name, every, found_by, added) VALUES (?,?,?,?,?)",
                        (url, f"{words} ({name})", every, name, datetime.now().isoformat(timespec="seconds")))
            con.commit()
        hl, mention = loud_highlight(cfg, words, shop)
        what = "added" if old is None else "changed"
        log(f"ALERT {shop} {what} {words} [{hl}] (sitemap last edit {old} -> {lastmod})")
        notify(cfg, f"{shop} {what} {words} - check now",
               f"{shop} {'added' if old is None else 'edited'} this product page at {lastmod} "
               f"(its sitemap says so). A price or stock change may have just gone live.",
               url, urgent=True, highlight=hl, mention=mention)
    return changed


PHONE_QUIET_HOURS = 36  # two scans a day, so this is about two missed in a row


def phone_heard(con, job):
    """When the phone scan last finished, or None if it never has."""
    row = con.execute("SELECT last_run FROM runs WHERE key=?", ("phone-scan:" + job["name"],)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def phone_scan_inbox(cfg, job, con, now):
    """Take in what tools/phone_scan.sh sent from Riv's phone, for a shop that refuses the scan
    from here. The phone posts to the ntfy topic "<alert topic>-scan", one message or more:
    "takealot-scan ok files=.. links=..", then one link per line. ntfy keeps messages 12 hours and
    links already known are skipped, so rereading them is harmless and retries a failed check."""
    name, key = job["name"], "phone-scan:" + job["name"]
    ntfy = cfg.get("ntfy") or {}
    if not ntfy.get("topic") or "CHANGE-ME" in ntfy["topic"]:
        return
    server, topic = ntfy_address(ntfy)
    # The address holds the private topic, so errors are logged without it.
    try:
        r = requests.get(f"{server}/{topic}-scan/json", params={"poll": 1, "since": "12h"}, timeout=30)
        lines = r.text.splitlines() if r.ok else []
        if not r.ok:
            log(f"Phone scan inbox: HTTP {r.status_code}")
    except requests.RequestException as e:
        log(f"Phone scan inbox: {type(e).__name__}")
        lines = []

    host = urlparse(job["index"]).netloc
    pattern = re.compile(job.get("url_match") or SITEMAP_MATCH, re.I)
    last_seen = con.execute("SELECT last_run FROM runs WHERE key=?", (key + ":message",)).fetchone()
    last_seen = datetime.fromisoformat(last_seen[0]) if last_seen else None
    newest, candidates = last_seen, {}
    for line in lines:
        try:
            m = json.loads(line)
            text = str(m.get("message") or "")
            at = datetime.fromtimestamp(m["time"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if m.get("event") != "message" or not text.startswith("takealot-scan "):
            continue
        head, *links = text.splitlines()
        for link in links:
            link = html.unescape(link.strip())
            p = urlparse(link)
            if p.scheme == "https" and p.netloc == host and re.search(r"PLID\d+", link, re.I) and pattern.search(link):
                candidates.setdefault(link, "")
        if last_seen and at <= last_seen:
            continue
        newest = max(newest or at, at)
        log(f"Phone scan: {head.removeprefix('takealot-scan ')[:80]}, {len(links)} links sent")
        status = head.split()[1]
        if status == "ok":
            mark_run(con, key, at)
            con.execute("DELETE FROM runs WHERE key=?", (key + ":quiet",))
            con.execute("INSERT OR IGNORE INTO seen (url, search, first_seen) VALUES (?,?,?)",
                        ("sitemap:" + name, name, at.isoformat(timespec="seconds")))
        elif status == "hello":
            notify(cfg, "Phone scan connected",
                   "Your phone reached the cloud watcher. New hidden Takealot listings it finds will alert as usual.")
        elif status == "refused":
            notify(cfg, "Takealot refused the phone scan",
                   "The phone tries again in 6 hours. If this keeps happening, try the other of Wi-Fi and mobile data.",
                   error=True)
    if newest and newest != last_seen:
        mark_run(con, key + ":message", newest)
    if candidates:
        added = take_candidates(cfg, job, con, dict(list(candidates.items())[:100]))
        con.commit()
        if added:
            log(f"Phone scan: {added} newly tracked")

    heard = phone_heard(con, job)
    quiet = con.execute("SELECT 1 FROM runs WHERE key=?", (key + ":quiet",)).fetchone()
    if heard and not quiet and now - heard > timedelta(hours=PHONE_QUIET_HOURS):
        mark_run(con, key + ":quiet", now)
        log(f"Phone scan: nothing since {heard:%d %b %H:%M}")
        notify(cfg, "Phone scan has gone quiet",
               f"The last Takealot scan from your phone finished {heard:%d %b at %H:%M}. "
               "Open Termux and run: bash ~/scan.sh now", error=True)


def sitemap_lane(stop):
    """Runs each `sitemaps:` job when it's due, in a thread of its own (a scan takes minutes),
    and the light `changes_every` check in between."""
    con = db()
    con.row_factory = sqlite3.Row
    while not stop.is_set():
        try:
            cfg = load_config()
            for job in cfg.get("sitemaps") or []:
                if not (job and job.get("name")) or job.get("paused"):
                    continue
                now = datetime.now()
                heard = None
                if job.get("phone_scan"):
                    key = "phone-inbox:" + job["name"]
                    if is_due(con, key, {"every": "10m"}, {}, now):
                        mark_run(con, key, now)
                        phone_scan_inbox(cfg, job, con, now)
                    heard = phone_heard(con, job)
                # While the phone scans this shop, don't also knock from here.
                if not (heard and now - heard < timedelta(hours=PHONE_QUIET_HOURS)) and sitemap_due(con, job, now):
                    run_sitemap(cfg, job, con)
                key = "sitemap-changes:" + job["name"]
                if job.get("changes_every") and is_due(con, key, {"every": job["changes_every"]}, {}, now):
                    mark_run(con, key, now)
                    try:
                        sitemap_changes(cfg, job, con)
                    except Exception as e:
                        log(f"Sitemap changes '{job['name']}': {e}")
        except Exception:
            crash("sitemap lane")
        stop.wait(60)
    con.close()


# --------------------------------------------------------------------------
# Cinema showtimes in Japan
# --------------------------------------------------------------------------
# Each chain's own site builds its timetable with JavaScript, but eiga.com shows
# every cinema's week as plain HTML: film, format, 字幕/吹替, times, and a ticket
# link with the seat status once sales open. Cinemas publish about a week ahead
# and sell seats a few days ahead, so expect nothing until early December.

EIGA = "https://eiga.com"
# Seat status classes on eiga.com's ticket buttons.
SEATS = {"ticket1": "seats unknown", "ticket2": "plenty of seats", "ticket3": "seats available",
         "ticket4": "almost full", "ticket5": "sold out", "ticket6": "not on sale yet",
         "ticket7": "sales closed"}
NO_LINK = "no ticket link yet"  # not on sale yet, or sold only at the cinema
BOOKABLE = {"seats unknown", "plenty of seats", "seats available", "almost full"}
LANG = {"字幕": "字幕 subtitled", "吹替": "吹替 dubbed", "": "language ?"}
PREMIUM_RE = r"dolby cinema|screenx|4dx|\b4d\b|imax|mx4d|ultira|tcx|ドルビーシネマ"


@dataclass
class Showing:
    title: str
    date: str          # 2026-12-18
    time: str          # 19:30 (JST)
    formats: str       # "Dolby Cinema" / "ScreenX" / "" for a standard screen
    lang: str          # 字幕 (subtitled), 吹替 (dubbed) or ""
    seats: str         # from SEATS, or NO_LINK
    link: str | None


def eiga_showings(path, movie_re):
    """Every session of a matching film on a cinema's eiga.com page (path like 13/130201/3016)."""
    page = get(f"{EIGA}/theater/{path}/").text
    found = []
    for title, body in re.findall(
            r'<div class="movie-schedule"[^>]*data-title="([^"]*)">(.*?)</table>', page, re.S):
        title = html.unescape(title)
        if not re.search(movie_re, title, re.I):
            continue
        types = [html.unescape(t).strip() for t in re.findall(r'<span class="type-[^"]*">([^<]+)<', body)]
        lang = next((t for t in types if t in ("字幕", "吹替")), "")
        if not lang:
            lang = "吹替" if "吹替" in title else "字幕" if "字幕" in title else ""
        formats = " ".join(t for t in types if t not in ("字幕", "吹替"))
        for day, cell in re.findall(r'<td[^>]*data-date="(\d{8})"[^>]*>(.*?)</td>', body, re.S):
            date = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            for tag, attrs, at in re.findall(r'<(a|span)\b([^>]*)>\s*(\d{1,2}:\d\d)', cell):
                cls = re.search(r'\b(ticket\d)\b', attrs)
                href = re.search(r'href="([^"]+)"', attrs) if tag == "a" else None
                seats = SEATS.get(cls.group(1), "seats unknown") if cls else NO_LINK
                found.append(Showing(title, date, at, formats, lang, seats,
                                     html.unescape(href.group(1)) if href else None))
    return found


def cinema_list(cfg):
    """Flatten cinemas.groups into one list; each cinema inherits its group's settings."""
    c = cfg.get("cinemas") or {}
    out = []
    for g in c.get("groups") or []:
        for cin in g.get("cinemas") or []:
            if cin and cin.get("eiga") and not cin.get("paused"):
                merged = {**g, **cin, "group": g.get("name", "")}
                merged["alert_dates"] = [str(d) for d in as_list(merged.get("alert_dates"))]
                out.append(merged)
    return out


def describe(sessions):
    """'12/18 Dolby Cinema 字幕: 9:00 (plenty of seats), 12:30 (no ticket link yet)' per format and day."""
    groups = {}
    for s in sorted(sessions, key=lambda s: (s.date, s.formats, s.lang, s.time.zfill(5))):
        groups.setdefault((s.date, s.formats or "standard", LANG.get(s.lang, s.lang)), []).append(s)
    lines = []
    for (date, fmt, lang), ss in groups.items():
        star = "★ " if re.search(PREMIUM_RE, fmt, re.I) else ""
        times = ", ".join(f"{s.time} ({s.seats})" for s in ss)
        lines.append(f"{star}{date[5:].replace('-', '/')} {fmt} {lang}: {times}")
    return lines


def check_cinemas(cfg, con, pause):
    """Read every cinema and alert on what's new. Alerts are bundled into one or two messages."""
    c = cfg.get("cinemas") or {}
    movie_re = c.get("movie") or "ドゥームズデイ|doomsday"
    want_lang = as_list(c.get("language") or ["字幕", ""])  # "" = language not shown
    now = datetime.now().isoformat(timespec="seconds")
    urgent, info, links = [], [], []
    # cinemas: resend: <any new value> re-sends the current listings once, e.g. after a missed alert.
    resend_key = f"cinemas-resend:{c.get('resend')}" if c.get("resend") else None
    resend = bool(resend_key) and not con.execute(
        "SELECT 1 FROM runs WHERE key=?", (resend_key,)).fetchone()

    for cin in cinema_list(cfg):
        name, path = cin.get("name") or cin["eiga"], str(cin["eiga"]).strip("/")
        page_url = f"{EIGA}/theater/{path}/"
        pause()
        prev = con.execute("SELECT * FROM state WHERE url=?", (page_url,)).fetchone()
        try:
            shows = eiga_showings(path, movie_re)
        except Exception as e:
            save_failure(con, cfg, name, page_url, e, prev)
            continue
        con.execute("INSERT INTO state (url, fails) VALUES (?, 0) "
                    "ON CONFLICT(url) DO UPDATE SET fails=0", (page_url,))

        had_any = con.execute("SELECT 1 FROM showtimes WHERE cinema=? LIMIT 1", (path,)).fetchone()
        new, opened = [], []
        for s in shows:
            row = con.execute("SELECT on_sale_at FROM showtimes WHERE cinema=? AND title=? AND date=? "
                              "AND time=? AND formats=?", (path, s.title, s.date, s.time, s.formats)).fetchone()
            bookable = s.seats in BOOKABLE
            if row is None:
                new.append(s)
                con.execute("INSERT INTO showtimes VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (path, s.title, s.date, s.time, s.formats, s.lang, s.seats, s.link,
                             now, now if bookable else None))
            else:
                if bookable and row[0] is None:
                    opened.append(s)
                con.execute("UPDATE showtimes SET seats=?, link=?, lang=?, on_sale_at=COALESCE(on_sale_at, ?) "
                            "WHERE cinema=? AND title=? AND date=? AND time=? AND formats=?",
                            (s.seats, s.link, s.lang, now if bookable else None,
                             path, s.title, s.date, s.time, s.formats))
        con.commit()

        target = [s for s in shows if s.date in cin["alert_dates"]]
        log(f"{'cinema':22} {name}: {len(shows)} sessions, {len(target)} on "
            f"{', '.join(d[5:] for d in cin['alert_dates']) or 'no alert dates'}")

        hot = [s for s in new + opened if s.date in cin["alert_dates"] and s.lang in want_lang]
        if resend:
            # One-off: re-send everything already listed on the alert dates (cinemas: resend:).
            hot = [s for s in shows if s.date in cin["alert_dates"] and s.lang in want_lang]
        if hot:
            # Show the whole day for the alert dates, so you can compare formats and seats.
            urgent.append(f"**{name}** ({cin['group']})\n" + "\n".join(describe(target)))
            premium = [s for s in hot if s.link and re.search(PREMIUM_RE, s.formats, re.I)]
            links.extend(s.link for s in premium + hot if s.link)
            links.append(page_url)
        elif shows and not had_any:
            dates = sorted({s.date[5:].replace("-", "/") for s in shows})
            langs = sorted({LANG.get(s.lang, s.lang) for s in shows})
            info.append(f"**{name}** ({cin['group']}): on the schedule for {', '.join(dates)} "
                        f"({', '.join(langs)})")
        elif new and any(s.date in cin["alert_dates"] for s in new):
            info.append(f"**{name}** ({cin['group']}): new sessions on your dates, but not "
                        f"{'/'.join(l for l in want_lang if l)}\n" + "\n".join(describe(new)))

    label = c.get("label") or "Doomsday"
    if urgent:
        title = f"{label} showtimes: {len(urgent)} cinema{'s' if len(urgent) > 1 else ''}"
        log(f"ALERT {title}")
        # Tickets sell out fast: ring ntfy at urgent priority and ping on Discord like a highlight.
        notify(cfg, title, "\n\n".join(urgent)[:3900], links[0] if links else None, urgent=True,
               ring=True, highlight=label)
    if info:
        title = f"{label}: cinema update"
        log(f"ALERT {title}")
        notify(cfg, title, "\n".join(info)[:3900], None, highlight=label)
    if resend:
        mark_run(con, resend_key, datetime.now())


def print_cinemas(cfg, movie_re=None):
    """Dry run: show what each cinema lists, without saving or alerting."""
    c = cfg.get("cinemas") or {}
    movie_re = movie_re or c.get("movie") or "ドゥームズデイ|doomsday"
    for i, cin in enumerate(cinema_list(cfg)):
        if i:
            time.sleep(random.uniform(*cfg.get("delay_seconds", [3, 7])))
        name = cin.get("name") or cin["eiga"]
        try:
            shows = eiga_showings(str(cin["eiga"]).strip("/"), movie_re)
        except Exception as e:
            print(f"{name}: FAILED ({e})")
            continue
        print(f"{name} ({cin['group']}): {len(shows)} sessions")
        for title in sorted({s.title for s in shows}):
            print(f"  {title}")
            for line in describe([s for s in shows if s.title == title]):
                print(f"    {line}")


# --------------------------------------------------------------------------
# Scheduling: each item and shop can have its own "every" and "only_between"
# --------------------------------------------------------------------------

DEFAULT_EVERY = "2h"
SLACK_MINUTES = 5  # the scheduled task's start time wobbles a little


def parse_every(value):
    """'30s', '15m', '2h', '1d' or a number of minutes -> minutes."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\w*\s*", str(value).lower())
    if not m:
        raise ValueError(f"can't read 'every: {value}' (use e.g. 30s, 30m, 2h or 1d)")
    return float(m.group(1)) * {"": 1, "s": 1 / 60, "m": 1, "h": 60, "d": 1440}[m.group(2)]


def in_window(spec, now):
    """'08:00-22:00' -> is now inside it? Windows may cross midnight ('22:00-06:00')."""
    if not spec:
        return True
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d\d))?\s*-\s*(\d{1,2})(?::(\d\d))?\s*", str(spec))
    if not m:
        raise ValueError(f"can't read 'only_between: {spec}' (use e.g. 08:00-22:00)")
    start = int(m.group(1)) * 60 + int(m.group(2) or 0)
    end = int(m.group(3)) * 60 + int(m.group(4) or 0)
    t = now.hour * 60 + now.minute
    return start <= t < end if start <= end else (t >= start or t < end)


def is_due(con, key, entry, cfg, now):
    """Whether an item or shop search should be checked on this run."""
    try:
        if not in_window(entry.get("only_between") or cfg.get("only_between"), now):
            return False
        every = parse_every(entry.get("every") or cfg.get("default_every") or DEFAULT_EVERY)
        # every_from: {2026-12-08: 30m} switches to a new interval from that date on (latest date wins)
        today = now.date().isoformat()
        for day, value in sorted((str(d), v) for d, v in (entry.get("every_from") or {}).items()):
            if day <= today:
                every = parse_every(value)
    except ValueError as e:
        log(f"{key}: {e}; using every {DEFAULT_EVERY}")
        every = parse_every(DEFAULT_EVERY)
    row = con.execute("SELECT last_run FROM runs WHERE key=?", (key,)).fetchone()
    if not row:
        return True
    elapsed = (now - datetime.fromisoformat(row[0])).total_seconds() / 60
    return elapsed >= every - min(SLACK_MINUTES, every / 4)


def mark_run(con, key, now):
    con.execute("INSERT INTO runs (key, last_run) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET last_run=excluded.last_run",
                (key, now.isoformat(timespec="seconds")))
    con.commit()


_item_cool = {}  # host -> (resume at, strikes) after a bot check on one of its items: 10 min, doubling to 60


def run(force=False, skip_fast=False):
    """One pass. Without force, only items and shops whose time has come are checked.
    skip_fast: leave out shops on the fast lane (the loop runs those on their own)."""
    cfg = load_config()
    con = db()
    con.row_factory = sqlite3.Row
    delay = cfg.get("delay_seconds", [4, 10])
    started = [False]

    def pause():
        # Polite random wait before every request except the first.
        if started[0]:
            time.sleep(random.uniform(*delay))
        started[0] = True

    now = datetime.now()
    items = [i for i in cfg["items"] if i and i.get("url") and not i.get("paused")]
    items += tracked_items(cfg, con)
    searches = [s for s in cfg.get("searches") or [] if s and not s.get("paused")]
    if skip_fast:
        searches = [s for s in searches if not is_fast(s)]
    searches = [s for s in searches if not cooling_down(s)]
    if not force:
        items = [i for i in items if is_due(con, "item:" + i["url"].strip(), i, cfg, now)]
        searches = [s for s in searches
                    if is_due(con, "search:" + (s.get("name") or s["shop"]), s, cfg, now)]
    cinemas = cinema_list(cfg) and (force or is_due(con, "cinemas", cfg["cinemas"], cfg, now))
    if not items and not searches and not cinemas:
        maybe_summary(cfg, con, now)
        con.close()
        return  # nothing due yet; stay quiet so the log isn't flooded every 15 minutes
    log(f"Checking {len(items)} items and {len(searches)} shop searches"
        + (f" and {len(cinema_list(cfg))} cinemas" if cinemas else ""))

    for item in items:
        url = item["url"].strip()
        host = urlparse(url).netloc
        if _item_cool.get(host, (0, 0))[0] > time.time():
            continue  # this shop bot-checked us; its items wait together
        mark_run(con, "item:" + url, now)
        pause()
        prev = con.execute("SELECT * FROM state WHERE url=?", (url,)).fetchone()
        try:
            shop, res = check(url, item.get("adapter"),
                              item.get("exclude_sellers", cfg.get("exclude_sellers")))
        except Refused as e:
            strikes = _item_cool.get(host, (0, 0))[1] + 1
            wait = min(10 * 60 * 2 ** (strikes - 1), 60 * 60)
            _item_cool[host] = (time.time() + wait, strikes)
            log(f"{host} answered with a bot check ({e}); leaving its items alone for {wait // 60} minutes")
            continue
        except Exception as e:
            save_failure(con, cfg, item.get("name"), url, e, prev)
            continue
        if host in _item_cool:
            _item_cool.pop(host)
            log(f"{host} is reading cleanly again")
        save(con, cfg, item, url, shop, res, prev)

    run_searches(cfg, searches, con, pause, now)
    if cinemas:
        mark_run(con, "cinemas", now)
        check_cinemas(cfg, con, pause)
    compare_alerts(cfg, con)
    maybe_summary(cfg, con, now)
    con.close()


# --------------------------------------------------------------------------
# Running all the time: python watch.py --loop
# --------------------------------------------------------------------------
# Launched once (start_watcher.bat, or the at-logon task from install_task.ps1 -AtLogon),
# it checks whatever is due every LOOP_TICK seconds. Shops with an `every` under a minute
# (e.g. every: 30s) get a fast lane of their own, so a slow pass over every other shop
# never holds them up.

LOOP_LOCK = HERE / "watch.loop.lock"  # held while the loop runs: only one loop at a time
RUN_LOCK = HERE / "watch.lock"        # held by whoever is checking (the loop, or a one-off run)
STOP_FILE = HERE / "watch.stop"       # python watch.py --stop creates it; the loop exits
STOPPED_FILE = HERE / "watch.stopped" # left by a loop that was stopped on purpose: --keepalive leaves it be
LOOP_TICK = 20
BACKOFF_CODES = {403, 429, 435, 503}  # the shop is refusing or rate-limiting us (Amazon: 503, Target: 435)
BACKOFF_FIRST = 2 * 60                # a fast lane that is refused waits 2 minutes, then 4, 8...
BACKOFF_MAX = 20 * 60                 # ...up to 20, and is back to full speed after one clean pass


def take_lock(path):
    """Hold a lock file for as long as this process lives, or None if another process has it."""
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def loop_running():
    lock = take_lock(LOOP_LOCK)
    if lock:
        lock.close()
    return lock is None


def crash(where):
    """Note an unexpected error and carry on: one line in watch.log, the traceback in watch.out.log."""
    import traceback
    with open(HERE / "watch.out.log", "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {where}\n{traceback.format_exc()}\n")
    log(f"ERROR in {where}: {sys.exc_info()[1]} (traceback in watch.out.log)")


def is_fast(s):
    """Whether a shop search runs in a lane of its own: `lane: true`, or an `every` under a minute."""
    if s.get("lane"):
        return True
    try:
        return (parse_every(s.get("every")) or 99) < 1
    except ValueError:
        return False


def rush_factor(cfg, now):
    """Release-day mode: inside rush: between, on one of rush: dates, lanes wait only
    `factor` times as long (e.g. 0.6). Outside it, 1."""
    rush = cfg.get("rush") or {}
    dates = {str(d) for d in as_list(rush.get("dates"))}
    if dates and now.date().isoformat() not in dates:
        return 1
    try:
        if not rush or not in_window(rush.get("between"), now):
            return 1
    except ValueError:
        return 1
    return float(rush.get("factor", 1))


_last_good = {}   # lane name -> time of its last clean pass, for the gone-quiet alarm
_quiet = set()    # lanes already reported as quiet, so it's one message per quiet spell
_quiet_rang = set()  # lanes that rang the phone for being blind too long (once per spell)
_probing = set()  # lanes of a shop that blocks us (probe_every), tried rarely and not called quiet
PROBE_AFTER = 3   # refusals in a row before a lane with probe_every switches to probing


def search_name(s):
    return s.get("name") or s["shop"]


def fast_lane(name, stop):
    """Check one shop search over and over: every `every` seconds, or a random number of
    seconds within `jitter` (e.g. [25, 40]) so the requests don't tick like a clock."""
    con = db()
    con.row_factory = sqlite3.Row
    turn, strikes = 0, 0
    _last_good[name] = time.time()
    s = next((x for x in load_config().get("searches") or [] if x and search_name(x) == name), {})
    row = con.execute("SELECT fails FROM state WHERE url=?", (s.get("shop"),)).fetchone()
    if s.get("probe_every") and row and (row["fails"] or 0) >= PROBE_AFTER:
        # Still blocked from before the restart: carry on probing rather than knocking 3 times again.
        strikes = PROBE_AFTER
        _probing.add(name)
    log(f"Fast lane '{name}' started" + (" (probing: it was refusing the watcher)" if name in _probing else ""))
    while not stop.is_set():
        wait = 30
        try:
            cfg = load_config()
            s = next((x for x in cfg.get("searches") or [] if x and search_name(x) == name), None)
            if not s or s.get("paused") or not is_fast(s):
                log(f"Fast lane '{name}' stopped (no longer set to a lane of its own)")
                break
            jitter = s.get("jitter")
            # Without a jitter, wobble 15% around `every` so the shops don't see a clock.
            wait = random.uniform(*jitter) if jitter else \
                parse_every(s.get("every") or cfg.get("default_every") or DEFAULT_EVERY) * 60 * random.uniform(0.85, 1.15)
            now = datetime.now()
            wait *= rush_factor(cfg, now)
            if not in_window(s.get("only_between") or cfg.get("only_between"), now):
                _last_good[name] = time.time()
                stop.wait(60)
                continue
            if s.get("rotate_queries"):
                # One query per pass, taking turns: the same reach for a fraction of the requests.
                # every_pass queries are read on every pass on top (a broad one puts whatever
                # is in stock first, so a restock is never more than one pass away).
                queries = as_list(s.get("query"))
                s = {**s, "query": as_list(s.get("every_pass")) + [queries[turn % len(queries)]]}
                turn += 1
            errors = run_searches(cfg, [s], con, lambda: time.sleep(random.uniform(1, 3)),
                                  now, quiet=True)
            codes = {getattr(getattr(e, "response", None), "status_code", None) for e in errors}
            refused = codes & BACKOFF_CODES
            if refused:
                strikes += 1
                wait = min(BACKOFF_FIRST * 2 ** (strikes - 1), BACKOFF_MAX) * random.uniform(0.8, 1.2)
                probe = s.get("probe_every")
                if probe and strikes >= PROBE_AFTER:
                    # Blocked, not just busy: try once in a long while and stay out of the way.
                    wait = parse_every(probe) * 60 * random.uniform(0.95, 1.05)
                    _probing.add(name)
                log(f"Fast lane '{name}': got HTTP {min(refused)}, waiting {wait / 60:.0f} minutes")
                if strikes == PROBE_AFTER:  # a single refusal is routine; say so once it keeps happening
                    notify(cfg, f"{name} is refusing the watcher",
                           f"{name} answered HTTP {min(refused)} {PROBE_AFTER} times running, so it is "
                           + (f"only tried every {probe} until it answers again; you'll be pinged then."
                              if probe else
                              f"checked less often (up to every {BACKOFF_MAX // 60} minutes) until it answers again."),
                           error=True)
            elif strikes and not errors:
                log(f"Fast lane '{name}': back to normal speed")
                strikes = 0
                if name in _probing:
                    _probing.discard(name)
                    notify(cfg, f"{name} is answering the watcher again",
                           f"{name} let the watcher in again, so it is checked every {s.get('every')} again.",
                           highlight=name)
            if not errors:
                _last_good[name] = time.time()
        except Exception:
            crash(f"fast lane '{name}'")
        stop.wait(wait)
    con.close()


def loop():
    """Keep checking until `python watch.py --stop`. Returns an exit code."""
    import threading
    loop_lock = take_lock(LOOP_LOCK)
    if loop_lock is None:
        print("The watcher is already running. Stop it with: python watch.py --stop")
        return 1
    STOP_FILE.unlink(missing_ok=True)
    STOPPED_FILE.unlink(missing_ok=True)
    run_lock = take_lock(RUN_LOCK)
    while run_lock is None and not STOP_FILE.exists():
        time.sleep(5)  # a one-off run (the old scheduled task, say) is still going
        run_lock = take_lock(RUN_LOCK)
    log(f"Watcher started (pid {os.getpid()}); stop it with: python watch.py --stop")
    stop, lanes = threading.Event(), {}
    last_heartbeat = 0
    threading.Thread(target=sitemap_lane, args=(stop,), daemon=True).start()
    while not STOP_FILE.exists():
        try:
            cfg = load_config()
            for s in cfg.get("searches") or []:
                if s and not s.get("paused") and is_fast(s):
                    name = search_name(s)
                    if name not in lanes or not lanes[name].is_alive():
                        lanes[name] = threading.Thread(target=fast_lane, args=(name, stop), daemon=True)
                        lanes[name].start()
            check_quiet(cfg, lanes)
            if time.time() - last_heartbeat >= 10 * 60:
                last_heartbeat = time.time()
                alive = [n for n, t in lanes.items() if t.is_alive()]
                oldest = max(alive, key=lambda n: time.time() - _last_good.get(n, time.time()), default=None)
                log(f"Lanes: {len(alive)} running" + (
                    f"; longest since a clean pass: {oldest} {(time.time() - _last_good[oldest]) / 60:.0f} min"
                    if oldest else ""))
            run(skip_fast=True)
        except Exception:
            crash("watcher loop")
        for _ in range(LOOP_TICK):
            if STOP_FILE.exists():
                break
            time.sleep(1)
    stop.set()
    for t in lanes.values():
        t.join(timeout=60)
    STOP_FILE.unlink(missing_ok=True)
    STOPPED_FILE.touch()
    log("Watcher stopped")
    return 0


def check_quiet(cfg, lanes):
    """Gone-quiet alarm: a lane with no clean pass for quiet_minutes (blocked, broken or
    stuck) sends one error alert, and a note when it reads cleanly again."""
    if os.environ.get("WATCHER_QUIET_ALARM") == "off":
        return  # the GitHub Actions copy restarts every ~20 min and some shops always block it
    own = {search_name(s): s.get("quiet_minutes") for s in cfg.get("searches") or [] if s}
    shops = {search_name(s): s.get("shop") for s in cfg.get("searches") or [] if s}
    for name, t in lanes.items():
        if not t.is_alive() or name in _probing:
            continue
        # A shop can set its own quiet_minutes (Amazon US refuses for long stretches as a matter of course).
        limit = float(own.get(name) or cfg.get("quiet_minutes", 20)) * 60
        since = time.time() - _last_good.get(name, time.time())
        if since >= limit and name not in _quiet:
            _quiet.add(name)
            log(f"QUIET '{name}': no clean read for {since / 60:.0f} minutes")
            notify(cfg, f"{name} has gone quiet",
                   f"The watcher hasn't had a clean read of {name} for {since / 60:.0f} minutes "
                   f"(refused, failing or stuck). Stock changes there could be missed.", error=True)
        # Ring the phone once when a ZAR shop stays blind for quiet_ring_minutes (default 60):
        # Toys R Us timed out for two weeks with only a silent Discord note, and a restock was missed.
        ring_after = float(cfg.get("quiet_ring_minutes", 60)) * 60
        shop = shops.get(name)
        if (since >= max(limit, ring_after) and name not in _quiet_rang and shop
                and currency_for(shop) == "ZAR"):
            _quiet_rang.add(name)
            log(f"QUIET '{name}': no clean read for {since / 60:.0f} minutes, ringing")
            notify(cfg, f"{name} can't be read",
                   f"The watcher hasn't had a clean read of {name} for {since / 60:.0f} minutes. "
                   f"Restocks there will be missed until it reads again; check the shop yourself.",
                   url=shop, urgent=True, error=True, ring=True)
        if since < limit and name in _quiet:
            _quiet.discard(name)
            log(f"'{name}' is reading cleanly again")
        if since < limit and name in _quiet_rang:
            _quiet_rang.discard(name)
            notify(cfg, f"{name} is reading again", f"The watcher can read {name} again.", url=shop)


def keepalive():
    """Run by the keep-alive task every few minutes: start the loop again if it died
    (killed, crashed), but not if it was stopped on purpose with --stop."""
    if loop_running() or STOPPED_FILE.exists():
        return 0
    logfile = HERE / "watch.log"
    since = datetime.fromtimestamp(logfile.stat().st_mtime) if logfile.exists() else None
    down = f" (quiet since {since:%d %b %H:%M})" if since else ""
    log(f"Keep-alive: the watcher wasn't running{down}; starting it again")
    try:
        notify(load_config(), "Price watcher restarted",
               f"The watcher had stopped without being asked to{down}, so it was started again.",
               error=True)
    except Exception:
        crash("keep-alive alert")
    return loop()


def stop_loop():
    if not loop_running():
        print("The watcher isn't running.")
        return 0
    STOP_FILE.touch()
    print("Asked the watcher to stop; waiting for it to finish what it's checking...")
    for _ in range(600):
        if not loop_running():
            print("Stopped.")
            return 0
        time.sleep(1)
    print("It hasn't stopped after 10 minutes; end pythonw.exe in Task Manager if it's stuck.")
    return 1


# --------------------------------------------------------------------------
# Summary: one message with everything, on its own schedule
# --------------------------------------------------------------------------

def build_summary(cfg, con, limit=15):
    """Cheapest listing per comparison group, then everything in stock now."""
    lines = []
    groups = compare_groups(cfg, con)
    if groups:
        lines.append("**Cheapest per product** (landed rand)")
        for name, listed in groups.items():
            if not listed:
                lines.append(f"{name}: nothing listed")
                continue
            best = listed[0]
            stocked = [x for x in listed if x["in_stock"]]
            lines.append(f"{name}: {money(best['landed'])} at {best['shop']}"
                         f"{'' if best['in_stock'] else ' (out)'}"
                         + (f", in stock from {money(stocked[0]['landed'])} at {stocked[0]['shop']}"
                            if stocked and stocked[0] is not best else ""))
        lines.append("")
    rows = [r for r in latest_listings(con) if r[2]]
    rows.sort(key=lambda r: landed_zar(r[1], r[0], cfg) or 0)
    lines.append(f"**In stock now ({len(rows)})**")
    for url, price, _, title, note in rows[:limit]:
        pre = " pre-order" if note == "pre-order" else ""
        lines.append(f"{money(price, currency_for(url))} {shop_for(url)[0]}{pre}: {(title or url)[:70]}")
    if len(rows) > limit:
        lines.append(f"...and {len(rows) - limit} more (see the GUI)")
    total = con.execute("SELECT COUNT(*) FROM state WHERE url LIKE 'http%' AND price IS NOT NULL").fetchone()[0]
    lines.append("")
    lines.append(f"Tracking {total} products.")
    return "\n".join(lines)


def send_summary(cfg, con):
    notify(cfg, "Price watcher summary", build_summary(cfg, con))
    log("Sent summary")


def maybe_summary(cfg, con, now):
    """Send the summary when its schedule (summary: every / only_between) says so."""
    sched = cfg.get("summary") or {}
    if not sched or sched.get("enabled") is False:
        return
    if is_due(con, "summary", {"every": sched.get("every", "1d"),
                               "only_between": sched.get("only_between")}, {}, now):
        mark_run(con, "summary", now)
        send_summary(cfg, con)


def history(url):
    con = db()
    rows = con.execute(
        "SELECT checked_at, price, in_stock, note, error FROM checks WHERE url=? ORDER BY checked_at",
        (url,)).fetchall()
    last = object()
    for at, price, in_stock, note, error in rows:
        key = (price, in_stock, note, bool(error))
        if key == last:
            continue  # only print changes
        last = key
        if error:
            print(f"{at}  error: {error}")
        else:
            print(f"{at}  {money(price):>12}  {'in stock' if in_stock else 'out' if in_stock == 0 else '?'}  {note or ''}")
    low = con.execute("SELECT MIN(price), MAX(price) FROM checks WHERE url=?", (url,)).fetchone()
    print(f"Lowest seen {money(low[0])}, highest seen {money(low[1])}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", metavar="URL", help="check one URL and print what was found")
    ap.add_argument("--adapter", choices=ADAPTERS, help="force a parser for --test")
    ap.add_argument("--search", metavar="NAME", help="run one shop search from watchlist.yaml and print matches")
    ap.add_argument("--sitemap", metavar="NAME", help="run one sitemaps: job now (tracks and alerts as usual)")
    ap.add_argument("--compare", action="store_true", help="show SA and import prices side by side, in rand")
    ap.add_argument("--history", metavar="URL")
    ap.add_argument("--test-alert", action="store_true")
    ap.add_argument("--summary", action="store_true", help="send the summary of everything now")
    ap.add_argument("--all", action="store_true", help="check everything now, ignoring each entry's schedule")
    ap.add_argument("--loop", action="store_true", help="keep running and check everything on its own schedule")
    ap.add_argument("--stop", action="store_true", help="stop the running watcher (started with --loop)")
    ap.add_argument("--keepalive", action="store_true",
                    help="start the watcher if it died, unless it was stopped with --stop (for the keep-alive task)")
    ap.add_argument("--status", action="store_true", help="say whether the watcher is running")
    ap.add_argument("--cinemas", nargs="?", const="", metavar="FILM",
                    help="show each cinema's sessions without saving or alerting (optionally for another film)")
    a = ap.parse_args()
    # Cinema names are Japanese; don't let a non-UTF-8 console stop the run.
    sys.stdout.reconfigure(errors="replace")

    if a.test:
        shop, res = check(a.test, a.adapter, load_config().get("exclude_sellers"))
        print(f"shop:     {shop}\nparser:   {res.source}\ntitle:    {res.title}\n"
              f"price:    {money(res.price, currency_for(a.test))}\nin stock: {res.in_stock}\nnote:     {res.note}")
    elif a.search:
        cfg = load_config()
        defaults = {"exclude_sellers": cfg.get("exclude_sellers"), **(cfg.get("search_defaults") or {})}
        for s in cfg.get("searches") or []:
            if a.search.lower() in (s.get("name") or s["shop"]).lower():
                found = search_shop({**defaults, **s})
                print(f"{s.get('name')}: {len(found)} matches")
                for url, res in found.items():
                    stock = {True: "in stock", False: "out", None: "?"}[res.in_stock]
                    print(f"  {money(res.price, currency_for(url)):>12}  {stock:8} {res.note:9} {res.title}\n      {url}")
    elif a.sitemap:
        cfg = load_config()
        con = db()
        con.row_factory = sqlite3.Row
        for job in cfg.get("sitemaps") or []:
            if job and a.sitemap.lower() in job.get("name", "").lower():
                r = run_sitemap(cfg, job, con)
                print(f"{job['name']}: {r['files']} files, {r['links']} links, "
                      f"{len(r['candidates'])} look wanted, {r['added']} newly tracked"
                      + (f"; stopped: {r['stopped']}" if r["stopped"] else ""))
                for url, lastmod in sorted(r["candidates"].items()):
                    print(f"  {lastmod[:10]:10}  {url}")
    elif a.compare:
        cfg = load_config()
        con = db()
        print_compare(cfg, con)
    elif a.cinemas is not None:
        print_cinemas(load_config(), a.cinemas or None)
    elif a.history:
        history(a.history)
    elif a.summary:
        con = db()
        send_summary(load_config(), con)
        print("Sent.")
    elif a.test_alert:
        notify(load_config(), "Price watcher test", "If you can read this, alerts work.",
               ring=True, highlight="TEST")
        print("Sent.")
    elif a.loop:
        return loop()
    elif a.keepalive:
        return keepalive()
    elif a.stop:
        return stop_loop()
    elif a.status:
        print("The watcher is running." if loop_running() else "The watcher isn't running.")
    else:
        lock = take_lock(RUN_LOCK)
        if lock is None and not a.all:
            return 0  # the loop (or another run) is already checking; nothing to add
        run(force=a.all)


if __name__ == "__main__":
    # The scheduled task runs this under pythonw (no console window), where
    # stdout/stderr are None. log() already writes watch.log, so drop print()
    # output and keep tracebacks in watch.out.log.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(HERE / "watch.out.log", "a", encoding="utf-8", buffering=1)
    sys.exit(main())
