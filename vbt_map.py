#!/usr/bin/env python3
"""
Scrape rental listings from vb&t Verhuurmakelaars, Makelaardij Van der Linden, NMG Wonen, ikwilhuren.nu,
mijndak (Regio Amsterdam) and Vesteda, track them in a SQLite database, and show them on a map.

Sources (column "source"): "vbt" (vbtverhuurmakelaars.nl, JSON API),
"vdl" (vanderlinden.nl/woning-huren, one HTML page; ids stored as "vdl-<id>"),
"nmg" (nmgwonen.nl/huur, one HTML page; ids stored as "nmg-<url slug>"),
"ikw" (ikwilhuren.nu, the map's JSON feed of every listing; ids stored as "ikw-<feed id>"),
"ves" (vesteda.com, the search page's JSON API; ids stored as "ves-<unit id>") and
"md" (amsterdam.mijndak.nl, the offer page's OutSystems data action; ids stored as "md-<PublicatieId>";
with the "md" login in the secrets only the listings we may react to, the logged-in "passend aanbod").

Filters:
  Plaats: Amsterdam | Huurprijs: 764 - 2000 | Kamers: 3+ | Type: Appartement (vb&t only;
  Van der Linden does not list the type, its waiting-list projects and senior homes are skipped;
  NMG Wonen: any type, withdrawn listings are skipped; ikwilhuren.nu: any type, only bedrooms are
  listed, so 2+ bedrooms counts as 3+ rooms and rooms is stored as bedrooms + 1; mijndak: any type,
  price is the net rent, parking spaces and senior homes are skipped; Vesteda: any type, bedrooms like
  ikwilhuren.nu, project pages and 65+ homes are skipped)
  + BBOX (lng/lat box, applied locally): listings outside it are stored and shown
    on the map (faded), but left out of the side list and the CSV

Database (listings.db) keeps every listing ever seen:
  first_seen / last_seen  -> what is new, what disappeared
  reacted_at              -> set by the map ("Mark reacted") or automatically by
                             the vbt-reageer userscript after a successful submit

Usage:
  python3 vbt_map.py              # scrape + serve map on http://localhost:8000
  python3 vbt_map.py --port 8080
  python3 vbt_map.py --no-serve   # only scrape (updates listings.db + listings.csv)
  python3 vbt_map.py --telegram-chats  # find the telegram chat_id for the secrets
  python3 vbt_map.py --test-notify     # send a test message via Signal / Telegram
  (on the Pi: ./secrets.sh run --test-notify, so the encrypted secrets are available)

Logins and the bot token are in one secrets file (secrets.example.json; on the Pi an encrypted
systemd credential, edited with ./secrets.sh edit).

No third-party dependencies (stdlib only).
"""
import argparse
import csv
import html
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from http.cookiejar import MozillaCookieJar
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://vbtverhuurmakelaars.nl"
SEARCH_API = BASE + "/api/properties/search"
REACT_URL = "https://vbth.eye-move.nl/Contact/WoningReactie.html?WoningID={}"
VDL_BASE = "https://www.vanderlinden.nl"
VDL_LIST = VDL_BASE + "/woning-huren/"
VDL_SKIP_LABELS = {"Belangstellendenlijst", "Seniorenwoning"}
NMG_LIST = "https://nmgwonen.nl/huur/"
NMG_SKIP_LABELS = {"Ingetrokken"}
NMG_REACT_URL = "https://nmgwonen.mijnklantdossier.nl/Contact/WoningReactie/?WoningID={}"
IKW_BASE = "https://ikwilhuren.nu"
IKW_FEED = IKW_BASE + "/aanbod/feed/projects.json"
MD_BASE = "https://amsterdam.mijndak.nl"
MD_SCREEN = "Overzicht.Woningaanbod"
MD_ACTION = "/screenservices/DAKWP/Overzicht/Woningaanbod/DataActionHaalUitgelogdAanbod"
MD_CSRF = "T6C+9iB49TLra4jEsMeSckDMNhQ="   # OutSystems' fixed token for anonymous users (OutSystems.js)
MD_REGION = "2"                         # SamenwerkingsverbandId of Regio Amsterdam
MD_SKIP_DOELGROEP = {"Senioren"}
VES_BASE = "https://www.vesteda.com"
VES_SEARCH = VES_BASE + "/api/units/search/facet"   # the search page's JSON API (vesteda.apiUrl + /search/facet)
VES_CENTER = (52.3676, 4.9041)                       # search around Amsterdam centre ...
VES_RADIUS = 20                                      # ... in km; the city is filtered locally
# UnitStatus in the site's app.js: 1 ForRent, 2 Rented, 3 RentedWithReservation, 4 Reserved, 5 New
VES_RENTED = {2, 3, 4}
SOURCES = ("vbt", "vdl", "nmg", "ikw", "md", "ves")
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "listings.db")
OUT_CSV = os.path.join(HERE, "listings.csv")

FILTER = {
    "city": "Amsterdam",
    "radius": 0,
    "priceRental": {"min": 764, "max": 2000},
    "rooms": [3, 4, 5, 6, 7],  # "7" means 7 or more on the site
    "typeCategory": "apartment",
}
MIN_ROOMS = 3
# Default bounding box: min_lng, min_lat, max_lng, max_lat
# (can be changed in the map UI; the adjusted box is stored in listings.db)
BBOX = (4.814072, 52.330933, 4.889259, 52.402209)
NEW_HOURS = 48      # a listing counts as "new" for this long after it first appeared
PAGE_SIZE = 12      # same page size as the website uses

