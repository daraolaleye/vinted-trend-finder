#!/usr/bin/env python3
"""
Vinted Trend Finder - spot shoes and clothes that are hot on Vinted right now.

How "trending" is measured
--------------------------
* Heat      = favourites per hour since the item was listed. A pair of shoes
              that got 30 likes in 2 hours is hotter than one with 40 likes
              after 3 weeks. Vinted no longer says when an item was listed, so
              from the second run on the age is estimated from the item's id.
              On the very first run heat is favourites, weighted towards the
              newest listings.
* Momentum  = favourites gained since your previous run (needs 2+ runs; the
              script keeps history in vinted_history.sqlite).
* Deals     = hot items priced below the median price for that brand
              (possible buy-to-resell candidates).

It also groups results by brand and by common title phrases ("air max",
"samba og", "990v6"...) so you can see which models are moving.

Usage
-----
    pip install requests
    python vinted_trends.py                       # default shoe + clothing searches
    python vinted_trends.py -q "nike air max" -q "carhartt jacket"
    python vinted_trends.py --domain fr --pages 3 --max-price 60

Outputs (in ./output): report.html (open in a browser), items.csv, brands.csv

Note: Vinted has no official public API. This uses the same JSON endpoints the
website uses, at a slow, polite rate, for personal research. Respect Vinted's
terms of use and don't hammer their servers.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import os
import random
import re
import sqlite3
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict, field

DEFAULT_QUERIES = {
    "shoes": [
        "nike air max", "nike dunk", "air force 1", "jordan 1", "jordan 4",
        "adidas samba", "adidas gazelle", "new balance 550", "new balance 9060",
        "asics gel", "salomon xt-6", "dr martens", "ugg", "converse",
    ],
    "clothing": [
        "carhartt", "stone island", "ralph lauren", "the north face",
        "arcteryx", "stussy", "nike tech fleece", "levis 501", "patagonia",
        "corteiz", "trapstar", "moncler", "vintage football shirt",
    ],
}

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

STOPWORDS = set("""
a an and the for of in on with to new nwt bnwt bnib brand size sz uk eu us mens
womens men women man woman kids boys girls unisex vintage used good condition
very great excellent rare authentic original genuine retro y2k pair shoes shoe
trainers sneakers top tee t shirt black white grey gray blue red green navy pink
brown beige cream small medium large xl xxl xs s m l og
""".split())


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
@dataclass
class Item:
    id: int
    title: str
    brand: str
    size: str
    price: float
    currency: str
    favourites: int
    views: int
    listed_ts: int | None
    url: str
    photo: str
    query: str
    group: str
    status: str = ""
    age_hours: float | None = None
    freshness: float | None = None   # 0-1 within its search, 1 = newest listing
    momentum_per_hour: float | None = None
    heat: float = 0.0            # favourites per hour
    momentum: int | None = None  # favourites gained since last run
    brand_median: float | None = None
    discount_pct: float | None = None
    score: float = 0.0
    tags: list = field(default_factory=list)


def _money(v) -> tuple[float, str]:
    """Vinted has returned price as a string, a number or {'amount','currency_code'}."""
    if isinstance(v, dict):
        return float(v.get("amount") or 0), v.get("currency_code", "")
    try:
        return float(v), ""
    except (TypeError, ValueError):
        return 0.0, ""


def parse_item(raw: dict, query: str, group: str, base_url: str) -> Item:
    price, cur = _money(raw.get("price"))
    cur = cur or raw.get("currency", "")
    photo = raw.get("photo") or (raw.get("photos") or [{}])[0] or {}
    ts = (photo.get("high_resolution") or {}).get("timestamp")  # Vinted stopped sending this in Sept 2026
    url = raw.get("url") or raw.get("path") or f"/items/{raw.get('id')}"
    if url.startswith("/"):
        url = base_url + url
    # Since Sept 2026 brand/size can come in a display block instead of their own fields:
    # first_line = brand (only if it differs from the title), second_line = "size · condition".
    box = raw.get("item_box") or {}
    brand = raw.get("brand_title") or box.get("first_line") or "Unknown"
    size = raw.get("size_title") or ""
    if not size and box.get("second_line"):
        size = str(box["second_line"]).split("·")[0].strip()
    return Item(
        id=int(raw["id"]),
        title=(raw.get("title") or "").strip(),
        brand=str(brand).strip() or "Unknown",
        size=size,
        price=price,
        currency=cur,
        favourites=int(raw.get("favourite_count") or 0),
        views=int(raw.get("view_count") or 0),
        listed_ts=int(ts) if ts else None,
        url=url,
        photo=photo.get("url") or "",
        query=query,
        group=group,
        status=raw.get("status") or "",
    )


# --------------------------------------------------------------------------- #
# Vinted client
# --------------------------------------------------------------------------- #
class VintedClient:
    """Talks to the endpoints the Vinted website itself uses.

    Since September 2026 search lives at https://api.vinted.<country>/svc-catalogue/items.
    It needs the anonymous session that the normal www page hands out: the
    access_token_web cookie plus the X-Anon-Id response header.
    """

    def __init__(self, domain: str = "co.uk", delay: float = 2.0):
        import requests  # imported here so the analysis code can be tested without it
        self.base = f"https://www.vinted.{domain}"
        self.api = f"https://api.vinted.{domain}"
        self.delay = delay
        self.per_page = 96
        self.use_bearer = False
        self.anon_id = None
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-GB,en;q=0.9",
        })
        self._refresh_session()

    def _refresh_session(self):
        self.s.cookies.clear()
        r = self.s.get(self.base + "/", timeout=20, headers={
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        r.raise_for_status()
        self.anon_id = (r.headers.get("X-Anon-Id") or "").strip() or \
            self.s.cookies.get("anon_id") or None
        if not self.s.cookies.get("access_token_web"):
            print("  ! Vinted didn't hand out a session cookie; requests may fail.",
                  file=sys.stderr)

    def _headers(self) -> dict:
        h = {
            "Accept": "application/json, text/plain, */*",
            "Origin": self.base,
            "Referer": self.base + "/",
            "Locale": "en-GB",
            "Platform": "web",
            "X-Next-App": "marketplace-web",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }
        # Send the session cookies explicitly: they may be scoped to www only.
        cookies = "; ".join(f"{c.name}={c.value}" for c in self.s.cookies)
        if cookies:
            h["Cookie"] = cookies
        if self.anon_id:
            h["X-Anon-Id"] = self.anon_id
        token = self.s.cookies.get("access_token_web")
        if self.use_bearer and token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def search(self, query: str, page: int = 1, order: str = "newest_first",
               price_to: float | None = None) -> list[dict]:
        auth_failures = 0
        for attempt in range(6):
            params = {"search_text": query, "page": page, "per_page": self.per_page,
                      "order": order}
            if price_to:  # blank price filters are rejected, so only send when set
                params["price_to"] = price_to
            time.sleep(self.delay + random.uniform(0, self.delay / 2))
            r = self.s.get(f"{self.api}/svc-catalogue/items", params=params,
                           headers=self._headers(), timeout=20)
            if r.status_code in (401, 403):
                auth_failures += 1
                # 1st: new session. 2nd: also send the token as a Bearer header.
                if auth_failures == 2:
                    self.use_bearer = True
                if auth_failures > 3:
                    break
                self._refresh_session()
                continue
            if r.status_code == 400 and self.per_page > 30:
                self.per_page = 30  # fall back to a page size known to work
                continue
            if r.status_code == 429 or r.status_code >= 500:
                wait = 10 * (attempt + 1)
                print(f"  ! HTTP {r.status_code}, waiting {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"  ! HTTP {r.status_code} for '{query}': {r.text[:300]}",
                      file=sys.stderr)
                return []
            data = r.json()
            items = data.get("items")
            if items is None:
                print(f"  ! unexpected reply for '{query}', keys: {list(data)[:10]}",
                      file=sys.stderr)
                return []
            return items
        print(f"  ! giving up on '{query}' page {page} (last HTTP {r.status_code}: "
              f"{r.text[:200]})", file=sys.stderr)
        return []


# --------------------------------------------------------------------------- #
# History (for momentum between runs)
# --------------------------------------------------------------------------- #
class History:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS snap(
            item_id INTEGER, ts INTEGER, favourites INTEGER, price REAL,
            PRIMARY KEY(item_id, ts))""")
        self.db.execute("CREATE TABLE IF NOT EXISTS runs(ts INTEGER PRIMARY KEY, max_id INTEGER)")

    def ids_per_hour(self, now: float, max_id: int):
        """Vinted item ids go up steadily, and newest-first searches always include
        listings from the last few minutes. Comparing the highest id seen on
        different runs tells us how many ids Vinted hands out per hour, which lets us
        estimate how old any listing is from its id (the API no longer says)."""
        row = self.db.execute("SELECT ts, max_id FROM runs ORDER BY ts LIMIT 1").fetchone()
        if not row:
            return None
        hours = (now - row[0]) / 3600
        if hours < 0.5 or max_id <= row[1]:
            return None
        return (max_id - row[1]) / hours

    def save_run(self, ts: int, max_id: int):
        self.db.execute("INSERT OR REPLACE INTO runs VALUES(?,?)", (ts, max_id))
        self.db.commit()

    def previous(self, item_id: int):
        """(favourites, unix time) from the last run that saw this item, or None."""
        return self.db.execute(
            "SELECT favourites, ts FROM snap WHERE item_id=? ORDER BY ts DESC LIMIT 1",
            (item_id,)).fetchone()

    def save(self, items: list[Item], ts: int):
        self.db.executemany("INSERT OR REPLACE INTO snap VALUES(?,?,?,?)",
                            [(i.id, ts, i.favourites, i.price) for i in items])
        self.db.commit()


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #
def analyse(items: list[Item], now: float, history: History | None = None) -> None:
    """Fill in heat, momentum, brand medians, discount and a combined score."""
    by_brand = defaultdict(list)
    for it in items:
        if it.price > 0:
            by_brand[it.brand.lower()].append(it.price)
    medians = {b: statistics.median(p) for b, p in by_brand.items() if len(p) >= 5}

    # Freshness: rank inside each search by id (higher id = listed more recently).
    by_query = defaultdict(list)
    for it in items:
        by_query[it.query].append(it)
    for group in by_query.values():
        group.sort(key=lambda i: i.id)
        n = len(group)
        for rank, it in enumerate(group):
            it.freshness = rank / (n - 1) if n > 1 else 1.0

    max_id = max(it.id for it in items) if items else 0
    rate = history.ids_per_hour(now, max_id) if history is not None else None

    for it in items:
        if it.listed_ts:
            it.age_hours = max((now - it.listed_ts) / 3600, 0.5)
        elif rate:
            it.age_hours = max((max_id - it.id) / rate, 0.5)
        if it.age_hours:
            it.heat = it.favourites / it.age_hours
        else:
            # First run and no timestamps: favourites, weighted towards newer listings.
            it.heat = it.favourites * (0.5 + it.freshness) / 24

        if history is not None:
            prev = history.previous(it.id)
            if prev is not None:
                it.momentum = it.favourites - prev[0]
                hours = (now - prev[1]) / 3600
                if hours >= 0.25:
                    it.momentum_per_hour = it.momentum / hours

        med = medians.get(it.brand.lower())
        if med and it.price > 0:
            it.brand_median = round(med, 2)
            it.discount_pct = round((med - it.price) / med * 100, 1)

        # Combined score: heat matters most, momentum boosts, underpricing boosts.
        score = it.heat * 10
        if it.momentum_per_hour and it.momentum_per_hour > 0:
            score += it.momentum_per_hour * 20
        elif it.momentum and it.momentum > 0:
            score += it.momentum * 2
        if it.discount_pct and it.discount_pct > 0:
            score *= 1 + min(it.discount_pct, 60) / 100
        it.score = round(score, 2)

        if it.age_hours and it.heat >= 2:
            it.tags.append("HOT")
        elif not it.age_hours and it.favourites >= 15 and it.freshness >= 0.5:
            it.tags.append("HOT")
        if it.momentum and it.momentum >= 5:
            it.tags.append("RISING")
        if it.discount_pct and it.discount_pct >= 30 and it.favourites >= 5:
            it.tags.append("DEAL")


