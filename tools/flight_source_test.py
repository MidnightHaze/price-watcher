"""One-off check: can GitHub's servers read Google Flights in a normal browser? Prints fares, saves nothing."""
import collections, random, re, sys
from fast_flights import FlightQuery as F, Passengers, create_query
from playwright.sync_api import sync_playwright

stats = collections.Counter()
ROW = re.compile(r"From ([\d,\s]+) South African rand", re.I)


def ask(page, label, legs, trip):
    q = create_query(flights=[F(date=d, from_airport=a, to_airport=b) for a, b, d in legs], trip=trip,
                     passengers=Passengers(adults=1), language="en", currency="ZAR")
    labels = []
    try:
        page.goto(q.url(), wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_selector('[aria-label*="South African rand"]', timeout=20000)
            page.wait_for_timeout(2500)
        except Exception:
            pass
        labels = page.eval_on_selector_all("[aria-label]", "e => e.map(x => x.getAttribute('aria-label'))")
    except Exception as e:
        print(f"{label}: ERROR {str(e)[:150]}")
    rows = {}
    for t in labels:
        m = ROW.search(t or "")
        if m and "flight with" in t.lower():
            rows[t] = int(re.sub(r"\D", "", m.group(1)))
    if not rows:
        stats["fail"] += 1
        text = " ".join(page.inner_text("body").split())[:300] if page.url != "about:blank" else ""
        print(f"{label}: NOTHING READ, at {page.url[:70]} | {text}")
        return None
    stats["ok"] += 1
    best = sorted(rows.items(), key=lambda r: r[1])
    print(f"{label}: {len(best)} options")
    for t, p in best[:3]:
        print(f"    R{p:,}  {' '.join(t.split())[:430]}")
    page.wait_for_timeout(random.uniform(1000, 2500))
    return best[0][1]


out, back = sys.argv[1:3]
day = lambda d, n: d[:-2] + f"{int(d[-2:]) + n:02d}"
print(f"\n=== {out} to {back} ===")
with sync_playwright() as p:
    page = p.chromium.launch().new_page(locale="en-ZA")
    for t in ("HND", "NRT"):
        ask(page, f"return JNB-{t}", [("JNB", t, out), (t, "JNB", back)], "round-trip")
    ask(page, "open jaw NRT in, OKA home", [("JNB", "NRT", out), ("OKA", "JNB", back)], "multi-city")
    for hub in ("BKK", "SIN", "HKG", "KUL", "ICN"):
        a = ask(page, f"return JNB-{hub}", [("JNB", hub, out), (hub, "JNB", back)], "round-trip")
        # a day's gap each way, because separate tickets don't protect a missed connection
        b = ask(page, f"return {hub}-NRT", [(hub, "NRT", day(out, 1)), ("NRT", hub, day(back, -1))], "round-trip")
        if a and b:
            print(f"  >> split via {hub}: R{a + b:,}")
print("\nTOTAL", dict(stats))