db_lock = threading.Lock()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- database
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS listings (
            woning_id       TEXT PRIMARY KEY,
            address         TEXT,
            price           INTEGER,
            service_charges INTEGER,
            rooms           INTEGER,
            surface         INTEGER,
            status          TEXT,
            available       TEXT,
            link            TEXT,
            react_link      TEXT,
            image           TEXT,
            lat             REAL,
            lng             REAL,
            first_seen      TEXT NOT NULL,
            last_seen       TEXT NOT NULL,
            active          INTEGER NOT NULL DEFAULT 1,  -- still on the site (in the latest scrape)
            baseline        INTEGER NOT NULL DEFAULT 0,  -- found by the very first scrape (never "new")
            reacted_at      TEXT,
            source          TEXT NOT NULL DEFAULT 'vbt',
            position        INTEGER,                     -- our provisional place in the queue (mijndak)
            segment         TEXT                         -- mijndak: Sociale huur | Middenhuur | Vrije sector
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS scrapes (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            at     TEXT NOT NULL,
            found  INTEGER,
            added  INTEGER,
            source TEXT NOT NULL DEFAULT 'vbt'
        );
        """)
        # Databases created before there were multiple sources
        for table in ("listings", "scrapes"):
            cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            if "source" not in cols:
                con.execute(f"ALTER TABLE {table} ADD COLUMN source TEXT NOT NULL DEFAULT 'vbt'")
        cols = {r[1] for r in con.execute("PRAGMA table_info(listings)")}
        for col in ("position INTEGER", "segment TEXT"):
            if col.split()[0] not in cols:
                con.execute(f"ALTER TABLE listings ADD COLUMN {col}")


# ---------------------------------------------------------------- scraping
def post_json(url, payload):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (listing-map)"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def get_bbox():
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key='bbox'").fetchone()
    return tuple(json.loads(row["value"])) if row else BBOX


def set_bbox(bbox):
    """bbox = [min_lng, min_lat, max_lng, max_lat], or None to go back to the default."""
    with db_lock, db() as con:
        if bbox is None:
            con.execute("DELETE FROM settings WHERE key='bbox'")
            return BBOX
        bbox = [float(x) for x in bbox]
        if len(bbox) != 4 or not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
            raise ValueError("bbox must be [min_lng, min_lat, max_lng, max_lat]")
        con.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('bbox', ?)", (json.dumps(bbox),))
        return tuple(bbox)


def in_bbox(lat, lng, bbox):
    min_lng, min_lat, max_lng, max_lat = bbox
    return lat is not None and lng is not None and min_lat <= lat <= max_lat and min_lng <= lng <= max_lng


def scrape_vbt():
    listings, page, page_count, outside = {}, 1, 1, 0
    bbox = get_bbox()
    while page <= page_count:
        data = post_json(SEARCH_API, {"limit": PAGE_SIZE, "page": page, "filter": FILTER})
        page_count = data.get("pageCount") or 1
        print(f"  page {page}/{page_count}: {len(data.get('houses', []))} listings")
        for h in data.get("houses", []):
            rental = (h.get("prices") or {}).get("rental") or {}
            price = rental.get("price")
            rooms = h.get("rooms") or 0
            # Safety net: apply the website filters locally too
            if (h.get("attributes", {}).get("type", {}).get("category") != "apartment"
                    or rooms < MIN_ROOMS or price is None
                    or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
                continue
            lng, lat = (h.get("coordinate") or [None, None])[:2]
            if not in_bbox(lat, lng, bbox):
                outside += 1
            woning_id = str(h.get("sourceId") or (h.get("source") or {}).get("id") or h.get("url"))
            addr = h.get("address", {})
            listings[woning_id] = {
                "woning_id": woning_id,
                "address": f"{addr.get('house', '')}, {addr.get('city', '')}".strip(", "),
                "price": price,
                "service_charges": rental.get("serviceCharges"),
                "rooms": rooms,
                "surface": h.get("plot"),
                "status": (h.get("status") or {}).get("name"),
                "available": h.get("acceptance"),
                "link": BASE + h.get("url", ""),
                "react_link": REACT_URL.format(woning_id) if woning_id.isdigit() else None,
                "image": (BASE + h["image"]) if h.get("image") else None,
                "lat": lat,
                "lng": lng,
            }
        page += 1
        time.sleep(0.5)  # be polite
    print(f"  {len(listings) - outside} inside the box, {outside} outside (map only)")
    return list(listings.values())


def get_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (listing-map)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def _int(text):
    m = re.search(r"\d[\d.]*", text or "")
    return int(m.group().replace(".", "")) if m else None


def scrape_vdl():
    """All Van der Linden rentals are on one server-rendered page; coordinates are in the map script."""
    page = get_text(VDL_LIST)
    coords = {m[2]: (float(m[0]), float(m[1])) for m in re.findall(
        r"PruneCluster\.Marker\(([\d.]+),\s*([\d.]+)\);\s*marker\.data\.id\s*=\s*(\d+);", page)}
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for card in re.split(r'<div class="woninginfo">', page)[1:]:
        link = re.search(r'href="(/huurwoning/[^"]+/(\d+)/)"', card)
        if not link:
            continue
        label = html.unescape(re.search(r'class="fotolabel">([^<]*)', card).group(1).strip()) \
            if 'class="fotolabel"' in card else ""
        street = re.search(r"<strong>(.*?)</strong>", card, re.S)
        city = re.search(r"fa-location-dot\"></i>\s*([^<]*)", card)
        price = re.search(r'<div class="mt-2">(.*?)</div>', card, re.S)
        price_text = html.unescape(price.group(1)) if price else ""
        rooms = re.search(r"kiko-bedroom\"></span>\s*(\d+)", card)
        surface = re.search(r"kiko-square-footage\"></span>\s*(\d+)", card)
        image = re.search(r'<img src="([^"]+)"', card)
        city = html.unescape(city.group(1).strip()) if city else ""
        price = _int(price_text) if "-" not in price_text else None  # "€ 840 - 1.990" = project
        rooms = int(rooms.group(1)) if rooms else 0
        if (label in VDL_SKIP_LABELS or city.lower() != FILTER["city"].lower() or rooms < MIN_ROOMS
                or price is None or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        lat, lng = coords.get(link.group(2), (None, None))
        if not in_bbox(lat, lng, bbox):
            outside += 1
        woning_id = "vdl-" + link.group(2)
        url = VDL_BASE + link.group(1)
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{html.unescape(street.group(1).strip()) if street else ''}, {city}".strip(", "),
            "price": price,
            "service_charges": None,
            "rooms": rooms,
            "surface": int(surface.group(1)) if surface else None,
            "status": "option" if label == "Onder optie" else label or None,
            "available": None,
            "link": url,
            "react_link": url + "#reactieformulier",
            "image": (VDL_BASE + image.group(1)) if image and image.group(1).startswith("/") else
                     (image.group(1) if image else None),
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


NMG_MONTHS = {m: i for i, m in enumerate(("januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
                                           "september", "oktober", "november", "december"), 1)}


def _nmg_date(text):
    """"Beschikbaar per: 1 december 2026" -> "2026-12-01" ("Per datum" / "Direct" -> None)."""
    m = re.search(r"(\d{1,2})\s+([a-z]+)\s+(\d{4})", (text or "").lower())
    if m and m.group(2) in NMG_MONTHS:
        return f"{m.group(3)}-{NMG_MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"
    return None


def scrape_nmg():
    """NMG Wonen (WordPress + eyemove): the /huur/ page is paginated, but its map script
    (var Wonen = {"maps": [...]}) holds every matching listing with coordinates and the card HTML."""
    query = urllib.parse.urlencode({"adres_plaats_postcode": FILTER["city"],
                                    "huurprijs[min]": FILTER["priceRental"]["min"],
                                    "huurprijs[max]": FILTER["priceRental"]["max"]})
    page = get_text(NMG_LIST + "?" + query)
    m = re.search(r"var Wonen = (\{.*?\});\s*\n", page)
    if not m:
        raise RuntimeError("nmgwonen.nl: map data (var Wonen) not found, the page layout changed")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for item in json.loads(m.group(1)).get("maps", []):
        card = item.get("template", "")
        link = re.search(r'href="(https://nmgwonen\.nl/woning/([^"/]+)/)" class="house__overlay"', card)
        heading = re.search(r"<h2>\s*(.*?)\s*<span>(.*?)</span>", card, re.S)
        if not link or not heading:
            continue
        label = html.unescape(re.search(r'house__label">(.*?)</span>', card, re.S).group(1)).strip() \
            if "house__label" in card else ""
        values = [html.unescape(re.sub(r"<[^>]+>", "", v)).strip()
                  for v in re.findall(r'<span class="">(.*?)</span>', card, re.S)]
        price_text = next((v for v in values if "€" in v), "")
        surface = next((v for v in values if "m2" in v), None)
        rooms = next((v for v in values if v.isdigit()), None)
        city = html.unescape(heading.group(2)).strip()
        price = _int(price_text) if "p/j" not in price_text else None  # per year = commercial
        rooms = int(rooms) if rooms else 0
        if (label in NMG_SKIP_LABELS or city.lower() != FILTER["city"].lower() or rooms < MIN_ROOMS
                or price is None or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        lat, lng = item.get("latitude"), item.get("longitude")
        if not in_bbox(lat, lng, bbox):
            outside += 1
        avail = re.search(r'house__rent-label">(.*?)</span>', card, re.S)
        image = re.search(r'<img[^>]*\ssrc="(https://[^"]+)"', card)
        # The photo folder is the eyemove WoningID: .../eyemove/wonen/34.914.653/... -> 34914653
        eyemove_id = re.search(r"/eyemove/wonen/([\d.]+)/", image.group(1)) if image else None
        woning_id = "nmg-" + link.group(2)
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{html.unescape(heading.group(1)).strip()}, {city}",
            "price": price,
            "service_charges": None,
            "rooms": rooms,
            "surface": _int(surface),
            "status": ("option" if label == "Onder optie" else
                       "rentinuse" if label.startswith("Verhuurd") else "available"),
            "available": _nmg_date(avail.group(1)) if avail else None,
            "link": link.group(1),
            "react_link": NMG_REACT_URL.format(eyemove_id.group(1).replace(".", "")) if eyemove_id
                          else link.group(1),
            "image": image.group(1) if image else None,
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


def scrape_ikw():
    """ikwilhuren.nu (MVGM, all of the Netherlands): the map's feed holds every listing with its coordinates
    and card HTML, so one request is enough. Cards list bedrooms, not rooms or the property type."""
    feed = json.loads(get_text(IKW_FEED))
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for feed_id, item in feed.items():
        card = item.get("cardInnerHtml", "")
        link = re.search(r'href="(/object/[^"]+)"', card)
        title = re.search(r'class="stretched-link"[^>]*>\s*(.*?)\s*</a>\s*</span>\s*<span>(.*?)</span>', card, re.S)
        if not link or not title:
            continue
        label = re.search(r'status-dot[^>]*></span>\s*(.*?)\s*</span>', card, re.S)
        label = html.unescape(label.group(1)).strip() if label else ""
        postcode_city = html.unescape(title.group(2)).strip()          # "1078KL Amsterdam"
        city = re.sub(r"^\d{4}\s?[A-Z]{2}\s+", "", postcode_city)
        values = [html.unescape(re.sub(r"<[^>]+>", "", v)).strip()
                  for v in re.findall(r"<span[^>]*>(.*?)</span>", card.split("dotted-spans", 1)[-1], re.S)]
        price_text = next((v for v in values if "€" in v), "")
        surface = next((v for v in values if re.search(r"\d\s*m2$", v)), None)
        bedrooms = next((_int(v) for v in values if "slaapkamer" in v), None)
        price = _int(price_text) if "/mnd" in price_text else None
        rooms = bedrooms + 1 if bedrooms else 0   # a living room plus the bedrooms
        # "Amsterdam Zuidoost" counts as Amsterdam
        if (not city.lower().startswith(FILTER["city"].lower()) or rooms < MIN_ROOMS
                or price is None or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        try:
            lat, lng = float(item["Lat"]), float(item["Lng"])
        except (KeyError, TypeError, ValueError):
            lat = lng = None
        if not in_bbox(lat, lng, bbox):
            outside += 1
        avail = re.search(r"Beschikbaar vanaf (\d{2})-(\d{2})-(\d{4})", card)
        image = re.search(r'<img[^>]*\ssrc="([^"]+)"', card)
        url = IKW_BASE + link.group(1)
        woning_id = "ikw-" + feed_id
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{html.unescape(title.group(1)).strip()}, {city}",
            "price": price,
            "service_charges": None,
            "rooms": rooms,
            "surface": _int(surface),
            # "Verhuurd onder voorbehoud" / "Gereserveerd": a tenant has already been chosen
            "status": "rentinuse" if label in ("Verhuurd", "Verhuurd onder voorbehoud", "Gereserveerd") else
                      "available",
            "available": f"{avail.group(3)}-{avail.group(2)}-{avail.group(1)}" if avail else None,
            "link": url,
            "react_link": url,  # reacting needs a login on ikwilhuren.nu
            "image": urllib.parse.urljoin(IKW_BASE, image.group(1)) if image else None,
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())

def scrape_ves():
    """Vesteda (vesteda.com/nl/woning-zoeken): the search page's JSON API returns every unit around a point
    with its coordinates in one POST ("objects"; "complexes" are project pages without a unit, skipped).
    Units list bedrooms, not rooms."""
    lat0, lng0 = VES_CENTER
    data = post_json(VES_SEARCH, {
        "filters": [], "latitude": lat0, "longitude": lng0, "place": FILTER["city"],
        "placeObject": {"name": FILTER["city"], "lat": lat0, "lng": lng0, "type": 1}, "placeType": 1,
        "radius": VES_RADIUS, "sorting": 0, "priceFrom": 500, "priceTo": 9999, "language": "nl"})
    items = (data.get("results") or {}).get("objects")
    if not items:
        raise RuntimeError(f"vesteda: no units returned ({str(data)[:200]})")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for item in items:
        price = round(item["priceUnformatted"]) if item.get("priceUnformatted") else None
        bedrooms = item.get("numberOfBedRooms") or 0
        rooms = bedrooms + 1 if bedrooms else 0   # a living room plus the bedrooms
        if (item.get("entitytypeid") != 1 or item.get("onlySixtyFivePlus")
                or (item.get("city") or "").lower() != FILTER["city"].lower() or rooms < MIN_ROOMS
                or price is None or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        lat, lng = item.get("latitude") or None, item.get("longitude") or None
        if not in_bbox(lat, lng, bbox):
            outside += 1
        number = f"{item['houseNumber'] or ''}{(' ' + item['houseNumberAddition']) if item.get('houseNumberAddition') else ''}"
        url = urllib.parse.urljoin(VES_BASE, item["url"])
        woning_id = f"ves-{item['id']}"
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{item['street']} {number}".strip() + f", {item['city']}",
            "price": price,
            "service_charges": None,   # only on the listing page
            "rooms": rooms,
            "surface": item.get("size") or None,
            # "Verhuurd onder voorbehoud" / "Gereserveerd": a tenant has already been chosen
            "status": "rentinuse" if item.get("status") in VES_RENTED else "available",
            "available": None,         # only on the listing page
            "link": url,
            "react_link": url,         # "Direct inschrijven" needs a mijn.vesteda.com login
            "image": item.get("imageBig") or item.get("imageSmall") or None,
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())

# ---------------------------------------------------------------- session cookies (all sites, one file)
# The logged-in sessions (Van der Linden IDD account, mijndak) share one cookie jar, saved in cookies.txt
# (chmod 600, only on the Pi). The old per-site files are taken over once and then removed.
COOKIES = os.path.join(HERE, "cookies.txt")
OLD_COOKIES = [os.path.join(HERE, f) for f in ("vdl_cookies.txt", "md_cookies.txt")]
cookie_lock = threading.Lock()
_opener = None


def session_opener():
    """One urllib opener with the shared cookie jar (cookies are kept apart per domain)."""
    global _opener
    with cookie_lock:
        if _opener is None:
            jar = MozillaCookieJar(COOKIES)
            for path in [COOKIES] + OLD_COOKIES:
                if os.path.exists(path):
                    jar.load(path, ignore_discard=True, ignore_expires=True)
            _opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            _opener.jar = jar
        return _opener


def save_cookies():
    with cookie_lock:
        old = os.umask(0o077)  # cookie file is only readable by the server's user
        try:
            _opener.jar.save(ignore_discard=True, ignore_expires=True)
        finally:
            os.umask(old)
        for path in OLD_COOKIES:
            if os.path.exists(path):
                os.remove(path)


# Logged in (the "md" login in the secrets), the overview only shows the listings the account may react to
# ("passend": household size, income, age, ...); the rest is on a separate "niet passend" page. The session
# cookies (nr1Users / nr2Users, "stay logged in") are in the shared cookies.txt.
MD_PASSEND = ("Overzicht.WoningOverzicht", "/screenservices/DAKWP/Overzicht/WoningOverzicht/DataActionHaalPassendAanbod")
MD_LOGIN = ("Inloggen.Inloggen", "/screenservices/DAKWP/Inloggen/Inloggen/ActionLoginServer")
md_lock = threading.Lock()


def md_call(manifest, screen, action, body):
    """POST to an OutSystems screen action / data action of mijndak, with the session cookies.
    Logged in, the CSRF token is the crf=... part of the nr2Users cookie, otherwise OutSystems' fixed one."""
    script = "/DAKWP/scripts/DAKWP." + screen + ".mvc.js"
    api = re.search(re.escape(action.lstrip("/")) + r'", "([^"]+)"',
                    get_text(MD_BASE + script + manifest["urlVersions"][script]))
    if not api:
        raise RuntimeError(f"mijndak: {action} not found in {script}")
    op, csrf = session_opener(), MD_CSRF
    for c in op.jar:
        if c.name == "nr2Users":
            m = re.search(r"crf=([^;]+)", urllib.parse.unquote(c.value))
            csrf = m.group(1) if m else csrf
    body = dict(body, versionInfo={"moduleVersion": manifest["versionToken"], "apiVersion": api.group(1)},
                viewName=screen)
    req = urllib.request.Request(MD_BASE + action, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json; charset=UTF-8", "X-CSRFToken": csrf,
        "User-Agent": "Mozilla/5.0 (listing-map)"})
    with op.open(req, timeout=60) as r:
        out = json.load(r)
    save_cookies()
    return out


