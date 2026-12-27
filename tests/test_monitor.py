"""Offline checks for the page parsing and alert logic. Run: python tests/test_monitor.py"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("MAX_PRICE", None)
import monitor  # noqa: E402

monitor.XBOX_URL = ""  # the PS5 tests below run one Walmart item; the Xbox is tested at the end

RESELLER, WALMART, OPEN_BOX = "7D41131D710C33F1AA0E29FE223F3B12", "7C3AA4268C833F3FB2D9217803A3C465", "ADF3E"


def offer(offer_id, new, status, price):
    """Shaped like the live page's conditionOffers entries (captured 2026-10-20)."""
    return {"offerId": offer_id, "isConditionNew": new,
            "availabilityStatus": {"display": status.title(), "value": status},
            "condition": {"code": 1 if new else 9, "text": "New" if new else "Open Box"},
            "price": {"price": price, "priceString": None if price is None else f"${price:,.2f}"}}


def page(offers, selected, top_status, top_price):
    product = {"selectedOfferId": selected, "isConditionNew": True, "availabilityStatus": top_status,
               "priceInfo": {"currentPrice": {"price": top_price}},
               "secondaryOfferPrice": {"currentPrice": {"price": 899}},
               "conditionOffers": offers,
               "fulfillmentOptions": [{"type": "SHIPPING", "availabilityStatus": top_status}]}
    data = {"props": {"pageProps": {"initialData": {"data": {"product": product}}}}}
    return f'<div></div><script id=__NEXT_DATA__ type="application/json" nonce=x>{json.dumps(data)}</script>'


cases = [
    # Live page 2026-10-20: New in stock from a reseller at $1,644.99, Open Box in stock -> no alert.
    ("reseller over limit",
     page([offer(RESELLER, True, "IN_STOCK", 1644.99), offer(OPEN_BOX, False, "IN_STOCK", None)],
          RESELLER, "IN_STOCK", 1644.99), "out"),
    # Live page 2026-10-19: New out of stock at $899, Open Box in stock -> no alert.
    ("walmart out of stock",
     page([offer(WALMART, True, "OUT_OF_STOCK", 899), offer(OPEN_BOX, False, "IN_STOCK", None)],
          WALMART, "OUT_OF_STOCK", 899), "out"),
    ("walmart restock at $899",
     page([offer(WALMART, True, "IN_STOCK", 899), offer(OPEN_BOX, False, "IN_STOCK", None)],
          WALMART, "IN_STOCK", 899), "in"),
    ("exactly $1,000 is not under", page([offer(WALMART, True, "IN_STOCK", 1000)], WALMART, "IN_STOCK", 1000), "out"),
    ("$999.99 is under", page([offer(WALMART, True, "IN_STOCK", 999.99)], WALMART, "IN_STOCK", 999.99), "in"),
    ("offer price missing, page price used",
     page([offer(WALMART, True, "IN_STOCK", None)], WALMART, "IN_STOCK", 899), "in"),
    ("offer price missing, page price over limit",
     page([offer(RESELLER, True, "IN_STOCK", None)], RESELLER, "IN_STOCK", 1644.99), "out"),
    ("no price anywhere still alerts", page([offer(WALMART, True, "IN_STOCK", None)], WALMART, "IN_STOCK", None), "in"),
    ("cheap Open Box ignored",
     page([offer(RESELLER, True, "OUT_OF_STOCK", 1644.99), offer(OPEN_BOX, False, "IN_STOCK", 500)],
          RESELLER, "OUT_OF_STOCK", 1644.99), "out"),
    ("no conditionOffers, top-level fallback under limit", page([], None, "IN_STOCK", 899), "in"),
    ("no conditionOffers, top-level fallback over limit", page([], None, "IN_STOCK", 1644.99), "out"),
    ("bot check page", "<title>Robot or human?</title>", "blocked"),
    ("selected Open Box with no New entry is not treated as New",
     page([offer(OPEN_BOX, False, "IN_STOCK", 649)], OPEN_BOX, "IN_STOCK", 649), "unknown"),
]
failed = 0
for name, html, want in cases:
    got = monitor.parse(html)
    ok = got[0] == want
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}")


def alerts(seq, last=None):
    """Feed fake check results through main() and return the Discord messages it would send."""
    seq = list(seq)

    def fake_fetch():
        if not seq:
            raise KeyboardInterrupt
        return seq.pop(0)

    sent = []
    monitor.PSDIRECT_CODE = ""  # Walmart only here; stores together are tested below
    monitor.fetch, monitor.notify, monitor.log = fake_fetch, sent.append, lambda m: None
    monitor.time.sleep = lambda s: None
    try:
        monitor.main()
    except KeyboardInterrupt:
        pass
    return sent