def brand_table(items: list[Item]) -> list[dict]:
    agg = defaultdict(lambda: {"count": 0, "favs": 0, "heat": 0.0, "prices": []})
    for it in items:
        a = agg[it.brand]
        a["count"] += 1
        a["favs"] += it.favourites
        a["heat"] += it.heat
        if it.price > 0:
            a["prices"].append(it.price)
    rows = []
    for brand, a in agg.items():
        if a["count"] < 3:
            continue
        rows.append({
            "brand": brand,
            "listings": a["count"],
            "total_favourites": a["favs"],
            "avg_heat": round(a["heat"] / a["count"], 3),
            "median_price": round(statistics.median(a["prices"]), 2) if a["prices"] else "",
            "low_price": min(a["prices"]) if a["prices"] else "",
            "high_price": max(a["prices"]) if a["prices"] else "",
        })
    rows.sort(key=lambda r: r["avg_heat"], reverse=True)
    return rows


def _tokens(title: str) -> list[str]:
    words = re.findall(r"[a-z0-9][a-z0-9\-']*", title.lower())
    return [w for w in words if w not in STOPWORDS and not re.fullmatch(r"\d{1,2}(\.5)?", w)]


def hot_phrases(items: list[Item], top_n: int = 25) -> list[tuple[str, int, float]]:
    """Common 1-2 word phrases in titles, weighted by heat. Shows which models are moving."""
    weight: Counter = Counter()
    count: Counter = Counter()
    for it in items:
        toks = _tokens(it.title)
        grams = set(toks) | {f"{a} {b}" for a, b in zip(toks, toks[1:])}
        for g in grams:
            weight[g] += it.heat
            count[g] += 1
    out = [(g, count[g], round(weight[g], 2)) for g in weight if count[g] >= 3]
    # prefer 2-word phrases when they're nearly as strong as their single words
    out.sort(key=lambda x: x[2] * (1.3 if " " in x[0] else 1), reverse=True)
    return out[:top_n]


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def write_csv(path: str, rows: list[dict]):
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def write_html(path: str, items: list[Item], brands: list[dict], phrases, title: str):
    e = html.escape
    def card(it: Item) -> str:
        tags = "".join(f'<span class="tag {t.lower()}">{t}</span>' for t in it.tags)
        disc = (f'<div class="muted">brand median {it.brand_median:.2f} '
                f'({it.discount_pct:+.0f}% vs median)</div>' if it.brand_median else "")
        mom = f" · +{it.momentum} since last run" if it.momentum else ""
        age = (f"{it.age_hours:.0f}h old" if it.age_hours
               else f"newer than {it.freshness * 100:.0f}% of results")
        return f"""<a class="card" href="{e(it.url)}" target="_blank" rel="noopener">
  <img loading="lazy" src="{e(it.photo)}" alt="">
  <div class="body">
    <div class="tags">{tags}</div>
    <div class="t">{e(it.title)}</div>
    <div class="muted">{e(it.brand)} · {e(it.size)}</div>
    <div class="p">{it.price:.2f} {e(it.currency)}</div>
    <div class="muted">♥ {it.favourites} · heat {it.heat:.2f} · {age}{mom}</div>
    {disc}
  </div></a>"""

    def section(name, lst):
        return f"<h2>{e(name)}</h2><div class='grid'>{''.join(card(i) for i in lst)}</div>" if lst else ""

    shoes = [i for i in items if i.group == "shoes"][:40]
    clothes = [i for i in items if i.group == "clothing"][:40]
    other = [i for i in items if i.group not in ("shoes", "clothing")][:40]
    deals = [i for i in items if "DEAL" in i.tags][:24]

    brand_rows = "".join(
        f"<tr><td>{e(b['brand'])}</td><td>{b['listings']}</td><td>{b['total_favourites']}</td>"
        f"<td>{b['avg_heat']}</td><td>{b['median_price']}</td><td>{b['low_price']}–{b['high_price']}</td></tr>"
        for b in brands[:30])
    phrase_rows = "".join(f"<tr><td>{e(p)}</td><td>{c}</td><td>{w}</td></tr>" for p, c, w in phrases)

    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title>
