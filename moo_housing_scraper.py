"""
# Moo Housing scraper - updated by Teja (practice change)
Moo Housing (moohousing.com) - availability scraper.  Python.   Output: Amber standard 13-column scraper CSV.

SOURCE  : Next.js site. Property list from /sitemap.xml -> /properties/<slug>. The room data (units, rooms, price,
          availableDate) is embedded in each page's `self.__next_f.push([1,"..."])` payload, so there is one request
          per property and no API / login.

OUTPUT  : moo_housing_scraper_output.csv  (13 columns)
          start_date, end_date, availability, price, inventory_id, room_name, source_id, tenancy_id, deposit,
          duration, property_name, property_location, message

RULES
  * Per unit (floor plan) the LEAST priced room is used (tie -> earliest date).
  * Greyed-out rooms on the site (far-future, non-Fall dates) are treated as not available: they are left out of
    the least-price choice unless ALL rooms of the unit are grey, then the unit is 'not_available'.
  * start_date : room availableDate; if it is today / past ("Available Now") -> next coming Monday.
  * Two tenancies per unit: 7 and 12 months, same monthly price (rounded UP). end_date = start + N months - 1 day.
  * inventory_id = property slug (upper)         source_id = room name (upper, e.g. 4_BEDROOM_4_BATHROOM_1350_1_2_W_37TH_PL)
    tenancy_id   = source_id + room id + start (YYYYMMDD) + months + price, letters/digits only
  * room_name  = "<x> Bedroom <y> Bathroom (<unit name>)"       message = "Room <id>"
  * deposit    : not published by this PMG -> empty cell.        property_location = city from the address.

USAGE
    python3 moo_housing_scraper.py [-o out.csv] [--date YYYY-MM-DD] [--property slug-part]
"""
import argparse
import calendar
import csv
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests

BASE = "https://www.moohousing.com"
OUT_CSV = "moo_housing_scraper_output.csv"
PROPERTY_FILTER = ""            # slug substring to test one property; "" = all
DURATIONS = [6,8,12]             # months
GREY_AS_SOLD_OUT = True         # site greys out far-future, non-Fall dates -> not_available
WORKERS = 8                     # parallel page requests
DEFAULT_CITY = "Los Angeles"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")

COLUMNS = ["start_date", "end_date", "availability", "price", "inventory_id", "room_name", "source_id",
           "tenancy_id", "deposit", "duration", "property_name", "property_location", "message"]

PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,\s*"((?:[^"\\]|\\.)*)"\]\)')
ROW_RE = re.compile(r"(?:^|\n)([0-9a-f]+):([\[{][^\n]*)")
REF_RE = re.compile(r"^\$[0-9a-f]+$")
SITEMAP_RE = re.compile(r"<loc>https?://(?:www\.)?moohousing\.com/properties/([^</]+)</loc>")


# ------------------------------- fetching -------------------------------
def _get_curl(url):
    out = subprocess.run(["curl", "-sS", "-L", "--max-time", "30", "-A", UA, "-w", "\n%{http_code}", url],
                         capture_output=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode("utf-8", "replace").strip() or f"curl exit {out.returncode}")
    body, _, code = out.stdout.decode("utf-8", "replace").rpartition("\n")
    return int(code), body


def _get_requests(url):
    r = requests.get(url, headers={"User-Agent": UA, "Accept": "text/html,application/xml"}, timeout=30)
    return r.status_code, r.text


def fetch(url, tries=3):
    """Page text, or None if the page is gone (404). Tries system curl, then requests; retries on errors."""
    errors = []
    for t in range(tries):
        for getter in (_get_curl, _get_requests):
            try:
                code, text = getter(url)
                if code == 200:
                    return text
                if code == 404:
                    return None
                errors.append(f"HTTP {code} ({getter.__name__})")
            except FileNotFoundError:
                continue                                  # curl not installed
            except Exception as e:
                errors.append(f"{e} ({getter.__name__})")
        time.sleep(1.5 * (t + 1))
    raise RuntimeError(f"{url} failed. Errors: " + " || ".join(dict.fromkeys(errors)))