def md_login(manifest, conf):
    r = md_call(manifest, *MD_LOGIN, {"inputParameters": {
        "Gebruikersnaam": conf["username"], "Wachtwoord": conf["password"], "IsVanContactformulier": False,
        "ReturnUrl": "", "WoningAanbodPublicatie": "", "IsKlantContactCode": False, "SwvClient": MD_REGION,
        "ClientInputLastUrl": "", "IsIngelogdBlijven": True, "RequestId_In": "0", "Request_In": ""}})
    d = r.get("data") or {}
    if r.get("exception") or d.get("IsNaarInlogAfwijzen") or d.get("MFA_WachtOpApp") or not d.get("IsNaarWoningOverzicht"):
        flags = {k: v for k, v in d.items() if isinstance(v, bool) and v}
        raise RuntimeError(f"mijndak: login failed ({(r.get('exception') or {}).get('message') or flags})")
    print("  logged in to mijndak")


def md_passend(manifest, conf):
    """The listings the account may react to; logs in when the session has expired."""
    body = {"screenData": {"variables": {}}, "clientVariables": {"SamenwerkingsverbandId": MD_REGION}}
    with md_lock:
        r = md_call(manifest, *MD_PASSEND, body)
        if r.get("exception"):  # logged out: "Er is geen inschrijving gevonden voor deze regio"
            md_login(manifest, conf)
            r = md_call(manifest, *MD_PASSEND, body)
    if r.get("exception"):
        raise RuntimeError(f"mijndak: passend aanbod failed after logging in ({r['exception'].get('message')})")
    return r["data"]


