#!/usr/bin/env python3
"""Restock monitor for the PS5 Pro (Walmart Business, New only; PlayStation Direct) and the
Xbox Series S 512GB Robot White (Walmart Business, New at $500 or less).

Polls the product page, reads the "New" offer's availability and price from the
page's embedded __NEXT_DATA__ JSON, and posts to a Discord webhook when it becomes
in stock under MAX_PRICE. Open Box and other conditions are ignored, and so is a
New listing priced at MAX_PRICE or more (e.g. a reseller at $1,644.99).

Env vars:
  DISCORD_WEBHOOK_URL  required, the Discord channel webhook
  CHECK_INTERVAL       seconds from one check to the next, +/-10% (default 30)
  PRODUCT_URL          override the page to watch
  DISCORD_MENTION      optional text prepended to alerts, e.g. "@everyone" or "<@USER_ID>"
  RUN_FOR              stop after this many seconds (default 0 = run forever)
  STATE_FILE           file that remembers the last status between runs
  MAX_PRICE            only alert when the New price is below this (default 1000)
  PSDIRECT_CODE        the PlayStation Direct product code to watch; set it empty to stop watching it
  PSDIRECT_URL         the PlayStation Direct page linked in the alert
  PSDIRECT_STATE_FILE  like STATE_FILE, for PlayStation Direct
  PSDIRECT_INTERVAL    seconds from one PlayStation Direct check to the next, +/-10% (default 10)
  XBOX_URL             the Walmart Business Xbox Series S page; set it empty to stop watching it
  XBOX_MAX_PRICE       only alert when its New price is at or below this (default 500)
  XBOX_STATE_FILE      like STATE_FILE, for the Xbox Series S
  XBOX_INTERVAL        seconds from one Xbox check to the next, +/-10% (default 15)

PlayStation Direct is read from the small product API its own product page calls
to show "Currently Unavailable" or the Add button. It alerts, at any price, when
the stock status stops being "outOfStock", or when the request gets sent to
PlayStation's waiting room (direct-queue.playstation.com), which only switches on for a drop.

"""
import json
import os
import random
import re
import sys
import time
from datetime import datetime
from urllib.parse import urlparse

# curl_cffi mimics a real browser's TLS fingerprint. Walmart's bot check lets the
# mobile browser profiles through from cloud servers but blocks desktop ones.
from curl_cffi import requests as http

BROWSERS = ["chrome_android", "safari_ios"]

PRODUCT_URL = os.environ.get(
    "PRODUCT_URL",
    "https://business.walmart.com/ip/Sony-PlayStation-5-Pro-Console-PS5-Pro/18235967161"
    "?classType=REGULAR&conditionCode=1&conditionGroupCode=1",
)
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
INTERVAL = int(os.environ.get("CHECK_INTERVAL", "30"))
MENTION = os.environ.get("DISCORD_MENTION", "")
RUN_FOR = int(os.environ.get("RUN_FOR", "0"))  # stop after N seconds (0 = forever), for scheduled runs
STATE_FILE = os.environ.get("STATE_FILE", "")  # remembers last status between scheduled runs
HOME_URL = PRODUCT_URL.split("/ip/")[0] + "/"
# Accept "1000", "$1,000" or "999.99"; anything else falls back to 1000 rather than crashing.
try:
    MAX_PRICE = float(re.sub(r"[$,\s]", "", os.environ.get("MAX_PRICE", "")) or 1000)
except ValueError:
    MAX_PRICE = 1000.0
IN_STOCK = {"IN_STOCK", "AVAILABLE", "LIMITED_STOCK"}


def price_env(name, default):
    """Read a price env var like "500", "$1,000" or "499.99"; fall back to the default if it's not a number."""
    try:
        return float(re.sub(r"[$,\s]", "", os.environ.get(name, "")) or default)
    except ValueError:
        return float(default)


# A second Walmart Business item, read the same way as the PS5 Pro. Unlike the PS5 Pro,
# the limit is inclusive: c asked for alerts when it's $500 or less.
XBOX_NAME = "Xbox Series S 512GB (Robot White)"
XBOX_URL = os.environ.get(
    "XBOX_URL",
    "https://business.walmart.com/ip/XBOX-Series-S-All-Digital-Gaming-Console-512GB-SSD-Includes-XBOX-"
    "Wireless-Controller-120FPS-Robot-White/11213159055?classType=VARIANT")