# ------------------------------- parsing -------------------------------
def flight_text(html):
    """Rebuild the Next.js flight payload as one string."""
    s = ""
    for m in PUSH_RE.finditer(html):
        try:
            s += json.loads('"' + m.group(1) + '"')
        except ValueError:
            pass                                          # skip bad chunk
    return s


def flight_rows(flight):
    """id -> parsed JSON, for every flight row on its own line ("3e:{...}")."""
    rows = {}
    for m in ROW_RE.finditer(flight):
        try:
            rows[m.group(1)] = json.loads(m.group(2))
        except ValueError:
            pass                                          # not plain JSON
    return rows


def resolve(v, rows):
    if isinstance(v, str) and REF_RE.match(v):
        return rows.get(v[1:])
    return v


def parse_property(html):
    """-> {name, address, units:[{id, name, bedrooms, bathrooms, rooms:[{id, price, date}]}]}"""
    rows = flight_rows(flight_text(html))
    res = {"name": "", "address": "", "units": []}
    for r in rows.values():
        if not isinstance(r, dict):
            continue
        if r.get("fullAddress") and not res["address"]:
            res["address"] = str(r["fullAddress"])
            res["name"] = str(r.get("name") or "")
        if "rooms" in r and "bedrooms" in r:
            rooms = [resolve(x, rows) for x in (resolve(r["rooms"], rows) or [])]
            rooms = [x for x in rooms if isinstance(x, dict) and x.get("price")]
            res["units"].append({
                "id": str(r.get("id") or ""), "name": str(r.get("name") or "").strip(),
                "bedrooms": r.get("bedrooms"), "bathrooms": r.get("bathrooms"),
                "rooms": [{"id": str(x.get("id")), "price": ceil(x["price"]), "date": x.get("availableDate") or ""}
                          for x in rooms],
            })
    if not res["name"]:
        h = re.search(r"<h1[^>]*>([^<]+)</h1>", html)
        if h:
            res["name"] = h.group(1).strip()
    return res


# ------------------------------- helpers -------------------------------
def ceil(v):
    n = round(float(v) * 100) / 100                      # 2-dp first avoids float noise
    return int(n) if n == int(n) else int(n) + 1


def up(s):
    return re.sub(r"^_|_$", "", re.sub(r"[^A-Z0-9]+", "_", str(s).upper()))


def city_of(addr):
    """'1348 W 37th Pl, Los Angeles, CA 90007' -> 'Los Angeles'."""
    parts = [x.strip() for x in str(addr or "").split(",")]
    if len(parts) >= 3:
        return parts[-2]
    return (parts[1] if len(parts) > 1 else "") or DEFAULT_CITY


def iso_to_date(s):
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(s))
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def next_monday(d):
    return d + timedelta(days=7 - d.weekday())           # always AFTER d (a Monday goes to the next Monday)


def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def fmt(d):
    return d.strftime("%d/%m/%Y")


def room_state(iso, today):
    """Same rules as the site's room list: now / near (<=180 days) / fall badge / grey."""
    d = iso_to_date(iso) if iso else None
    if not d:
        return "grey"
    if d <= today:
        return "now"
    if (d - today).days <= 180:
        return "near"
    dy, dm, nm = d.year - today.year, d.month - 1, today.month - 1   # 0-based months like the site's JS
    fall = (nm > 9 and 7 <= dm <= 9) if dy == 1 else (dy == 0 and nm <= 5 and 7 <= dm <= 9)
    return "fall" if fall else "grey"