def scrape_md():
    """mijndak.nl Regio Amsterdam (WoningNet, an OutSystems app). With the "md" login in the secrets: only
    the listings we may react to (the logged-in "passend aanbod"). Without it: the logged-out offer page,
    which loads every listing of the region. Both come with coordinates from one screen data action, whose
    version tokens change when the site is redeployed, so they are read from the module manifest first."""
    manifest = json.loads(get_text(MD_BASE + "/moduleservices/moduleinfo"))["manifest"]
    conf = load_secret("md", "username")
    if conf and conf.get("password"):
        data = md_passend(manifest, conf)
    else:
        data = md_call(manifest, MD_SCREEN, MD_ACTION, {
            "screenData": {"variables": {}}, "clientVariables": {"SamenwerkingsverbandId": MD_REGION}})["data"]
    items = data["PublicatieLijst"]["List"]
    if not data["Result"]["IsSuccess"] or not items:
        raise RuntimeError(f"mijndak: no listings returned ({data['Result']})")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for item in items:
        unit, adr = item["Eenheid"], item["Adres"]
        price = round(float(unit["NettoHuur"])) if unit["NettoHuurBekend"] else None
        # skip parking spaces and homes for seniors
        if (item["EenheidSoort"] != "Woonruimte" or unit["Doelgroep"] in MD_SKIP_DOELGROEP
                or adr["Woonplaats"].lower() != FILTER["city"].lower() or unit["AantalKamers"] < MIN_ROOMS
                or price is None or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        try:
            lat, lng = float(unit["Breedtegraad"]), float(unit["Lengtegraad"])
            if not lat:
                lat = lng = None
        except (TypeError, ValueError):
            lat = lng = None
        if not in_bbox(lat, lng, bbox):
            outside += 1
        number = f"{adr['Huisnummer']}{adr['Huisletter']}"
        extra = adr["HuisnummerToevoeging"].strip().strip("-").strip()
        if extra:
            number += ("-" if adr["HuisnummerToevoeging"].strip().startswith("-") else " ") + extra
        gross = float(unit["Brutohuur"]) if unit["BrutoHuurBekend"] else 0
        surface = float(unit["WoonVertrekkenTotOpp"]) or float(unit["TotaleOppervlakte"])
        delivery = item["Opleverdatum"][:10]
        url = f"{MD_BASE}/HuisDetails?PublicatieId={item['Id']}"
        woning_id = "md-" + item["Id"]
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{adr['Straatnaam']} {number}, {adr['Woonplaats']}",
            "price": price,
            "service_charges": round(gross - float(unit["NettoHuur"])) if gross else None,
            "rooms": unit["AantalKamers"],
            "surface": round(surface) if surface else None,
            "status": "available",  # the list only holds listings that are open for reactions
            "available": None if delivery.startswith("1900") else delivery,
            "link": url,
            "react_link": url,  # reacting needs a WoningNet / mijndak login
            "image": item["Foto_Locatie"] or None,
            "lat": lat,
            "lng": lng,
            # logged in only: our provisional place in the queue (0 = not known, e.g. vrije sector / lottery)
            # and whether we reacted already
            "position": int(item["VoorlopigePositie"] or 0) or None,
            "reacted": bool(item["HeeftGereageerd"]),
            "segment": item["PublicatieModule"],  # Sociale huur | Middenhuur | Vrije sector
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


# ---------------------------------------------------------------- secrets (logins, bot token)
# All secrets are in one JSON file with a section per site / channel (template: secrets.example.json).
# On the Pi it is a systemd credential, encrypted at rest in /etc/credstore.encrypted/huis-secrets.cred;
# vbt-map.service has LoadCredentialEncrypted=huis-secrets, so systemd decrypts it into a private
# in-memory directory ($CREDENTIALS_DIRECTORY) for this process only. Edit it with ./secrets.sh edit.
# Without $CREDENTIALS_DIRECTORY (local testing) a plain secrets.json next to this file is used.
SECRETS_NAME = "huis-secrets"
SECRETS_FILE = os.path.join(HERE, "secrets.json")


def secrets_path():
    creds = os.environ.get("CREDENTIALS_DIRECTORY")
    if creds and os.path.exists(os.path.join(creds, SECRETS_NAME)):
        return os.path.join(creds, SECRETS_NAME)
    return SECRETS_FILE


def load_secret(section, required):
    """One section of the secrets file, or None when it is missing or its `required` field is empty."""
    path = secrets_path()
    try:
        with open(path, encoding="utf-8") as f:
            conf = json.load(f).get(section)
    except FileNotFoundError:
        return None
    except (ValueError, AttributeError) as e:
        print(f"  secrets: {path} is not valid: {e}")
        return None
    return conf if isinstance(conf, dict) and conf.get(required) else None


# ---------------------------------------------------------------- Van der Linden: react via the IDD account
# Logged in, a listing's react form is one button ("Voeg deze woning toe aan mijn IDD account",
# POST save=1). The server logs in with the "vdl" username/password from the secrets and keeps the
# session cookies in the shared cookies.txt (chmod 600).
# Without browser-like headers vanderlinden.nl sends an http:// redirect_uri, which the login
# server (auth.eye-move.nl) rejects with "unauthorized_client".
VDL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/140.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
}
VDL_ADD_BUTTON = re.compile(r'<button[^>]*name="save"[^>]*>\s*Voeg deze woning toe aan mijn IDD account', re.I)
VDL_LOGGED_OUT = "Inloggen in mijn IDD account"
vdl_lock = threading.Lock()