<style>
body{{font-family:system-ui,sans-serif;margin:0;padding:24px;background:#f6f6f4;color:#1b1b1b}}
h1{{margin:0 0 4px}} h2{{margin:32px 0 12px}} .muted{{color:#666;font-size:13px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:14px}}
.card{{background:#fff;border-radius:10px;overflow:hidden;text-decoration:none;color:inherit;
box-shadow:0 1px 3px rgba(0,0,0,.08)}} .card:hover{{box-shadow:0 3px 10px rgba(0,0,0,.15)}}
.card img{{width:100%;aspect-ratio:3/4;object-fit:cover;background:#ddd}}
.body{{padding:10px}} .t{{font-weight:600;font-size:14px;margin:4px 0}} .p{{font-size:18px;font-weight:700;margin:4px 0}}
.tag{{display:inline-block;font-size:11px;font-weight:700;padding:2px 6px;border-radius:4px;margin-right:4px;color:#fff}}
.hot{{background:#d9480f}} .rising{{background:#2b8a3e}} .deal{{background:#1864ab}}
.tables{{display:flex;gap:32px;flex-wrap:wrap}}
table{{border-collapse:collapse;background:#fff;font-size:14px}} td,th{{padding:6px 10px;border-bottom:1px solid #eee;text-align:left}}
</style></head><body>
<h1>{e(title)}</h1>
<div class="muted">Generated {time.strftime('%Y-%m-%d %H:%M')} · {len(items)} listings analysed ·
HOT = 2+ favourites/hour (on the first run: 15+ favourites on a recent listing) · RISING = 5+ new favourites since last run · DEAL = 30%+ under brand median with 5+ favourites</div>
{section("Possible deals (hot and underpriced)", deals)}
{section("Trending shoes", shoes)}
{section("Trending clothing", clothes)}
{section("Trending (your searches)", other)}
<div class="tables">
<div><h2>Brands by heat</h2><table><tr><th>Brand</th><th>Listings</th><th>♥ total</th><th>Avg ♥/hr</th><th>Median</th><th>Range</th></tr>{brand_rows}</table></div>
<div><h2>Hot words in titles</h2><table><tr><th>Phrase</th><th>Listings</th><th>Heat</th></tr>{phrase_rows}</table></div>
</div></body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)


def print_summary(items: list[Item], brands: list[dict], phrases, n: int = 15):
    print(f"\nTop {n} trending listings")
    print("-" * 100)
    for it in items[:n]:
        tags = ",".join(it.tags)
        print(f"{it.score:7.1f}  {it.price:7.2f} {it.currency:3}  ♥{it.favourites:<4} "
              f"{it.heat:5.2f}    {it.brand[:16]:16}  {it.title[:38]:38} {tags}")
    print("\nTop brands by heat:", ", ".join(b["brand"] for b in brands[:10]))
    print("Hot phrases:       ", ", ".join(p for p, _, _ in phrases[:12]))


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def collect(client, queries: dict[str, list[str]], pages: int, max_price) -> list[Item]:
    seen: dict[int, Item] = {}
    for group, qs in queries.items():
        for q in qs:
            print(f"Searching [{group}] {q!r}")
            for page in range(1, pages + 1):
                raws = client.search(q, page=page, price_to=max_price)
                for raw in raws:
                    try:
                        it = parse_item(raw, q, group, client.base)
                    except (KeyError, ValueError):
                        continue
                    if it.status.lower() in ("sold", "reserved"):
                        continue
                    seen.setdefault(it.id, it)
                if len(raws) < getattr(client, "per_page", 96):
                    break
    return list(seen.values())


def main(argv=None):
    ap = argparse.ArgumentParser(description="Find trending shoes & clothing on Vinted.")
    ap.add_argument("-q", "--query", action="append",
                    help="Search term (repeatable). Replaces the default list.")
    ap.add_argument("--only", choices=["shoes", "clothing"],
                    help="Only run the default shoe or clothing searches.")
    ap.add_argument("--domain", default="co.uk",
                    help="Vinted country domain: co.uk, fr, de, it, es, nl, be, pl, com ... (default co.uk)")
    ap.add_argument("--pages", type=int, default=2, help="Pages per search, 96 items each (default 2)")
    ap.add_argument("--max-price", type=float, help="Ignore items above this price")
    ap.add_argument("--delay", type=float, default=2.0, help="Seconds between requests (default 2)")
    ap.add_argument("--out", default="output", help="Output folder (default ./output)")
    ap.add_argument("--history", default="vinted_history.sqlite",
                    help="History DB for momentum between runs")
    args = ap.parse_args(argv)

    if args.query:
        queries = {"search": args.query}
    elif args.only:
        queries = {args.only: DEFAULT_QUERIES[args.only]}
    else:
        queries = DEFAULT_QUERIES

    client = VintedClient(args.domain, args.delay)
    items = collect(client, queries, args.pages, args.max_price)
    if not items:
        print("No items found. Vinted may have blocked the request - try again later "
              "or with a larger --delay.", file=sys.stderr)
        return 1

    now = time.time()
    hist = History(args.history)
    analyse(items, now, hist)
    hist.save(items, int(now))
    hist.save_run(int(now), max(i.id for i in items))
    items.sort(key=lambda i: i.score, reverse=True)

    brands = brand_table(items)
    phrases = hot_phrases(items)

    os.makedirs(args.out, exist_ok=True)
    item_rows = []
    for it in items:
        d = asdict(it)
        d["tags"] = " ".join(it.tags)
        d["heat"] = round(it.heat, 3)
        d["age_hours"] = round(it.age_hours, 1) if it.age_hours else ""
        item_rows.append(d)
    write_csv(os.path.join(args.out, "items.csv"), item_rows)
    write_csv(os.path.join(args.out, "brands.csv"), brands)
    write_html(os.path.join(args.out, "report.html"), items, brands, phrases,
               f"Vinted trends ({args.domain})")
    print_summary(items, brands, phrases)
    print(f"\nSaved: {args.out}/report.html, items.csv, brands.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