over = ("out", "New: IN_STOCK at $1,644.99, not under $1,000")
under = ("in", "New: IN_STOCK at $899.00")
transitions = [
    ("reseller then Walmart restock alerts once", [over, over, under, under], 1),
    ("reseller only never alerts", [over] * 5, 0),
    ("restock, sells out, restocks again alerts twice", [under, ("out", "New: OUT_OF_STOCK"), under], 2),
    ("unknown check in between does not re-alert", [under, ("unknown", "x"), under], 1),
]
for name, seq, want in transitions:
    got = [m for m in alerts(seq) if m.startswith("🚨")]
    ok = len(got) == want
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {len(got)} alert(s)")
import subprocess  # noqa: E402
for raw, want in [("$1,000", 1000.0), ("999.99", 999.99), ("", 1000.0), ("abc", 1000.0)]:
    out = subprocess.run([sys.executable, "-c", "import monitor; print(monitor.MAX_PRICE)"],
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         env={**os.environ, "MAX_PRICE": raw}, capture_output=True, text=True).stdout.strip()
    ok = out == str(want)
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} MAX_PRICE={raw!r} -> {out}")
msgs = alerts([over, under])
print("sample alert:", msgs[-1].splitlines()[0])



def both(ps5_seq, psd_seq, run_for=1000):
    """Run main() with both stores on a fake clock; returns (messages, checks done per store)."""
    ps5_seq, psd_seq, sent, clock = list(ps5_seq), list(psd_seq), [], [0.0]
    counts = {"ps5": 0, "psdirect": 0}

    def take(seq, key, idle):
        counts[key] += 1
        return seq.pop(0) if seq else idle

    def sleep(s):
        clock[0] += max(s, 0)
    monitor.PSDIRECT_CODE, monitor.RUN_FOR, monitor.STATE_FILE, monitor.PSDIRECT_STATE_FILE = "1000050805", run_for, "", ""
    monitor.INTERVAL, monitor.PSDIRECT_INTERVAL = 15, 10
    monitor.fetch = lambda: take(ps5_seq, "ps5", ("out", "x"))
    monitor.psdirect_fetch = lambda: take(psd_seq, "psdirect", ("out", "stock: outOfStock"))
    monitor.notify, monitor.log = sent.append, lambda m: None
    monitor.time.sleep, monitor.time.time = sleep, lambda: clock[0]
    monitor.main()
    return sent, counts


# Both stores together on their workflow intervals: Walmart PS5 15s, PlayStation Direct 10s.
psd_in = ("in", "stock: inStock, $899")
sent, counts = both([over, under, under], [("out", "stock: outOfStock")] * 3 + [psd_in] * 3)
ok = (len(sent) == 2 and any("Walmart Business" in m for m in sent) and any("PlayStation Direct" in m for m in sent)
      and 60 <= counts["ps5"] <= 75 and 90 <= counts["psdirect"] <= 112)
failed += not ok
print(f"{'ok  ' if ok else 'FAIL'} both alert once each, labelled, Walmart every ~15s and PlayStation Direct every ~10s: "
      f"checks={counts}")
sent, counts = both([("blocked", "HTTP 403")] * 100, [], run_for=3000)
ok = 270 <= counts["psdirect"] <= 335 and counts["ps5"] < counts["psdirect"]
failed += not ok
print(f"{'ok  ' if ok else 'FAIL'} Walmart blocked backoff doesn't slow PlayStation Direct: checks={counts}")
ok = any(m.startswith("⚠️ PS5 Pro") for m in sent) and not any("PlayStation Direct" in m for m in sent)
failed += not ok
print(f"{'ok  ' if ok else 'FAIL'} trouble warning names the store")

def psdirect_answer(stock, code="1000050805", price=899):
    """Shaped like the live productList answer (captured 2026-11-17: outOfStock)."""
    return json.dumps({"currentPage": 0, "products": [{
        "baseProduct": f"{code}Base", "code": code, "name": "PlayStation®5 Pro Console", "loginGated": True,
        "categoryHierarchy": [{"code": "SIECategory110", "name": "PS5 Consoles"}],
        "price": {"basePrice": str(price), "currencyIso": "USD", "value": price}, "purchasable": True,
        "stock": {"isProductLowStock": stock == "lowStock", "stockLevelStatus": stock}}]})


monitor.PSDIRECT_CODE = "1000050805"
psdirect_cases = [
    ("psdirect live today: out of stock", psdirect_answer("outOfStock"), "", "out"),
    ("psdirect in stock", psdirect_answer("inStock"), "", "in"),
    ("psdirect low stock", psdirect_answer("lowStock"), "", "in"),
    ("psdirect other product ignored", psdirect_answer("inStock", code="1000041051"), "", "unknown"),
    ("psdirect blank stock", psdirect_answer(""), "", "unknown"),
    ("psdirect not JSON", "<html>Oops</html>", "", "unknown"),
    ("psdirect Access Denied", "<html><title>Access Denied</title></html>", "", "blocked"),
    ("psdirect waiting room", "<html>queue</html>",
     "https://direct-queue.playstation.com/?c=sonyied&e=psdirectprodku1", "in"),
]
for name, text, url, want in psdirect_cases:
    got = monitor.psdirect_parse(text, url)
    ok = got[0] == want
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}")
print("sample psdirect alert:", monitor.psdirect_alert_text(monitor.psdirect_parse(
    psdirect_answer("inStock"))[1]).splitlines()[0])