class VdlError(Exception):
    pass


def vdl_request(url, data=None, referer=None):
    """GET (or POST form data) with the session cookies; returns (final_url, html)."""
    op = session_opener()
    headers = dict(VDL_HEADERS, **({"Referer": referer} if referer else {}))
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    with op.open(urllib.request.Request(url, data=body, headers=headers), timeout=30) as r:
        out = r.geturl(), r.read().decode("utf-8", "replace")
    save_cookies()
    return out


def vdl_credentials():
    conf = load_secret("vdl", "username")
    if not conf or not conf.get("password"):
        raise VdlError('not configured: fill in "vdl" username and password with ./secrets.sh edit')
    return conf["username"], conf["password"]


def vdl_login(referer):
    username, password = vdl_credentials()
    url, page = vdl_request(VDL_BASE + "/auth/connect/", referer=referer)
    if "auth.eye-move.nl" not in url:
        return  # the login server still knew us and sent us straight back
    form = re.search(r'<form action="" method="post">(.*?)</form>', page, re.S)
    if not form:
        raise VdlError(f"login page not recognised ({url})")
    fields = dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form.group(1)))
    fields = {k: html.unescape(v) for k, v in fields.items()}
    fields.update({"InputModel.Username": username, "InputModel.Password": password})
    url, page = vdl_request(url, data=fields, referer=url)
    if "auth.eye-move.nl" in url:
        err = re.search(r'class="[^"]*(?:validation-summary-errors|text-danger)[^"]*"[^>]*>(.*?)</', page, re.S)
        msg = html.unescape(re.sub(r"<[^>]+>", "", err.group(1))).strip() if err else ""
        raise VdlError("login failed" + (f": {msg}" if msg else " (check the vdl username/password: ./secrets.sh edit)"))
    print("  logged in to Van der Linden (IDD account)")


