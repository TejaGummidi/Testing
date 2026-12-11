# Teja Testing
"""
Flow Student (flowstudent.co.uk) - availability scraper.  Python.

SOURCE  : WordPress site. Property list from /sitemap_index.xml -> property-sitemap -> /property/<slug>/.
          Each property page links to /room/<room>-<property>/ pages. A room page embeds the whole tariff
          table in `data-booking-config="{...}"` (RoomTypeID, RoomLocationID, soldout, terms -> contractLengths
          -> payment_options). No API / session / StarRez call is needed.

OUTPUT  : JSON list (same shape as the other Python scrapers) -> flowstudent.json
          start_date, end_date, availability, price, inventory_id, room_name, source_id, tenancy_id,
          deposit, duration, duration_type, property_name, property_location, message

RULES
  * One tenancy per payment option of each contract length: "Pay in full" and "Pay in instalments".
    A tariff with a single option gives just that one. message = the option label.
  * price       : weekly rent, rounded UP.            duration: stated weeks ("51 Weeks" -> "51"), duration_type "weekly".
  * start_date  : tariff move-in date; if already past -> upcoming Monday (today if today is Monday).
                  end_date : tariff move-out date, never changed.
  * availability: room-level `soldout` flag from the room page.
  * Rooms with no booking widget (sold out, no dates published) are skipped.
  * inventory_id = RoomLocationID | source_id = RoomLocationID_RoomTypeID
    tenancy_id   = L{RoomLocationID}R{RoomTypeID}T{TermID}  (+ "I" for instalments)
  * deposit     : per property from DEPOSITS; no deposit -> empty string.
"""
import html as htmllib
import json
import re
import time
from datetime import date, datetime, timedelta

import requests

BASE = "https://flowstudent.co.uk"
SITEMAP_INDEX = BASE + "/sitemap_index.xml"
OUT_JSON = "flowstudent.json"
PROPERTY_FILTER = ""            # slug substring, e.g. "corporation-village"; "" = all properties
DELAY = 0.15                    # seconds between requests
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Security deposit (GBP). Keys are matched on the slug / name with non-alphanumerics removed.
# Not listed (Arkwright House, Archways, Westhill Hall, Foundry Court) = no deposit -> "".
DEPOSITS = [
    ("haighcourt", 99), ("marketway", 100), ("corporationvillage", 100), ("truroworks", 50),
    ("clannyhouse", 150), ("burgeshouse", 100), ("unitysquare", 99), ("clarendonstreet", 99),
    ("pillarbox", 100), ("trinitystudentvillage", 99), ("parkvillage", 150),
    ("parhamstudentvillage", 99), ("themoor", 100),
]
KNOWN_CITIES = sorted(["Coventry", "Liverpool", "Canterbury", "Sheffield", "Bradford", "Preston",
                       "Nottingham", "Sunderland"], key=len, reverse=True)

ROOM_URL_RE = re.compile(r"https://(?:www\.)?flowstudent\.co\.uk/room/[a-z0-9-]+/")
H1_RE = re.compile(r"<h1[^>]*>\s*([\s\S]*?)\s*</h1>", re.I)
BOOKING_RE = re.compile(r'data-booking-config="([\s\S]*?)"')
WEEKS_RE = re.compile(r"(\d+)\s*Weeks?", re.I)
DATE_RE = re.compile(r"(\d{1,2} [A-Za-z]{3,9} \d{4})")
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}

HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}


def _get_requests(url):
    r = requests.get(url, headers=HEADERS, timeout=30)          # fresh connection each time
    return r.status_code, r.text


def _get_urllib(url):
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


def _get_curl_cffi(url):
    # Browser-like TLS fingerprint. Colab: !pip install curl_cffi
    from curl_cffi import requests as cr
    r = cr.get(url, headers=HEADERS, timeout=30, impersonate="chrome")
    return r.status_code, r.text


def _get_requests_min(url):
    # Same minimal request that curl sends (UA only) - the site accepts it but drops full browser-style headers
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    return r.status_code, r.text