# PlayStation Direct every ~10s alongside Walmart, alerts once.
ps_seq = [("out", "stock: outOfStock")] * 5 + [("in", "stock: inStock, $899")] * 5
psd_count = [0]


def fake_psd():
    psd_count[0] += 1
    return ps_seq.pop(0) if ps_seq else ("out", "stock: outOfStock")


monitor.psdirect_fetch = fake_psd
orig_main_code = "1000050805"
sent, clock = [], [0.0]
monitor.RUN_FOR, monitor.PSDIRECT_CODE, monitor.PSDIRECT_INTERVAL = 1000, orig_main_code, 10
monitor.PSDIRECT_STATE_FILE = ""
monitor.fetch = lambda: ("out", "x")
monitor.notify, monitor.log = sent.append, lambda m: None
monitor.time.sleep = lambda s: clock.__setitem__(0, clock[0] + max(s, 0))
monitor.time.time = lambda: clock[0]
monitor.main()
psd_alerts = [m for m in sent if "PlayStation Direct" in m]
ok = len(psd_alerts) == 1 and 90 <= psd_count[0] <= 112 and len(sent) == 1
failed += not ok
print(f"{'ok  ' if ok else 'FAIL'} PlayStation Direct checked every ~10s and alerts once: "
      f"checks={psd_count[0]} alerts={len(psd_alerts)}")

# Xbox Series S: same Walmart page reading, but $500 or less counts (inclusive).
XBOX = "XB0X5"
xbox_cases = [
    ("xbox at exactly $500 alerts", page([offer(XBOX, True, "IN_STOCK", 500)], XBOX, "IN_STOCK", 500), "in"),
    ("xbox at $379 alerts", page([offer(XBOX, True, "IN_STOCK", 379)], XBOX, "IN_STOCK", 379), "in"),
    ("xbox at $500.01 does not", page([offer(XBOX, True, "IN_STOCK", 500.01)], XBOX, "IN_STOCK", 500.01), "out"),
    ("xbox out of stock at $379", page([offer(XBOX, True, "OUT_OF_STOCK", 379)], XBOX, "OUT_OF_STOCK", 379), "out"),
    ("xbox top-level fallback at $500", page([], None, "IN_STOCK", 500), "in"),
]
for name, html, want in xbox_cases:
    got = monitor.parse(html, 500, inclusive=True)
    ok = got[0] == want
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}")
ok = monitor.parse(page([offer(XBOX, True, "IN_STOCK", 1000)], XBOX, "IN_STOCK", 1000))[0] == "out"
failed += not ok
print(f"{'ok  ' if ok else 'FAIL'} PS5 limit stays strictly under $1,000")

# The Xbox watch runs alongside the others, reads its own URL with the inclusive $500 limit, and alerts once.
calls, sent, clock = [], [], [0.0]


def fake_walmart(url=None, max_price=None, inclusive=False):
    calls.append((url, max_price, inclusive))
    if url == monitor.XBOX_URL:
        return ("in", "New: IN_STOCK at $500.00") if len(calls) > 20 else ("out", "New: OUT_OF_STOCK")
    return ("out", "x")


monitor.XBOX_URL = "https://business.walmart.com/ip/11213159055"
monitor.XBOX_MAX_PRICE, monitor.XBOX_INTERVAL, monitor.XBOX_STATE_FILE = 500.0, 15, ""
monitor.RUN_FOR, monitor.PSDIRECT_CODE = 1000, ""
monitor.fetch = fake_walmart
monitor.notify, monitor.log = sent.append, lambda m: None
monitor.time.sleep = lambda s: clock.__setitem__(0, clock[0] + max(s, 0))
monitor.time.time = lambda: clock[0]
monitor.main()
xbox_calls = [c for c in calls if c[0] == monitor.XBOX_URL]
ok = (len(sent) == 1 and "Xbox Series S" in sent[0] and "$500 or less" in sent[0]
      and all(c[1:] == (500.0, True) for c in xbox_calls) and 60 <= len(xbox_calls) <= 75)
failed += not ok
print(f"{'ok  ' if ok else 'FAIL'} Xbox checked every ~15s at $500 or less and alerts once: "
      f"checks={len(xbox_calls)} alerts={len(sent)}")
print("sample xbox alert:", monitor.xbox_alert_text("New: IN_STOCK at $500.00").splitlines()[0])

sys.exit(1 if failed else 0)