def vdl_react(woning_id):
    """Add a Van der Linden listing to the IDD account. Returns a short message; raises VdlError."""
    with db() as con:
        row = con.execute("SELECT link FROM listings WHERE woning_id=? AND source='vdl'", (woning_id,)).fetchone()
    if not row:
        raise VdlError(f"unknown Van der Linden listing {woning_id}")
    url = row["link"]
    with vdl_lock:
        _, page = vdl_request(url)
        if VDL_LOGGED_OUT in page:
            vdl_login(url)
            _, page = vdl_request(url)
            if VDL_LOGGED_OUT in page:
                raise VdlError("still not logged in after logging in")
        if not VDL_ADD_BUTTON.search(page):
            return "already in your IDD account (no add button)"
        _, page = vdl_request(url, data={"save": "1"}, referer=url)
        if VDL_LOGGED_OUT in page:
            raise VdlError("logged out while reacting")
        if VDL_ADD_BUTTON.search(page):
            raise VdlError("the add button is still there after submitting; check the listing page")
        return "added to your IDD account"


SCRAPERS = {"vbt": ("vbtverhuurmakelaars.nl", scrape_vbt), "vdl": ("vanderlinden.nl", scrape_vdl),
            "nmg": ("nmgwonen.nl", scrape_nmg), "ikw": ("ikwilhuren.nu", scrape_ikw),
            "md": ("amsterdam.mijndak.nl", scrape_md), "ves": ("vesteda.com", scrape_ves)}


def store(source, listings):
    ts = now()
    with db_lock, db() as con:
        # The first scrape of a source is the baseline: those listings are never "new"
        first_run = con.execute("SELECT COUNT(*) FROM scrapes WHERE source=?", (source,)).fetchone()[0] == 0
        known = {r[0] for r in con.execute("SELECT woning_id FROM listings")}
        added, new = 0, []
        for l in listings:
            l = {"position": None, "segment": None, **l}
            if l["woning_id"] in known:
                con.execute("""UPDATE listings SET address=:address, price=:price, service_charges=:service_charges,
                               rooms=:rooms, surface=:surface, status=:status, available=:available, link=:link,
                               react_link=:react_link, image=:image, lat=:lat, lng=:lng, position=:position,
                               segment=:segment, last_seen=:ts, active=1, source=:source WHERE woning_id=:woning_id""",
                            {**l, "ts": ts, "source": source})
            else:
                added += 1
                con.execute("""INSERT INTO listings (woning_id, address, price, service_charges, rooms, surface,
                               status, available, link, react_link, image, lat, lng, position, segment,
                               first_seen, last_seen, active, baseline, source)
                               VALUES (:woning_id, :address, :price, :service_charges, :rooms, :surface, :status,
                               :available, :link, :react_link, :image, :lat, :lng, :position, :segment, :ts, :ts, 1,
                               :baseline, :source)""",
                            {**l, "ts": ts, "baseline": 1 if first_run else 0, "source": source})
                if not first_run:
                    new.append({**l, "source": source})
            if l.get("reacted"):  # the site says we reacted (mijndak): mark it, never unmark
                con.execute("UPDATE listings SET reacted_at=COALESCE(reacted_at, ?) WHERE woning_id=?",
                            (ts, l["woning_id"]))
        # Anything from this source not returned this time is gone from the site (or no longer matches the filters)
        con.execute("UPDATE listings SET active=0 WHERE source=? AND last_seen <> ?", (source, ts))
        con.execute("INSERT INTO scrapes (at, found, added, source) VALUES (?, ?, ?, ?)",
                    (ts, len(listings), added, source))
    print(f"Stored {len(listings)} {source} listings ({added} new) in {DB_PATH}")
    return new