def _get_curl(url):
    # System curl (present on macOS / Linux). The site accepts curl's connection, which Python's TLS stack is refused on.
    import subprocess
    out = subprocess.run(["curl", "-sS", "-L", "--max-time", "30", "-A", "Mozilla/5.0",
                          "-w", "\n%{http_code}", url], capture_output=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode("utf-8", "replace").strip() or f"curl exit {out.returncode}")
    body, _, code = out.stdout.decode("utf-8", "replace").rpartition("\n")
    return int(code), body


GETTERS = [_get_curl, _get_requests_min, _get_requests, _get_curl_cffi, _get_urllib]


def fetch(url, tries=2):
    """Try each HTTP client in turn (some WAFs drop python-requests' TLS/headers but allow a browser-like one)."""
    errors = []
    for t in range(tries):
        for getter in GETTERS:
            try:
                code, text = getter(url)
                if code == 200:
                    time.sleep(DELAY)
                    return text
                errors.append(f"HTTP {code} ({getter.__name__})")
            except ImportError:
                continue
            except FileNotFoundError:
                continue
            except Exception as e:
                errors.append(f"{e} ({getter.__name__})")
        time.sleep(2 * (t + 1))
    raise RuntimeError(f"{url} failed. Errors: " + " || ".join(dict.fromkeys(errors)))


def clean(s):
    return re.sub(r"\s+", " ", htmllib.unescape(s or "")).strip()


def h1_text(page):
    m = H1_RE.search(page)
    return clean(re.sub(r"<[^>]+>", " ", m.group(1))) if m else ""


