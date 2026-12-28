"""One-off check: can GitHub's servers read Google Flights? Prints fares, saves nothing."""
import collections, random, time
from fast_flights import FlightQuery as F, Passengers, create_query, fetch_flights_html
from fast_flights.parser import parse

stats = collections.Counter()


def ask(label, legs, trip):
    q = create_query(flights=[F(date=d, from_airport=a, to_airport=b) for a, b, d in legs], trip=trip,
                     passengers=Passengers(adults=1), language="en", currency="ZAR")
    time.sleep(random.uniform(2, 4))
    html = ""
    try:
        html = fetch_flights_html(q)
        res = sorted((f for f in parse(html) if f.price), key=lambda f: f.price)
        stats["ok" if res else "empty"] += 1
    except Exception as e:
        stats["fail"] += 1
        low = html.lower()
        print(f"{label}: FAILED {type(e).__name__}: {str(e)[:120]} | {len(html)} bytes, "
              f"captcha={'unusual traffic' in low}, consent={'consent.google' in low}")
        return None
    print(f"{label}: {len(res)} options")
    for f in res[:3]:
        path = "-".join([f.flights[0].from_airport.code] + [s.to_airport.code for s in f.flights])
        print(f"    R{f.price:,}  {', '.join(f.airlines)}  {path}")
    return res[0].price if res else None


for out, back in [("2027-03-06", "2027-03-27"), ("2027-04-17", "2027-05-08"), ("2027-05-15", "2027-06-05"),
                  ("2027-06-12", "2027-07-03"), ("2027-07-03", "2027-07-24")]:
    print(f"\n=== {out} to {back} ===")
    for t in ("HND", "NRT"):
        ask(f"return JNB-{t}", [("JNB", t, out), (t, "JNB", back)], "round-trip")
    ask("open jaw: into NRT, home from OKA", [("JNB", "NRT", out), ("OKA", "JNB", back)], "multi-city")
    for hub in ("BKK", "SIN", "HKG", "KUL", "ICN"):
        a = ask(f"return JNB-{hub}", [("JNB", hub, out), (hub, "JNB", back)], "round-trip")
        # a day's gap each way, because separate tickets don't protect a missed connection
        d1 = out[:-2] + f"{int(out[-2:]) + 1:02d}"
        d2 = back[:-2] + f"{int(back[-2:]) - 1:02d}"
        b = ask(f"return {hub}-NRT", [(hub, "NRT", d1), ("NRT", hub, d2)], "round-trip")
        if a and b:
            print(f"  >> split via {hub}: R{a + b:,}")
print("\nTOTAL", dict(stats))