def export_csv():
    bbox = get_bbox()
    with db() as con:
        rows = con.execute("""SELECT source, address, price, rooms, surface, status, woning_id, first_seen, reacted_at,
                              react_link, link, lat, lng FROM listings WHERE active=1 ORDER BY price""").fetchall()
    rows = [r for r in rows if in_bbox(r["lat"], r["lng"], bbox)]
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(rows[0].keys()[:-2] if rows else [])
        w.writerows([tuple(r)[:-2] for r in rows])


def run_scrape():
    """Scrape every source; one failing source does not stop (or wipe) the others."""
    errors, new = [], []
    for source, (name, scraper) in SCRAPERS.items():
        print(f"Scraping {name} ...")
        try:
            new += store(source, scraper())
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED: {e}")
            errors.append(f"{name}: {e}")
    export_csv()
    bbox = get_bbox()
    notify_new([l for l in new if in_bbox(l["lat"], l["lng"], bbox)])
    if errors:
        raise RuntimeError("; ".join(errors))


# ---------------------------------------------------------------- notifications (Signal, Telegram)
# New listings inside the box are sent to every channel that is set up in the secrets; others are skipped.
#
# "signal": {"account": "+31612345678", "to": "note-to-self", "map_url": "https://..."}
#   account: the Signal account signal-cli is linked to / registered as
#   to:      "note-to-self", a phone number, or "group:<base64 group id>"
#
# "telegram": {"token": "123456:ABC...", "chat_id": 123456789, "map_url": "https://..."}
#   token:   from @BotFather; chat_id: run `./secrets.sh run --telegram-chats` after messaging the bot
#   chat_id may also be a list of chat ids (one message to each)
TELEGRAM_API = "https://api.telegram.org/bot{}/{}"
SOURCE_NAMES = {"vbt": "vb&t", "vdl": "Van der Linden", "nmg": "NMG Wonen", "ikw": "ikwilhuren.nu",
                "md": "mijndak", "ves": "Vesteda"}
signal_lock = threading.Lock()
telegram_lock = threading.Lock()


def notify_message(l, map_url):
    details = ", ".join(x for x in (f"€{l['price']:,}".replace(",", ".") if l.get("price") else None,
                                    f"{l['rooms']} kamers" if l.get("rooms") else None,
                                    f"{l['surface']} m²" if l.get("surface") else None) if x)
    lines = [f"🏠 Nieuw bij {SOURCE_NAMES.get(l['source'], l['source'])}: {l['address']}", details, l["link"]]
    if map_url:
        lines.append(f"Kaart: {map_url}")
    return "\n".join(x for x in lines if x)


def send_signal(text, conf):
    to = conf.get("to", "note-to-self")
    cmd = ["signal-cli", "-a", conf["account"], "send", "-m", text]
    if to == "note-to-self":
        cmd.append("--note-to-self")
    elif to.startswith("group:"):
        cmd += ["-g", to[len("group:"):]]
    else:
        cmd.append(to)
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)