def ceil_price(v):
    """99.75 -> 100 (2-dp rounding first avoids float noise such as 130.0000001 -> 131)."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    n = round(n * 100) / 100
    return int(n) if n == int(n) else int(n) + 1


def parse_dmy_text(s):
    m = re.match(r"^(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})$", (s or "").strip())
    if not m or m.group(2)[:3].lower() not in MONTHS:
        return None
    return date(int(m.group(3)), MONTHS[m.group(2)[:3].lower()], int(m.group(1)))


def fmt(d):
    return d.strftime("%d/%m/%Y") if d else ""


def upcoming_monday(today):
    return today + timedelta(days=0 if today.weekday() == 0 else (7 - today.weekday()))


def deposit_for(slug, name):
    keys = [re.sub(r"[^a-z0-9]", "", slug.lower()), re.sub(r"[^a-z0-9]", "", name.lower())]
    for key, amount in DEPOSITS:
        if any(key in k for k in keys):
            return amount
    return ""


def get_property_urls():
    index = fetch(SITEMAP_INDEX)
    prop_sitemap = next((u for u in re.findall(r"<loc>([^<]+)</loc>", index) if "property-sitemap" in u), None)
    if not prop_sitemap:
        return []
    urls = []
    for u in re.findall(r"<loc>([^<]+)</loc>", fetch(prop_sitemap)):
        if "/property/" in u and u not in urls:
            urls.append(u)
    if PROPERTY_FILTER:
        urls = [u for u in urls if PROPERTY_FILTER.lower() in u.lower()]
    return urls


def parse_property(url):
    page = fetch(url)
    slug = url.rstrip("/").split("/")[-1]
    h1 = h1_text(page)
    if "," in h1:
        name, city = h1.rsplit(",", 1)
        name = name.strip()
        city = re.sub(r"\s+Student Accommodation$", "", city.strip(), flags=re.I).strip()
    else:                                    # e.g. "Clarendon Street Nottingham Student Accommodation"
        name, city = h1 or slug.replace("-", " ").title(), ""
        for c in KNOWN_CITIES:
            if re.search(rf"\b{re.escape(c)}\b", name, re.I):
                city = c
                name = re.sub(r"\s+", " ", re.sub(rf"\s*\b{re.escape(c)}\b\s*", " ", name, count=1, flags=re.I)).strip()
                break
    room_urls = sorted(set(ROOM_URL_RE.findall(page)))
    return {"slug": slug, "name": name, "city": city}, room_urls


def parse_room(url):
    page = fetch(url)
    room_name = h1_text(page)
    m = BOOKING_RE.search(page)
    cfg = None
    if m:
        try:
            cfg = json.loads(htmllib.unescape(m.group(1)))
        except ValueError:
            cfg = None
    return room_name, cfg


def payment_options(options):
    """-> [{label, suffix, price}]; instalments get suffix 'I'. Unreadable prices / duplicate labels skipped."""
    out, seen = [], set()
    for opt in options or []:
        raw = clean(opt.get("label"))
        m = re.search(r"([\d,.]+)", opt.get("value") or "")
        price = ceil_price(m.group(1).replace(",", "")) if m else None
        if price is None or raw.lower() in seen:
            continue
        seen.add(raw.lower())
        low = raw.lower()
        if "full" in low:
            out.append({"label": "Pay in full", "suffix": "", "price": price})
        elif "instal" in low:
            out.append({"label": "Pay in instalments", "suffix": "I", "price": price})
        else:
            out.append({"label": raw, "suffix": "O" + re.sub(r"[^a-zA-Z0-9]", "", raw), "price": price})
    return out


def build_rows(prop, room_name, cfg, today):
    rows = []
    loc, rtype = str(cfg.get("RoomLocationID") or ""), str(cfg.get("RoomTypeID") or "")
    available = not cfg.get("soldout")
    deposit = deposit_for(prop["slug"], prop["name"])
    for term in cfg.get("terms") or []:
        for cl in term.get("contractLengths") or []:
            label = cl.get("label") or ""
            dates = DATE_RE.findall(label)
            start = parse_dmy_text(dates[0]) if len(dates) >= 1 else None
            end = parse_dmy_text(dates[1]) if len(dates) >= 2 else None
            wm = WEEKS_RE.search(label)
            weeks = wm.group(1) if wm else ""
            if start and start < today:
                start = upcoming_monday(today)
            base_id = f"L{loc}R{rtype}T{cl.get('value')}"
            for opt in payment_options(cl.get("payment_options")) or [{"label": "", "suffix": "", "price": ""}]:
                rows.append({
                    "inventory_id": loc,
                    "source_id": f"{loc}_{rtype}",
                    "room_name": room_name,
                    "property_name": prop["name"],
                    "property_location": prop["city"],
                    "start_date": fmt(start),
                    "end_date": fmt(end),
                    "duration": weeks,
                    "duration_type": "weekly",
                    "price": opt["price"],
                    "deposit": deposit,
                    "availability": "available" if available else "not_available",
                    "tenancy_id": re.sub(r"[^a-zA-Z0-9]", "", base_id + opt["suffix"]),
                    "message": opt["label"],
                })
    return rows


def main():
    today = date.today()
    urls = get_property_urls()
    print(f"{len(urls)} properties; today = {fmt(today)}")
    rows, seen = [], set()
    for i, purl in enumerate(urls, 1):
        try:
            prop, room_urls = parse_property(purl)
        except Exception as e:
            print(f"[{i}/{len(urls)}] ERROR {purl}: {e}")
            continue
        n = avail = 0
        for rurl in room_urls:
            try:
                room_name, cfg = parse_room(rurl)
            except Exception as e:
                print(f"    ! room {rurl} failed: {e}")
                continue
            if not cfg:
                print(f"    - skipped (no booking widget / no dates): {rurl}")
                continue
            for r in build_rows(prop, room_name, cfg, today):
                if r["tenancy_id"] in seen:
                    continue
                seen.add(r["tenancy_id"])
                rows.append(r)
                n += 1
                avail += r["availability"] == "available"
        print(f"[{i}/{len(urls)}] {prop['name']} | {prop['city']}  rooms={len(room_urls)} rows={n} avail={avail}")
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
    print(f"Wrote {len(rows)} rows -> {OUT_JSON}")


if __name__ == "__main__":
    main()