# ------------------------------- rows -------------------------------
def build_rows(slug, html, today):
    p = parse_property(html)
    out = []
    prop_name = re.sub(r"\s+", " ", p["name"] or slug).strip()
    city = city_of(p["address"])
    inventory_id = up(slug)
    monday = next_monday(today)

    for u in p["units"]:
        if not u["rooms"]:
            continue
        for r in u["rooms"]:
            r["state"] = room_state(r["date"], today)
        bookable = [r for r in u["rooms"] if r["state"] != "grey"] if GREY_AS_SOLD_OUT else u["rooms"]
        pool = bookable or u["rooms"]
        status = "available" if bookable else "not_available"
        room = sorted(pool, key=lambda r: (r["price"], str(r["date"])))[0]      # least priced, tie -> earliest

        d = iso_to_date(room["date"]) if room["date"] else None
        start = monday if (not d or d <= today) else d                          # "Available Now" -> next Monday

        room_name = f"{u['bedrooms']} Bedroom {u['bathrooms']} Bathroom ({re.sub(chr(92) + 's+', ' ', u['name'])})"
        room_label = re.sub(r"^room\s*", "Room ", room["id"], flags=re.I) if re.match(r"room", room["id"], re.I) \
            else "Room " + room["id"]
        source_id = up(room_name)                      # room-name based (site unit ids are not unique)

        for months in DURATIONS:
            end = add_months(start, months) - timedelta(days=1)
            tenancy_id = re.sub(r"[^a-zA-Z0-9]", "", "_".join(
                [source_id, room["id"], start.strftime("%Y%m%d"), str(months), str(room["price"])]))
            out.append({
                "start_date": fmt(start), "end_date": fmt(end), "availability": status, "price": room["price"],
                "inventory_id": inventory_id, "room_name": room_name, "source_id": source_id,
                "tenancy_id": tenancy_id, "deposit": "", "duration": months,
                "property_name": prop_name, "property_location": city, "message": room_label,
            })
    return out


# ------------------------------- main -------------------------------
def get_slugs():
    xml = fetch(BASE + "/sitemap.xml") or ""
    slugs = list(dict.fromkeys(SITEMAP_RE.findall(xml)))
    if PROPERTY_FILTER:
        slugs = [s for s in slugs if PROPERTY_FILTER.lower() in s.lower()]
    return slugs


def fetch_safe(slug):
    try:
        return slug, fetch(f"{BASE}/properties/{slug}"), None
    except Exception as e:
        return slug, None, e


def write_csv(rows, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)


def main():
    global PROPERTY_FILTER
    ap = argparse.ArgumentParser(description="Moo Housing -> Amber scraper")
    ap.add_argument("-o", "--out", default=OUT_CSV)
    ap.add_argument("--date", default=None, help="run date YYYY-MM-DD (default: today)")
    ap.add_argument("--property", default="", help="only slugs containing this text")
    a, _ = ap.parse_known_args()                          # parse_known_args so it also runs in Colab / Jupyter
    if a.property:
        PROPERTY_FILTER = a.property
    today = date.fromisoformat(a.date) if a.date else date.today()

    slugs = get_slugs()
    if not slugs:
        raise SystemExit("No properties found in the sitemap - not writing an empty output.")
    print(f"{len(slugs)} properties; today = {fmt(today)}")

    rows, seen, failed, no_rooms = [], set(), 0, 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for i, (slug, html, err) in enumerate(pool.map(fetch_safe, slugs), 1):
            if err or html is None:
                failed += 1
                print(f"[{i}/{len(slugs)}] FAILED {slug}: {err or 'page not found'}")
                continue
            try:
                built = build_rows(slug, html, today)
            except Exception as e:
                failed += 1
                print(f"[{i}/{len(slugs)}] PARSE ERROR {slug}: {e}")
                continue
            if not built:
                no_rooms += 1
            n = 0
            for r in built:
                if r["tenancy_id"] in seen:
                    continue
                seen.add(r["tenancy_id"])
                rows.append(r)
                n += 1
            print(f"[{i}/{len(slugs)}] {slug} rows={n}")
    if not rows:
        raise SystemExit("No rows built - not writing an empty output.")
    write_csv(rows, a.out)
    print(f"Moo Housing: {len(rows)} tenancies, {no_rooms} properties without rooms, {failed} failed. Wrote {a.out}")


if __name__ == "__main__":
    main()