def telegram_call(conf, method, payload=None):
    """Call the Bot API; returns its "result" or raises RuntimeError with Telegram's description."""
    req = urllib.request.Request(TELEGRAM_API.format(conf["token"], method),
                                 data=json.dumps(payload or {}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:  # 400/401/403 carry a JSON description
        try:
            body = json.load(e)
        except ValueError:
            raise RuntimeError(f"HTTP {e.code}") from None
    if not body.get("ok"):
        raise RuntimeError(body.get("description") or "request failed")
    return body["result"]


def send_telegram(text, conf):
    chats = conf["chat_id"] if isinstance(conf["chat_id"], list) else [conf["chat_id"]]
    for chat in chats:
        telegram_call(conf, "sendMessage", {"chat_id": chat, "text": text})


def telegram_chats():
    """Print the chats that recently messaged the bot, to find the telegram chat_id for the secrets."""
    conf = load_secret("telegram", "token")
    if not conf:
        raise SystemExit(f'Fill in the "telegram" token (from @BotFather) in the secrets first ({secrets_path()})')
    seen = {}
    for u in telegram_call(conf, "getUpdates"):
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat")
        if chat:
            seen[chat["id"]] = chat.get("title") or " ".join(
                x for x in (chat.get("first_name"), chat.get("last_name"), f"@{chat['username']}"
                            if chat.get("username") else None) if x)
    if not seen:
        print("No messages yet: send the bot a message in Telegram (e.g. /start), then run this again.")
    for chat_id, name in seen.items():
        print(f"chat_id {chat_id}: {name}")


def test_notify():
    """Send a test message to every configured channel."""
    telegram_conf, signal_conf = load_secret("telegram", "token"), load_secret("signal", "account")
    if telegram_conf:
        send_telegram("✅ Testbericht van de huizenkaart" +
                      (f"\nKaart: {telegram_conf['map_url']}" if telegram_conf.get("map_url") else ""),
                      telegram_conf)
        print("telegram: test message sent")
    if signal_conf:
        send_signal("✅ Testbericht van de huizenkaart", signal_conf)
        print("signal: test message sent")
    if not (telegram_conf or signal_conf):
        print(f'No channel set up: fill in "telegram" and/or "signal" in the secrets ({secrets_path()})')


def notify_new(listings):
    """Send one message per new listing to every configured channel, in the background
    (signal-cli is slow to start)."""
    if not listings:
        return
    signal_conf, telegram_conf = load_secret("signal", "account"), load_secret("telegram", "token")

    def run_signal():
        with signal_lock:
            for l in listings:
                try:
                    send_signal(notify_message(l, signal_conf.get("map_url")), signal_conf)
                    print(f"  signal: sent {l['woning_id']}")
                except subprocess.CalledProcessError as e:
                    print(f"  signal: sending {l['woning_id']} failed: {(e.stderr or e.stdout).strip()}")
                except Exception as e:  # noqa: BLE001
                    print(f"  signal: sending {l['woning_id']} failed: {e!r}")
            # A linked device should also receive now and then, or Signal considers it stale
            subprocess.run(["signal-cli", "-a", signal_conf["account"], "receive", "-t", "5"],
                           capture_output=True, timeout=180)

    def run_telegram():
        with telegram_lock:
            for l in listings:
                try:
                    send_telegram(notify_message(l, telegram_conf.get("map_url")), telegram_conf)
                    print(f"  telegram: sent {l['woning_id']}")
                except Exception as e:  # noqa: BLE001
                    print(f"  telegram: sending {l['woning_id']} failed: {e}")
                time.sleep(1)  # Telegram allows about one message per second per chat

    if signal_conf:
        threading.Thread(target=run_signal, daemon=True).start()
    if telegram_conf:
        threading.Thread(target=run_telegram, daemon=True).start()


def listings_payload():
    bbox = get_bbox()
    cutoff = (datetime.now() - timedelta(hours=NEW_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as con:
        last = con.execute("SELECT at FROM scrapes ORDER BY id DESC LIMIT 1").fetchone()
        rows = con.execute("SELECT * FROM listings WHERE active=1").fetchall()
        gone_reacted = con.execute("SELECT COUNT(*) FROM listings WHERE active=0 AND reacted_at IS NOT NULL").fetchone()[0]
        last_scrapes = con.execute("""SELECT source, at, found FROM scrapes
                                      WHERE id IN (SELECT MAX(id) FROM scrapes GROUP BY source)""").fetchall()
    out = []
    for r in rows:
        out.append({
            "woningId": r["woning_id"], "address": r["address"], "price": r["price"],
            "serviceCharges": r["service_charges"], "rooms": r["rooms"], "surface": r["surface"],
            "status": r["status"], "available": r["available"], "link": r["link"],
            "reactLink": r["react_link"], "image": r["image"], "lat": r["lat"], "lng": r["lng"],
            "firstSeen": r["first_seen"], "reactedAt": r["reacted_at"], "source": r["source"],
            "position": r["position"], "segment": r["segment"],
            "isNew": (not r["baseline"]) and r["first_seen"] >= cutoff,
            "inBox": in_bbox(r["lat"], r["lng"], bbox),
        })
    return {"scrapedAt": last["at"] if last else None, "bbox": bbox, "defaultBbox": BBOX, "newHours": NEW_HOURS,
            "goneReacted": gone_reacted, "listings": out,
            # per website: its domain and the last successful scrape (a failed scrape stores nothing)
            "sources": {src: {"site": SCRAPERS[src][0],
                              **next(({"lastScrape": s["at"], "found": s["found"]} for s in last_scrapes
                                      if s["source"] == src), {})} for src in SCRAPERS}}


def set_reacted(woning_id, reacted):
    with db_lock, db() as con:
        if reacted:
            cur = con.execute("UPDATE listings SET reacted_at=COALESCE(reacted_at, ?) WHERE woning_id=?",
                              (now(), str(woning_id)))
        else:
            cur = con.execute("UPDATE listings SET reacted_at=NULL WHERE woning_id=?", (str(woning_id),))
        return cur.rowcount


# ---------------------------------------------------------------- web server
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=HERE, **kw)

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self.path = "/map.html"
        elif path == "/listings.json":
            return self.send_json(listings_payload())
        elif path == "/refresh":
            try:
                run_scrape()
                return self.send_json({"ok": True})
            except Exception as e:  # noqa: BLE001
                return self.send_json({"ok": False, "error": str(e)}, 500)
        elif path not in ("/map.html", "/listings.csv", "/vbt-reageer.user.js"):
            return self.send_error(404)
        return super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/bbox":
            # Body: {"bbox": [min_lng, min_lat, max_lng, max_lat]} or {"bbox": null} to reset
            try:
                n = int(self.headers.get("Content-Length") or 0)
                bbox = set_bbox(json.loads(self.rfile.read(n) or b"{}").get("bbox"))
                export_csv()
                print(f"  box set to {list(bbox)}")
                return self.send_json({"ok": True, "bbox": bbox})
            except Exception as e:  # noqa: BLE001
                return self.send_json({"ok": False, "error": str(e)}, 400)
        if path == "/api/vdl-react":
            # Body: {"woningId": "vdl-2647"}: add it to the IDD account, then mark it reacted
            try:
                n = int(self.headers.get("Content-Length") or 0)
                woning_id = str(json.loads(self.rfile.read(n) or b"{}")["woningId"])
                msg = vdl_react(woning_id)
                set_reacted(woning_id, True)
                export_csv()
                print(f"  vdl react {woning_id}: {msg}")
                return self.send_json({"ok": True, "message": msg})
            except VdlError as e:
                print(f"  vdl react failed: {e}")
                return self.send_json({"ok": False, "error": str(e)}, 502)
            except Exception as e:  # noqa: BLE001
                print(f"  vdl react failed: {e!r}")
                return self.send_json({"ok": False, "error": repr(e)}, 500)
        # Body: {"woningId": "34908223", "reacted": true|false}
        if path != "/api/reacted":
            return self.send_error(404)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            woning_id = str(body["woningId"])
            updated = set_reacted(woning_id, bool(body.get("reacted", True)))
            export_csv()
            print(f"  {'reacted' if body.get('reacted', True) else 'un-reacted'}: {woning_id} ({updated} row)")
            self.send_json({"ok": True, "updated": updated})
        except Exception as e:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(e)}, 400)

    def log_message(self, *a):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-serve", action="store_true")
    ap.add_argument("--telegram-chats", action="store_true",
                    help="list the chats that messaged the bot (to find the telegram chat_id for the secrets)")
    ap.add_argument("--test-notify", action="store_true",
                    help="send a test message to every configured channel and exit")
    args = ap.parse_args()
    try:
        if args.telegram_chats:
            return telegram_chats()
        if args.test_notify:
            return test_notify()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
        raise SystemExit(f"Failed: {getattr(e, 'stderr', None) or e}") from None
    init_db()
    try:
        run_scrape()
    except RuntimeError as e:
        print(f"Scrape incomplete: {e}")
    if args.no_serve:
        return
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Map running at http://{args.host}:{args.port}  (Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