XBOX_STATE_FILE = os.environ.get("XBOX_STATE_FILE", "")
XBOX_INTERVAL = int(os.environ.get("XBOX_INTERVAL", "15"))
XBOX_MAX_PRICE = price_env("XBOX_MAX_PRICE", 500)


PSDIRECT_NAME = "PS5 Pro"
PSDIRECT_CODE = os.environ.get("PSDIRECT_CODE", "1000050805")
PSDIRECT_URL = os.environ.get("PSDIRECT_URL",
                              "https://direct.playstation.com/en-us/buy-consoles/playstation5-pro-console")
PSDIRECT_STATE_FILE = os.environ.get("PSDIRECT_STATE_FILE", "")
PSDIRECT_INTERVAL = int(os.environ.get("PSDIRECT_INTERVAL", "10"))
PSDIRECT_API = ("https://api.direct.playstation.com/commercewebservices/ps-direct-us/users/anonymous/products/"
                "productList?fields=BASIC&productCodes={}")
PSDIRECT_BROWSERS = ["chrome", "safari", "chrome_android", "safari_ios"]


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def status_value(v):
    """availabilityStatus is either "IN_STOCK" or {"display": "In stock", "value": "IN_STOCK"}."""
    if isinstance(v, dict):
        v = v.get("value")
    return str(v).upper() if v else None


def price_value(v):
    """Prices look like {"price": 1644.99, "priceString": "$1,644.99"}."""
    if isinstance(v, dict):
        v = v.get("price")
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def money(x):
    return f"${x:,.0f}" if x == int(x) else f"${x:,.2f}"


def judge(st, price, max_price=None, inclusive=False):
    """Turn a New offer's stock status and price into (status, detail).

    'in' means in stock AND under max_price (or at it, when inclusive), which is the
    only thing worth an alert. A missing price still counts as 'in' so a real restock
    is never skipped.
    """
    max_price = MAX_PRICE if max_price is None else max_price
    if st not in IN_STOCK:
        return "out", f"New: {st}"
    if price is None:
        return "in", "New: IN_STOCK, price not shown"
    if price < max_price or (inclusive and price == max_price):
        return "in", f"New: IN_STOCK at ${price:,.2f}"
    limit = f"{money(max_price)} or less" if inclusive else f"under {money(max_price)}"
    return "out", f"New: IN_STOCK at ${price:,.2f}, not {limit}"


