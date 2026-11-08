"""Read-only scan of Takealot's product sitemaps for Pokemon 30th Celebration listings.

Fetches sitemap.xml, then each sitemap_nonbook_N.xml.gz one at a time (3s apart).
Stops immediately on 403 / 429 / Cloudflare challenge, since the live watcher shares this IP.
Writes matches to tools/takealot_30th_found.csv.
"""
import csv
import gzip
import re
import sys
import time
from pathlib import Path

import requests

INDEX_URL = "https://www.takealot.com/sitemap.xml"
DELAY = 3
TIMEOUT = 60
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
OUT = Path(__file__).resolve().parent / "takealot_30th_found.csv"
CHECK_PLID = "PLID104479621"

URL_BLOCK = re.compile(rb"<url>(.*?)</url>", re.S)
LOC = re.compile(rb"<loc>\s*(.*?)\s*</loc>", re.S)
LASTMOD = re.compile(rb"<lastmod>\s*(.*?)\s*</lastmod>", re.S)
PLID_RE = re.compile(r"PLID\d+", re.I)


class Blocked(Exception):
    pass


def is_match(url: str) -> bool:
    u = url.lower()
    if "30th-celebration" in u:
        return True
    return "pokemon" in u and any(k in u for k in ("30th", "ultra-premium", "figure-collection", "ditto"))


def fetch(session, url):
    r = session.get(url, timeout=TIMEOUT)
    body = r.content
    head = body[:4000].lower()
    challenge = (
        r.headers.get("cf-mitigated", "").lower() == "challenge"
        or b"just a moment" in head
        or b"challenge-platform" in head
        or b"cf-chl" in head
    )
    if r.status_code in (403, 429) or challenge:
        raise Blocked(f"{url} -> HTTP {r.status_code}{' (Cloudflare challenge)' if challenge else ''}")
    r.raise_for_status()
    return body


def maybe_gunzip(data: bytes) -> bytes:
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def main():
    t0 = time.time()
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-ZA,en;q=0.9"})

    total_urls = 0
    files_done = 0
    bytes_compressed = 0
    bytes_xml = 0
    plid_seen_in = None
    found = {}  # url -> row
    stopped = None

    try:
        idx = maybe_gunzip(fetch(s, INDEX_URL))
        sitemaps = [m.decode().strip() for m in LOC.findall(idx)]
        nonbook = [u for u in sitemaps if "sitemap_nonbook_" in u]
        print(f"index: {len(sitemaps)} sitemaps, {len(nonbook)} nonbook", flush=True)

        for sm in nonbook:
            time.sleep(DELAY)
            raw = fetch(s, sm)
            xml = maybe_gunzip(raw)
            bytes_compressed += len(raw)
            bytes_xml += len(xml)
            name = sm.rsplit("/", 1)[-1]
            blocks = URL_BLOCK.findall(xml) or [b"<loc>" + l + b"</loc>" for l in LOC.findall(xml)]
            n = 0
            for b in blocks:
                lm = LOC.search(b)
                if not lm:
                    continue
                url = lm.group(1).decode("utf-8", "replace").strip()
                n += 1
                if plid_seen_in is None and CHECK_PLID.lower() in url.lower():
                    plid_seen_in = name
                if is_match(url) and url not in found:
                    lmod = LASTMOD.search(b)
                    plid = PLID_RE.search(url)
                    found[url] = {
                        "url": url,
                        "plid": plid.group(0).upper() if plid else "",
                        "sitemap": name,
                        "lastmod": lmod.group(1).decode().strip() if lmod else "",
                    }
            total_urls += n
            files_done += 1
            print(f"{name}: {n} urls, {len(raw)/1e6:.2f} MB gz, {len(xml)/1e6:.2f} MB xml, "
                  f"matches so far {len(found)}", flush=True)
    except Blocked as e:
        stopped = f"BLOCKED: {e}"
    except Exception as e:  # network error etc.
        stopped = f"ERROR: {type(e).__name__}: {e}"

    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["url", "plid", "sitemap", "lastmod"])
        w.writeheader()
        for row in sorted(found.values(), key=lambda r: r["url"]):
            w.writerow(row)

    el = time.time() - t0
    print("\n==== SUMMARY ====")
    if stopped:
        print(stopped)
    print(f"nonbook files scanned: {files_done}")
    print(f"total URLs scanned: {total_urls}")
    print(f"downloaded: {bytes_compressed/1e6:.1f} MB compressed, {bytes_xml/1e6:.1f} MB uncompressed")
    print(f"runtime: {el:.0f}s ({el/60:.1f} min)")
    print(f"{CHECK_PLID} present: {'YES in ' + plid_seen_in if plid_seen_in else 'NO'}")
    print(f"matches: {len(found)} -> {OUT}")
    for r in sorted(found.values(), key=lambda r: r["url"]):
        print(f"  {r['plid']}\t{r['lastmod']}\t{r['sitemap']}\t{r['url']}")
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