def parse(html, max_price=None, inclusive=False):
    """Return (status, detail). status is 'in', 'out', 'blocked' or 'unknown'."""
    low = html.lower()
    if "robot or human" in low or "px-captcha" in low or "/blocked?" in low:
        return "blocked", "bot check page"
    m = re.search(r'<script[^>]*id=["\']?__NEXT_DATA__["\']?[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return "unknown", "no __NEXT_DATA__ on page"
    data = json.loads(m.group(1))
    product = (data.get("props", {}).get("pageProps", {})
               .get("initialData", {}).get("data", {}).get("product"))
    product = product if isinstance(product, dict) else {}
    page_price = price_value((product.get("priceInfo") or {}).get("currentPrice"))

    # The product's offers by condition look like
    #   "conditionOffers": [{"isConditionNew": true, "availabilityStatus": {"value": "IN_STOCK"},
    #                        "price": {"price": 1644.99}, ...},
    #                       {"isConditionNew": false, ...Open Box...}]
    # Only the New ones count.
    new_offers = [d for d in walk(data)
                  if d.get("isConditionNew") is True and "availabilityStatus" in d and "offerId" in d]
    results = []
    for d in new_offers:
        st = status_value(d.get("availabilityStatus"))
        if not st:
            continue
        price = price_value(d.get("price"))
        if price is None and d.get("offerId") == product.get("selectedOfferId"):
            price = page_price  # the page's headline price belongs to the selected offer
        results.append(judge(st, price, max_price, inclusive))
    if results:
        # Any qualifying New offer wins; otherwise report the first one.
        return next((r for r in results if r[0] == "in"), results[0])

    # Fallback: the page's main product. The URL pins conditionCode=1 (New),
    # so the selected offer should be the New one; skip it if it's a known non-New offer.
    not_new_ids = {d.get("offerId") for d in walk(data) if d.get("isConditionNew") is False}
    if product.get("isConditionNew") is not False and product.get("selectedOfferId") not in not_new_ids - {None}:
        st = status_value(product.get("availabilityStatus"))
        if st:
            return judge(st, page_price, max_price, inclusive)
    return "unknown", "availabilityStatus not found"


_session = None
_browser = 0


def new_session():
    """Start a fresh browser-like session, visiting the home page first for cookies."""
    global _session
    _session = http.Session(impersonate=BROWSERS[_browser % len(BROWSERS)])
    _session.get(HOME_URL, timeout=20)
    time.sleep(2)


def fetch(product_url=None, max_price=None, inclusive=False):
    """Check a Walmart Business page (the PS5 Pro unless another URL is given)."""
    global _browser
    if _session is None:
        new_session()
    product_url = product_url or PRODUCT_URL
    sep = "&" if "?" in product_url else "?"
    url = f"{product_url}{sep}_={int(time.time())}"  # cache buster
    r = _session.get(url, timeout=20, headers={"Referer": HOME_URL})
    if r.status_code in (403, 429) or r.status_code >= 500:
        result = "blocked", f"HTTP {r.status_code}"
    else:
        result = parse(r.text, max_price, inclusive)
    if result[0] == "blocked":  # switch browser profile and start over next time
        _browser += 1
        new_session()
    return result


def notify(text):
    if not WEBHOOK:
        log("DISCORD_WEBHOOK_URL not set, would have sent: " + text)
        return
    payload = {
        "content": f"{MENTION} {text}".strip(),
        "allowed_mentions": {"parse": ["everyone", "users", "roles"]},
    }
    for attempt in range(3):
        try:
            r = http.post(WEBHOOK, json=payload, timeout=15)
            if r.status_code < 300:
                return
            log(f"Discord returned {r.status_code}: {r.text[:200]}")
        except Exception as e:
            log(f"Discord error: {e}")
        time.sleep(2 ** attempt)


def in_waiting_room(url):
    """PlayStation's waiting room lives on its own host, e.g. direct-queue.playstation.com (queue-it)."""
    return "queue" in urlparse(url or "").netloc.lower()


def psdirect_parse(text, final_url="", code=None):
    """Return (status, detail) from the PlayStation Direct product API, status as in parse().

    The answer looks like (captured 2026-11-17):
      {"products": [{"code": "1000050805", "name": "PlayStation®5 Pro Console", "loginGated": true,
                     "price": {"value": 899, ...},
                     "stock": {"isProductLowStock": false, "stockLevelStatus": "outOfStock"}}]}
    """
    code = str(code or PSDIRECT_CODE)
    low = text.lower()
    if in_waiting_room(final_url) or "queue-it" in low or "queueit" in low:
        return "in", "PlayStation Direct sent the request to its waiting room (queue), so a drop is live"
    if "<title>access denied" in low or "px-captcha" in low or "/_incapsula_" in low:
        return "blocked", "bot check page"
    try:
        data = json.loads(text)
    except ValueError:
        return "unknown", "PlayStation Direct answer wasn't JSON"
    products = [d for d in walk(data) if str(d.get("code")) == code and isinstance(d.get("stock"), dict)]
    if not products:
        return "unknown", "stockLevelStatus not found in PlayStation Direct answer"
    p = products[0]
    stock = str(p["stock"].get("stockLevelStatus") or "").strip()
    price = price_value((p.get("price") or {}).get("value"))
    shown = f"stock: {stock or 'blank'}" + (f", {money(price)}" if price is not None else "")
    if not stock:
        return "unknown", shown
    if stock.lower() in ("outofstock", "out_of_stock"):
        return "out", shown
    return "in", shown + (", sign in to buy" if p.get("loginGated") else "")


_psdirect_session = None
_psdirect_browser = 0


def psdirect_fetch():
    global _psdirect_session, _psdirect_browser
    if _psdirect_session is None:
        _psdirect_session = http.Session(impersonate=PSDIRECT_BROWSERS[_psdirect_browser % len(PSDIRECT_BROWSERS)])
    r = _psdirect_session.get(f"{PSDIRECT_API.format(PSDIRECT_CODE)}&_={int(time.time())}", timeout=20,
                              headers={"Referer": PSDIRECT_URL, "Origin": "https://direct.playstation.com",
                                       "Accept": "application/json"})
    if in_waiting_room(str(r.url)):
        result = psdirect_parse(r.text, str(r.url))
    elif r.status_code in (403, 429) or r.status_code >= 500:
        result = "blocked", f"HTTP {r.status_code}"
    else:
        result = psdirect_parse(r.text, str(r.url))
    if result[0] == "blocked":  # switch browser profile next time
        _psdirect_browser += 1
        _psdirect_session = None
    return result


def psdirect_alert_text(detail):
    return f"🚨 **{PSDIRECT_NAME}: IN STOCK** on PlayStation Direct! ({detail})\n{PSDIRECT_URL}"


def xbox_fetch():
    return fetch(XBOX_URL, XBOX_MAX_PRICE, inclusive=True)


def xbox_alert_text(detail):
    return (f"🚨 **{XBOX_NAME} is IN STOCK at {money(XBOX_MAX_PRICE)} or less** on Walmart Business! "
            f"({detail})\n{XBOX_URL}")


def alert_text(detail):
    return (f"🚨 **PS5 Pro (New) is IN STOCK under {money(MAX_PRICE)}** on Walmart Business! "
            f"({detail})\n{PRODUCT_URL}")


def main():
    if "--test-discord" in sys.argv:
        notify("Restock monitor test message: Discord alerts are working.")
        return
    if "--demo-alert" in sys.argv:
        if "xbox" in sys.argv:
            sample = xbox_alert_text("New: IN_STOCK at $379.00")
        elif "psdirect" in sys.argv:
            sample = psdirect_alert_text("stock: inStock, $899, sign in to buy")
        else:
            sample = alert_text("New: IN_STOCK at $899.00")
        notify("🧪 **TEST, not a real restock.** This is what a restock alert looks like:\n" + sample)
        return
    if "--once" in sys.argv:
        print("PS5 Pro:", fetch())
        if PSDIRECT_CODE:
            print(f"{PSDIRECT_NAME} (PlayStation Direct):", psdirect_fetch())
        if XBOX_URL:
            print(f"{XBOX_NAME}:", xbox_fetch())
        return
    # Each product is checked on its own schedule with its own saved status,
    # so trouble with one store never delays or resets the others.
    watches = [Watch("PS5 Pro", lambda: fetch(), alert_text, STATE_FILE, PRODUCT_URL, INTERVAL)]
    if PSDIRECT_CODE:
        watches.append(Watch(f"{PSDIRECT_NAME} (PlayStation Direct)", lambda: psdirect_fetch(), psdirect_alert_text,
                             PSDIRECT_STATE_FILE, PSDIRECT_URL, PSDIRECT_INTERVAL))
    if XBOX_URL:
        watches.append(Watch(XBOX_NAME, lambda: xbox_fetch(), xbox_alert_text,
                             XBOX_STATE_FILE, XBOX_URL, XBOX_INTERVAL))
    for w in watches:
        log(f"Watching {w.url} every ~{w.interval}s")
    deadline = time.time() + RUN_FOR if RUN_FOR else None
    while deadline is None or time.time() < deadline:
        w = min(watches, key=lambda w: w.due)
        time.sleep(max(0, w.due - time.time()))
        if deadline is not None and time.time() >= deadline:
            break
        w.check_once()


class Watch:
    def __init__(self, name, check, alert, state_file, url, interval):
        self.name, self.check, self.alert, self.state_file, self.url = name, check, alert, state_file, url
        self.interval = interval
        self.last = None
        if state_file and os.path.exists(state_file):
            self.last = open(state_file).read().strip() or None
        self.blocked_streak = 0
        self.trouble_streak = 0  # checks in a row that couldn't read the stock status
        self.due = 0.0

    def check_once(self):
        started = time.time()
        try:
            status, detail = self.check()
        except Exception as e:
            status, detail = "unknown", f"error: {e}"
        log(f"{self.name}: {status}: {detail}")
        if status == "in" and self.last != "in":
            notify(self.alert(detail))
        if status in ("in", "out"):
            self.last = status
            if self.state_file:
                with open(self.state_file, "w") as f:
                    f.write(status)
            if self.trouble_streak >= 20:
                notify(f"✅ {self.name} restock monitor: reading the page normally again.")
            self.blocked_streak = self.trouble_streak = 0
        else:
            self.trouble_streak += 1
            if status == "blocked":
                self.blocked_streak += 1
            if self.trouble_streak == 20:
                notify(f"⚠️ {self.name} restock monitor: the last 20 checks couldn't read the stock status "
                       f"({detail}). Alerts may be missed until this clears.")
        # interval is the time from one check's start to the next, give or take 10% so
        # requests don't look robotic; back off when blocked.
        wait = self.interval * (min(self.blocked_streak, 6) + 1) if status == "blocked" else self.interval
        self.due = started + wait * random.uniform(0.9, 1.1)

if __name__ == "__main__":
    main()
