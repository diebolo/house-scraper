#!/usr/bin/env python3
"""
Scrape rental listings from vb&t Verhuurmakelaars, Makelaardij Van der Linden, NMG Wonen, ikwilhuren.nu,
mijndak (Regio Amsterdam), Vesteda, BPD Woningfonds, Bouwinvest, Heimstaden, LIV residential and Verhuurtbeter.nl, and new-build
rental projects from nieuwbouw-in-amsterdam.nl, track them in a SQLite database, and show them on a map.

Sources (column "source"): "vbt" (vbtverhuurmakelaars.nl, JSON API),
"vdl" (vanderlinden.nl/woning-huren, one HTML page; ids stored as "vdl-<id>"),
"nmg" (nmgwonen.nl/huur, one HTML page; ids stored as "nmg-<url slug>"),
"ikw" (ikwilhuren.nu, the map's JSON feed of every listing; ids stored as "ikw-<feed id>"),
"ves" (vesteda.com, the search page's JSON API; ids stored as "ves-<unit id>"),
"bpd" (hurenbij.bpdwoningfonds.nl, one HTML page + the listing page of each match; ids stored as "bpd-<object hash>"),
"bou" (wonenbijbouwinvest.nl, the huuraanbod JSON API; ids stored as "bou-<id>"),
"nia" (nieuwbouw-in-amsterdam.nl, new-build rental projects, not single homes; ids stored as "nia-<project id>"),
"hei" (heimstaden.com/nl, one HTML page; ids stored as "hei-<object uuid>"),
"liv" (livresidential.nl, the search page's Meilisearch index; ids stored as "liv-<id>"),
"vhb" (verhuurtbeter.nl/aanbod, one HTML page; ids stored as "vhb-<object id>") and
"md" (amsterdam.mijndak.nl, the offer page's OutSystems data action; ids stored as "md-<PublicatieId>";
with the "md" login in the secrets only the listings we may react to, the logged-in "passend aanbod").

Filters:
  Plaats: Amsterdam | Huurprijs: 764 - 2000 | Kamers: 3+ | Type: Appartement (vb&t only;
  Van der Linden does not list the type, its waiting-list projects and senior homes are skipped;
  NMG Wonen: any type, withdrawn listings are skipped; ikwilhuren.nu: any type, only bedrooms are
  listed, so 2+ bedrooms counts as 3+ rooms and rooms is stored as bedrooms + 1; mijndak: any type,
  price is the net rent, parking spaces and senior homes are skipped; Vesteda: any type, bedrooms like
  ikwilhuren.nu, project pages and 65+ homes are skipped; BPD Woningfonds: any type, rooms from "3-K" in
  the type, else bedrooms + 1; Bouwinvest, Heimstaden, LIV residential and Verhuurtbeter.nl: any type, Bouwinvest homes without a room count are
  skipped; nieuwbouw-in-amsterdam.nl: projects, kept when their price range overlaps ours or is not known yet,
  rooms are not checked)
  + BBOX (lng/lat box, applied locally): listings outside it are stored and shown
    on the map (faded), but left out of the side list and the CSV

Database (listings.db) keeps every listing ever seen:
  first_seen / last_seen  -> what is new, what disappeared
  reactions / position    -> how many people reacted (vb&t, Verhuurtbeter.nl; mijndak logged in) and our place in
                             the queue (mijndak logged in); the other sites do not show either
  reacted_at              -> set by the map ("Mark reacted") or automatically by
                             the vbt-reageer userscript after a successful submit

Usage:
  python3 vbt_map.py              # scrape + serve map on http://localhost:8000
  python3 vbt_map.py --port 8080
  python3 vbt_map.py --no-serve   # only scrape (updates listings.db + listings.csv)
  python3 vbt_map.py --telegram-chats  # find the telegram chat_id for the secrets
  python3 vbt_map.py --test-notify     # send a test message via Signal / Telegram
  python3 vbt_map.py --mail-dump 'FROM "x@y.nl"'  # show the newest matching email and its links
  python3 vbt_map.py --mvgm-react ikw-64286  # ikwilhuren.nu / Vesteda: show the viewing request (--really sends it)
  python3 vbt_map.py --vbt-accept     # log in to vb&t, show the accept buttons (--really clicks)
  (on the Pi: ./secrets.sh run --test-notify, so the encrypted secrets are available)

Logins and the bot token are in one secrets file (secrets.example.json; on the Pi an encrypted
systemd credential, edited with ./secrets.sh edit).

No third-party dependencies (stdlib only).
"""
import argparse
import csv
import email
import email.policy
import html
import html.parser
import imaplib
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
VES_HIRE = "https://hurenbij.vesteda.com"             # where Vesteda takes the viewing requests (MVGM platform)
VES_RADIUS = 20                                      # ... in km; the city is filtered locally
# UnitStatus in the site's app.js: 1 ForRent, 2 Rented, 3 RentedWithReservation, 4 Reserved, 5 New
VES_RENTED = {2, 3, 4}
BPD_BASE = "https://hurenbij.bpdwoningfonds.nl"    # MVGM's site for BPD Woningfonds (same platform as ikwilhuren.nu)
BPD_LIST = BPD_BASE + "/aanbod/"                    # every listing in the country on one page
BPD_RENTED = {"Verhuurd", "Verhuurd onder voorbehoud", "Gereserveerd"}
BOU_BASE = "https://www.wonenbijbouwinvest.nl"
BOU_SEARCH = BOU_BASE + "/api/search"               # the huuraanbod page's JSON API (7 per page)
NIA_BASE = "https://www.nieuwbouw-in-amsterdam.nl"
NIA_LIST = NIA_BASE + "/projecten/?fs=&hk%5B%5D=h"  # every new-build project with rental homes ("hk[]=h")
HEI_LIST = "https://heimstaden.com/nl/huurwoningen/"  # every Dutch listing on one page
LIV_BASE = "https://livresidential.nl"
LIV_LIST = LIV_BASE + "/huurwoningen"               # has the search index's host, name and public (browser) key
LIV_OPTION = {"option", "contract", "delivery"}     # the site shows "Onder optie" for these
VHB_BASE = "https://www.verhuurtbeter.nl"
VHB_LIST = VHB_BASE + "/aanbod"                     # every listing on one page, with coordinates
PDOK_SEARCH = "https://api.pdok.nl/bzk/locatieserver/search/v3_1/free"   # the government's address geocoder
SOURCES = ("vbt", "vdl", "nmg", "ikw", "md", "ves", "bpd", "bou", "nia", "hei", "liv", "vhb")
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
            reactions       INTEGER,                     -- how many people reacted (vb&t, mijndak logged in)
            price_max       INTEGER,                     -- top of the price range (new-build projects)
            note            TEXT,                        -- extra line on the card (new-build projects)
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
        for col in ("position INTEGER", "segment TEXT", "reactions INTEGER", "price_max INTEGER", "note TEXT"):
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


# 10 minutes by bike from Amsterdam Centraal, Sloterdijk, Lelylaan or Zuid: one polygon per station, computed
# once with the Valhalla isochrone API (see README, "Near a station"); the map can use it instead of the box.
STATION_AREAS = os.path.join(HERE, "stations_10min.geojson")
_station_areas = None


def _in_ring(x, y, ring):
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def near_station(lat, lng):
    """The station whose 10-minute cycling area holds this point, or None."""
    global _station_areas
    if _station_areas is None:
        try:
            with open(STATION_AREAS) as f:
                _station_areas = json.load(f)["features"]
        except (OSError, ValueError, KeyError):
            _station_areas = []
    if lat is None or lng is None:
        return None
    for feat in _station_areas:
        g = feat["geometry"]
        for poly in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
            if _in_ring(lng, lat, poly[0]) and not any(_in_ring(lng, lat, hole) for hole in poly[1:]):
                return feat["properties"]["station"]
    return None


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
                "reactions": h.get("interestedParties"),  # "N geïnteresseerden" on the site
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
            "react_link": url,         # "Direct inschrijven" needs a hurenbij.vesteda.com login
            "image": item.get("imageBig") or item.get("imageSmall") or None,
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())

def _bpd_field(text, label):
    """A value from the listing page's "Kenmerken" table: <th>Label</th><td>value</td> (tags stripped)."""
    m = re.search(r">\s*" + re.escape(label) + r"\s*<.*?<td[^>]*>(.*?)</td>", text, re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""


def scrape_bpd():
    """BPD Woningfonds (hurenbij.bpdwoningfonds.nl, run by MVGM like ikwilhuren.nu, whose map feed leaves these
    listings out): every listing in the country is on the one /aanbod/ page, without coordinates, so the
    listing page is fetched for each listing that passes the city and price filters."""
    page = get_text(BPD_LIST)
    cards = re.split(r'(?=<div class="card card-result-list)', page)[1:]
    total = re.search(r"(\d+) resultaten", page)
    if not cards or (total and int(total.group(1)) > len(cards)):
        raise RuntimeError(f"bpd: {len(cards)} cards for {total.group(1) if total else '?'} results, "
                           "the page layout changed or it is paginated now")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    text = lambda m: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))).strip() if m else ""
    for card in cards:
        link = re.search(r'href="(/object/([0-9a-f]+)/)"', card)
        if not link:
            continue
        label = text(re.search(r'card-image-label">(.*?)</div>', card, re.S))
        street = text(re.search(r'stretched-link"\s+href="[^"]+">(.*?)</a>', card, re.S))
        city = text(re.search(r'card-text">(.*?)</div>', card, re.S))
        price = _int(text(re.search(r'object-price.*?class="value[^"]*">(.*?)</span>', card, re.S)))  # "1.073,-"
        if (city.lower() != FILTER["city"].lower() or price is None
                or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        url = BPD_BASE + link.group(1)
        time.sleep(0.5)  # be polite
        detail = get_text(url)
        # Rooms: "3-K Flatwoning" = 3 rooms; other types ("Hoekwoning", "Flat") only list bedrooms
        kind, bedrooms = _bpd_field(detail, "Woningsoort"), _int(_bpd_field(detail, "Slaapkamers"))
        k = re.match(r"(\d+)-K\b", kind)
        rooms = int(k.group(1)) if k else (bedrooms + 1 if bedrooms else 0)
        if rooms < MIN_ROOMS:
            skipped += 1
            continue
        lat = re.search(r'data-lat="([\d.]+)"', detail)
        lng = re.search(r'data-lng="([\d.]+)"', detail)
        lat, lng = (float(lat.group(1)), float(lng.group(1))) if lat and lng else (None, None)
        if not in_bbox(lat, lng, bbox):
            outside += 1
        reactions = re.search(r"(\d+)x bezichtigingen aangevraagd", detail) or \
            re.search(r"(\d+)x bezichtigingen aangevraagd", card)
        image = re.search(r'\ssrc="([^"]+)"', card)
        woning_id = "bpd-" + link.group(2)
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{street}, {city}",
            "price": price,
            "service_charges": _int(_bpd_field(detail, "Servicekosten")),
            "rooms": rooms,
            "surface": _int(text(re.search(r'object-area.*?class="value[^"]*">(.*?)</span>', card, re.S))),
            # "Verhuurd onder voorbehoud" / "Gereserveerd": a tenant has already been chosen
            "status": "rentinuse" if label in BPD_RENTED else "available",
            "available": _nmg_date(_bpd_field(detail, "Beschikbaar per")),   # "1 januari 2027" / "Per direct"
            "link": url,
            "react_link": url,  # requesting a viewing needs a login on hurenbij.bpdwoningfonds.nl
            "image": urllib.parse.urljoin(BPD_BASE, image.group(1)) if image else None,
            "lat": lat,
            "lng": lng,
            "reactions": int(reactions.group(1)) if reactions else None,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


def scrape_bou():
    """Wonen bij Bouwinvest: the huuraanbod page's JSON API (/api/search, 7 per page). "ProjectProperty" items
    are homes; "Project" items are the complexes they are in (all existing buildings), skipped."""
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    page, last = 1, 1
    while page <= last:
        req = urllib.request.Request(BOU_SEARCH + "?" + urllib.parse.urlencode({"query": FILTER["city"], "page": page}),
                                     headers={"User-Agent": "Mozilla/5.0 (listing-map)", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        if "data" not in data or "meta" not in data:
            raise RuntimeError(f"bouwinvest: unexpected answer ({str(data)[:200]})")
        last = data["meta"].get("last_page") or 1
        for item in data["data"]:
            if item.get("class") != "ProjectProperty":
                continue
            prices, props = item.get("price") or {}, item.get("properties") or {}
            city = (item.get("address") or {}).get("city") or ""
            price = prices.get("price") if prices.get("on_request") != "ja" else None
            rooms = props.get("total_rooms") or 0   # 0 = not filled in: skipped like a too small home
            if (city.lower() != FILTER["city"].lower() or rooms < MIN_ROOMS or not price
                    or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
                skipped += 1
                continue
            coords = item.get("coordinates") or {}
            lat, lng = coords.get("latitude") or None, coords.get("longitude") or None
            if not in_bbox(lat, lng, bbox):
                outside += 1
            label = (item.get("labels") or {}).get("stickerbar") or ""
            image = ((item.get("images") or {}).get("main") or [None])[0]
            woning_id = f"bou-{item['id']}"
            listings[woning_id] = {
                "woning_id": woning_id,
                "address": f"{item['name']}, {city}",
                "price": price,
                "service_charges": prices.get("service_cost"),
                "rooms": rooms,
                "surface": (item.get("sizes") or {}).get("surface") or None,
                "status": "option" if label == "Onder optie" else "available",
                "available": None,   # only "Per direct beschikbaar" labels, no dates
                "link": item["url"],
                "react_link": item["url"],   # reacting needs a wonenbijbouwinvest.nl account
                "image": image,
                "lat": lat,
                "lng": lng,
                "reactions": props.get("total_interested"),
            }
        page += 1
        if page <= last:
            time.sleep(0.5)  # be polite
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


def _strip(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


def scrape_nia():
    """nieuwbouw-in-amsterdam.nl: new-build projects with rental homes, one server-rendered page with the
    coordinates on each card. A project is stored as one "listing": price = the lowest rent, price_max = the
    highest, note = homes / sizes / dates. "Beschikbaar aanbod: N" -> available (you can sign up now),
    "Toekomstig aanbod" -> upcoming. Projects from the partner sites (Diemen, Zaanstad, ...) are skipped."""
    page = get_text(NIA_LIST)
    cards = re.split(r'(?=<a class="card card-project)', page)[1:]
    if not cards:
        raise RuntimeError("nieuwbouw-in-amsterdam.nl: no project cards found, the page layout changed")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    lo, hi = FILTER["priceRental"]["min"], FILTER["priceRental"]["max"]
    for card in cards:
        card = card.split("</a>", 1)[0]
        link = re.search(r'href="([^"]+)"', card)
        pid = re.search(r'data-pid="(\d+)"', card)
        title = re.search(r'card-title">(.*?)</h4>', card, re.S)
        if not link or not pid or not title:
            continue
        texts = [_strip(t) for t in re.findall(r'<p class="card-text[^"]*">(.*?)</p>', card, re.S)]
        place = texts[0] if texts else ""                  # "Amsterdam > IJburg > Strandeiland"
        city = place.split(">")[0].strip()
        price_text = next((t for t in texts if "€" in t or "n.n.b" in t), "")   # "€ 1.600,- tot € 2.800,- p.m."
        prices = [_int(p) for p in re.findall(r"€\s*([\d.]+)", price_text)]
        offer = next((t for t in texts if "aanbod" in t.lower()), "")           # "Beschikbaar aanbod: 41"
        if (link.group(1).startswith("http") or city.lower() != FILTER["city"].lower()
                or (prices and (min(prices) > hi or max(prices) < lo))):
            skipped += 1   # partner site (other town), or the whole price range is outside ours
            continue
        feats = {re.search(r'title="([^"]+)"', li).group(1): _strip(li)
                 for li in re.findall(r'<li class="list-inline-item">(.*?)</li>', card, re.S) if 'title="' in li}
        try:
            lat, lng = float(re.search(r'data-posy="([\d.]+)"', card).group(1)), \
                       float(re.search(r'data-posx="([\d.]+)"', card).group(1))
        except (AttributeError, ValueError):
            lat = lng = None
        if not in_bbox(lat, lng, bbox):
            outside += 1
        homes, district = feats.get("Aantal huurwoningen"), " > ".join(p.strip() for p in place.split(">")[1:])
        when = next((v for k, v in feats.items() if re.match(r"(Oplevering|Verhuur|Bouw|Voorverkoop|Verkoop)", k)), "")
        note = " · ".join(x for x in (
            "Nieuwbouwproject", district, f"{homes} huurwoningen" if homes else "",
            feats.get("Woonoppervlak", "").replace("m 2", "m²"), when, offer or "") if x)
        image = re.search(r'<img src="([^"]+)"', card)
        url = urllib.parse.urljoin(NIA_BASE, link.group(1))
        woning_id = "nia-" + pid.group(1)
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{_strip(title.group(1))}, {city}",
            "price": min(prices) if prices else None,
            "price_max": max(prices) if len(prices) > 1 else None,
            "service_charges": None,
            "rooms": None,   # a project has many home types
            "surface": None,
            "status": "available" if offer.lower().startswith("beschikbaar") else "upcoming",
            "available": None,
            "link": url,
            "react_link": url,  # the project page links to the project's own sign-up site
            "image": image.group(1) if image else None,
            "lat": lat,
            "lng": lng,
            "note": note,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


def scrape_hei():
    """Heimstaden: every Dutch listing is a card on /nl/huurwoningen/ (the search filters them in the browser),
    with its coordinates, so one GET is enough."""
    page = get_text(HEI_LIST)
    if "object-search__results-list" not in page:
        raise RuntimeError("heimstaden: results list not found, the page layout changed")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for card in re.split(r'(?=<div class="object-card[ "])', page)[1:]:
        oid = re.search(r'data-object-id="([0-9a-f-]+)"', card)
        link = re.search(r'<a href="(https://heimstaden\.com/nl/huurwoningen/[^"]+)"', card)
        if not oid or not link:
            continue
        field = lambda cls: _strip((re.search(r'class="object-card__' + cls + r'">(.*?)</', card, re.S) or [None, ""])[1])
        city = field("location").split("/")[0].strip()          # "Amsterdam / Amsterdam"
        price = _int(field("data-prize"))                          # "1.400 euro/maand"
        rooms = _int(field("data-rooms")) or 0
        if (city.lower() != FILTER["city"].lower() or rooms < MIN_ROOMS or price is None
                or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        try:
            lat, lng = float(re.search(r'data-latitude="([\d.]+)"', card).group(1)), \
                       float(re.search(r'data-longitude="([\d.]+)"', card).group(1))
        except (AttributeError, ValueError):
            lat = lng = None
        if not in_bbox(lat, lng, bbox):
            outside += 1
        avail = field("availability")                              # "Beschikbaar Direct" / a date
        date = re.search(r"(\d{2})-(\d{2})-(\d{4})", avail)
        image = re.search(r'class="object-card__photo" src="([^"]+)"', card)
        woning_id = "hei-" + oid.group(1)
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{field('address')}, {city}",
            "price": price,
            "service_charges": None,
            "rooms": rooms,
            "surface": _int(field("data-size")),
            "status": "available",   # only listings that are for rent are shown
            "available": f"{date.group(3)}-{date.group(2)}-{date.group(1)}" if date else _nmg_date(avail),
            "link": link.group(1),
            "react_link": link.group(1),   # "Bezichtiging aanvragen" on the listing page
            "image": image.group(1) if image else None,
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


_geocoded = {}   # (postcode, house number) -> (lat, lng), so every address is looked up once per server run


def geocode(postcode, number):
    """Coordinates of a Dutch address from PDOK (Kadaster), or (None, None). A failed lookup is tried again next time."""
    key = ((postcode or "").replace(" ", "").upper(), str(number or "").strip())
    if not re.fullmatch(r"\d{4}[A-Z]{2}", key[0]) or not key[1].isdigit():
        return None, None
    if key not in _geocoded:
        query = urllib.parse.urlencode([("q", "*"), ("fq", "type:adres"), ("fq", f"postcode:{key[0]}"),
                                        ("fq", f"huisnummer:{key[1]}"), ("rows", 1), ("fl", "centroide_ll")])
        try:
            docs = json.loads(get_text(f"{PDOK_SEARCH}?{query}"))["response"]["docs"]
            lng, lat = re.match(r"POINT\(([\d.]+) ([\d.]+)\)", docs[0]["centroide_ll"]).groups()
        except (OSError, ValueError, KeyError, IndexError, AttributeError) as e:
            print(f"  geocoding {key[0]} {key[1]} failed: {e!r}")
            return None, None
        _geocoded[key] = float(lat), float(lng)
    return _geocoded[key]


def scrape_liv():
    """LIV residential: the search page asks a Meilisearch index, with the public key in its HTML, for every Dutch
    listing in one request. Many listings have no coordinates; those are looked up by address."""
    page = get_text(LIV_LIST)
    conf = [re.search(attr + r'="([^"]+)"', page) for attr in ("meilisearch-index", r"\bhost", "api-key")]
    if not all(conf):
        raise RuntimeError("liv residential: search settings not found, the page layout changed")
    index, host, key = (m.group(1) for m in conf)
    req = urllib.request.Request(f"{host}/indexes/{index}/search", data=json.dumps({"q": "", "limit": 1000}).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                                          "User-Agent": "Mozilla/5.0 (listing-map)"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        hits = json.load(r).get("hits")
    if not hits:
        raise RuntimeError("liv residential: the search index returned no listings")
    bbox, listings, outside, skipped = get_bbox(), {}, 0, 0
    for h in hits:
        city, price, rooms = h.get("city") or "", h.get("price"), h.get("rooms") or 0
        if (city.lower() != FILTER["city"].lower() or rooms < MIN_ROOMS or not price
                or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        try:
            lat, lng = float(h["lat"]), float(h["lng"])
        except (KeyError, TypeError, ValueError):
            lat, lng = geocode(h.get("postal_code"), h.get("house_number"))
        if not in_bbox(lat, lng, bbox):
            outside += 1
        # "August Allebéplein 107  1062AB Amsterdam" / "Joris Ivensplein 80, Amsterdam" -> the street part
        street = re.sub(r"[,\s]+(\d{4}\s?[A-Z]{2}\s+)?" + re.escape(city) + r"\s*$", "", h["address"])
        avail = h.get("available_at")   # midnight Dutch time in UTC: "2026-11-30T23:00:00.000000Z" = 1 December
        link = f"{LIV_LIST}/{h['city_slug']}/{h['area_slug']}/{h['slug']}"
        woning_id = f"liv-{h['id']}"
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": f"{street}, {city}",
            "price": price,
            "service_charges": None,   # only on the listing page
            "rooms": rooms,
            "surface": h.get("surface") or None,
            "status": "option" if h.get("status") in LIV_OPTION else "available",
            "available": ((datetime.strptime(avail[:19], "%Y-%m-%dT%H:%M:%S") + timedelta(hours=2)).strftime("%Y-%m-%d")
                          if avail else None),
            "link": link,
            "react_link": link,   # "Bezichtiging aanvragen" on the listing page, no login
            "image": h.get("card_cover_url"),
            "lat": lat,
            "lng": lng,
        }
    print(f"  {len(listings)} matching ({len(listings) - outside} inside the box, {outside} outside), "
          f"{skipped} skipped by the filters")
    return list(listings.values())


def scrape_vhb():
    """Verhuurtbeter.nl: every listing is a card on /aanbod (the filters run in the browser), with its
    coordinates, so one GET is enough."""
    page = get_text(VHB_LIST)
    cards = re.split(r'(?=<div class="[^"]*\bobject-item\b)', page)[1:]
    if 'id="objectItems"' not in page or not cards:
        raise RuntimeError("verhuurtbeter: listing cards not found, the page layout changed")
    bbox, listings, outside, skipped, parsed = get_bbox(), {}, 0, 0, 0
    for card in cards:
        field = lambda pattern: _strip((re.search(pattern, card, re.S) or [None, ""])[1])
        oid, url, cents = field(r'data-object-id="(\d+)"'), field(r'data-url="([^"]+)"'), field(r'data-price="(\d+)"')
        city = field(r'class="filter-plaats">(.*?)</div>')
        if not (oid and url and city):
            continue
        parsed += 1
        price = round(int(cents) / 100) if cents else None
        rooms = _int(field(r'f-rooms">(.*?)</li>')) or 0       # "3 Kamers"
        if (city.lower() != FILTER["city"].lower() or rooms < MIN_ROOMS or not price
                or not (FILTER["priceRental"]["min"] <= price <= FILTER["priceRental"]["max"])):
            skipped += 1
            continue
        try:
            lat, lng = float(field(r'class="filter-lat">(.*?)</div>')), float(field(r'class="filter-lng">(.*?)</div>'))
        except ValueError:
            lat = lng = None
        if not in_bbox(lat, lng, bbox):
            outside += 1
        image = re.search(r'<img[^>]*\bsrc="([^"]+)"', card)
        woning_id = "vhb-" + oid
        listings[woning_id] = {
            "woning_id": woning_id,
            "address": field(r'class="filter-adres">(.*?)</div>') + ", " + city,
            "price": price,
            "service_charges": None,   # only on the listing page
            "rooms": rooms,
            "surface": _int(field(r'f-surface">(.*?)</li>')),   # "71,08 m²"
            "status": "option" if "object-onder-optie" in card else "available",
            "available": _nmg_date(field(r'f-available">(.*?)</li>')),   # "8 januari 2027" / "Per direct"
            "link": urllib.parse.urljoin(VHB_BASE, url),
            "react_link": urllib.parse.urljoin(VHB_BASE, url),
            "image": urllib.parse.urljoin(VHB_BASE, image.group(1)) if image else None,
            "lat": lat,
            "lng": lng,
            "reactions": _int(field(r'class="interesse-count">(.*?)</span>')),   # "Getoonde interesse"
        }
    if not parsed:
        raise RuntimeError("verhuurtbeter: no card could be read, the page layout changed")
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
            # logged in only (0 logged out): how many reacted, also for lottery listings without a position
            "reactions": int(item.get("AantalReactiesOpPublicatie") or 0) or None,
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
BROWSER_HEADERS = {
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


def browser_request(url, data=None, referer=None):
    """GET (or POST form data) with the session cookies; returns (final_url, html)."""
    op = session_opener()
    headers = dict(BROWSER_HEADERS, **({"Referer": referer} if referer else {}))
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
    url, page = browser_request(VDL_BASE + "/auth/connect/", referer=referer)
    if "auth.eye-move.nl" not in url:
        return  # the login server still knew us and sent us straight back
    form = re.search(r'<form action="" method="post">(.*?)</form>', page, re.S)
    if not form:
        raise VdlError(f"login page not recognised ({url})")
    fields = dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form.group(1)))
    fields = {k: html.unescape(v) for k, v in fields.items()}
    fields.update({"InputModel.Username": username, "InputModel.Password": password})
    url, page = browser_request(url, data=fields, referer=url)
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
        _, page = browser_request(url)
        if VDL_LOGGED_OUT in page:
            vdl_login(url)
            _, page = browser_request(url)
            if VDL_LOGGED_OUT in page:
                raise VdlError("still not logged in after logging in")
        if not VDL_ADD_BUTTON.search(page):
            return "already in your IDD account (no add button)"
        _, page = browser_request(url, data={"save": "1"}, referer=url)
        if VDL_LOGGED_OUT in page:
            raise VdlError("logged out while reacting")
        if VDL_ADD_BUTTON.search(page):
            raise VdlError("the add button is still there after submitting; check the listing page")
        return "added to your IDD account"


# ---------------------------------------------------------------- vb&t: accept a candidacy (from an email)
# When we are a selected candidate, vb&t mails "Ben je nog steeds geïnteresseerd in <street> te <city>?"
# with a link to the dossier page, where each candidacy has "accepteren" / "afwijzen" buttons.
# The dossier logs in at auth.eye-move.nl (as Van der Linden, tenant VBTH) with the "vbt" username/password
# from the secrets; the login ends in a form_post page (code + id_token) that a browser submits by script,
# so vbt_login() posts it itself. The page is ASP.NET WebForms: the accept button is a submit button or a
# __doPostBack link, sent back with the form's hidden fields (__VIEWSTATE, __EVENTVALIDATION, ...).
# The page before and after clicking is saved as vbt_options*.html (gitignored) to debug a changed layout.
VBT_DOSSIER = "https://vbth.eye-move.nl/dossier/HuizenLijstKoopHuur.aspx"
VBT_HOST = "vbth.eye-move.nl"
VBT_ACCEPT = re.compile(r"accept", re.I)
VBT_REJECT = re.compile(r"afwijz|weiger|reject|declin", re.I)
POSTBACK = re.compile(r"""(?:__doPostBack\(|WebForm_PostBackOptions\()\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]*)['"]""")
vbt_lock = threading.Lock()


class VbtError(Exception):
    pass


class PageParser(html.parser.HTMLParser):
    """Forms, their fields and the clickable elements (buttons, links) of a page."""
    CLICKABLE = {"button", "a"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.fields, self.clicks = [], [], []
        self.open, self.select = None, None

    def handle_starttag(self, tag, attrs):
        a = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self.forms.append({"action": a.get("action", ""), "method": a.get("method", "get").lower()})
            return
        form = len(self.forms) - 1
        if tag == "input":
            t = a.get("type", "text").lower()
            el = {"form": form, "tag": tag, "type": t, "name": a.get("name"), "value": a.get("value", ""),
                  "checked": "checked" in a, "attrs": a, "label": a.get("value", "")}
            if t in ("submit", "button", "image"):
                self.click(el)
            else:
                self.fields.append(el)
        elif tag in ("textarea", "select"):
            el = {"form": form, "tag": tag, "type": tag, "name": a.get("name"), "value": "", "checked": True}
            self.fields.append(el)
            self.select = el
        elif tag == "option" and self.select is not None:
            if "selected" in a or not self.select.get("has_option"):
                self.select["value"] = a.get("value", "")
                self.select["has_option"] = True
        elif tag in self.CLICKABLE:
            self.open = {"form": form, "tag": tag, "type": a.get("type", "submit").lower(), "name": a.get("name"),
                         "value": a.get("value", ""), "attrs": a, "label": ""}

    def handle_endtag(self, tag):
        if tag in ("select", "textarea"):
            self.select = None
        if self.open and tag == self.open["tag"]:
            self.click(self.open)
            self.open = None

    def handle_data(self, data):
        if self.open:
            self.open["label"] += data
        elif self.select and self.select["tag"] == "textarea":
            self.select["value"] += data

    def click(self, el):
        a = el["attrs"]
        pb = POSTBACK.search(a.get("href", "") + " " + a.get("onclick", ""))
        el["postback"] = pb.groups() if pb else None
        el["label"] = " ".join(el["label"].split())
        self.clicks.append(el)


def vbt_get(url, data=None, referer=None):
    """browser_request that also submits auth.eye-move.nl's form_post page back to vb&t (as its script would)."""
    url, page = browser_request(url, data=data, referer=referer)
    for _ in range(3):
        # IdentityServer writes this page with single quotes: <form method='post' action='https://...'>
        form = re.search(r'<form[^>]*action=["\'](https://' + re.escape(VBT_HOST) + r'/[^"\']*)["\'][^>]*>(.*?)</form>',
                         page, re.S | re.I)
        if not form or "id_token" not in form.group(2):
            break
        fields = {html.unescape(k): html.unescape(v) for k, v in
                  re.findall(r'<input[^>]*name=["\']([^"\']+)["\'][^>]*value=["\']([^"\']*)["\']', form.group(2))}
        url, page = browser_request(html.unescape(form.group(1)), data=fields, referer=url)
    return url, page


def vbt_logged_out(url):
    u = urllib.parse.urlparse(url)
    return u.hostname != VBT_HOST or u.path.lower().startswith("/login")


def vbt_login(url, page):
    """Log in on the auth.eye-move.nl page we were sent to; returns the (url, page) we end up on."""
    conf = load_secret("vbt", "username")
    if not conf or not conf.get("password"):
        raise VbtError('not configured: fill in "vbt" username and password with ./secrets.sh edit')
    form = re.search(r'<form action="" method="post">(.*?)</form>', page, re.S)
    if "auth.eye-move.nl" not in url or not form:
        raise VbtError(f"login page not recognised ({url})")
    fields = {k: html.unescape(v) for k, v in
              re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form.group(1))}
    fields.update({"InputModel.Username": conf["username"], "InputModel.Password": conf["password"]})
    url, page = vbt_get(url, data=fields, referer=url)
    if vbt_logged_out(url):
        err = re.search(r'class="[^"]*(?:validation-summary-errors|text-danger)[^"]*"[^>]*>(.*?)</', page, re.S)
        msg = html.unescape(re.sub(r"<[^>]+>", "", err.group(1))).strip() if err else ""
        raise VbtError("login failed" + (f": {msg}" if msg else f" (ended on {url}; check the vbt login)"))
    print("  logged in to vb&t")
    return url, page


def save_debug(name, page):
    old = os.umask(0o077)
    try:
        with open(os.path.join(HERE, name), "w", encoding="utf-8") as f:
            f.write(page)
    finally:
        os.umask(old)


def vbt_dossier(url=VBT_DOSSIER):
    url, page = vbt_get(url)
    if vbt_logged_out(url):
        url, page = vbt_login(url, page)
        if urllib.parse.urlparse(url).path.lower() != urllib.parse.urlparse(VBT_DOSSIER).path.lower():
            url, page = vbt_get(VBT_DOSSIER)
        if vbt_logged_out(url):
            raise VbtError(f"still not logged in after logging in ({url})")
    return url, page


def vbt_accept_buttons(page):
    p = PageParser()
    p.feed(page)
    buttons = [c for c in p.clicks
               if VBT_ACCEPT.search(" ".join((c["label"], c["value"], c["name"] or "", c["attrs"].get("id", ""))))
               and not VBT_REJECT.search(c["label"] + " " + c["value"])]
    return p, buttons


def submit_click(p, button, url):
    """The form data a browser posts when `button` is clicked; returns (action url, data)."""
    form = p.forms[button["form"]] if button["form"] >= 0 else None
    if form is None:
        raise VbtError("the accept button is not inside a form")
    data = []
    for f in p.fields:
        if f["form"] != button["form"] or not f["name"] or f["type"] in ("file", "reset"):
            continue
        if f["type"] in ("checkbox", "radio") and not f["checked"]:
            continue
        data.append((f["name"], f["value"]))
    if button["postback"]:
        target, arg = button["postback"]
        data = [(k, v) for k, v in data if k not in ("__EVENTTARGET", "__EVENTARGUMENT")]
        data += [("__EVENTTARGET", target), ("__EVENTARGUMENT", arg)]
    elif button["tag"] == "a":
        raise VbtError(f"the accept link is not a postback ({button['attrs'].get('href')})")
    elif button["name"]:
        if button["type"] == "image":
            data += [(button["name"] + ".x", "1"), (button["name"] + ".y", "1")]
        else:
            data.append((button["name"], button["value"]))
    action = urllib.parse.urljoin(url, html.unescape(form["action"]) or url)
    return action, data


def vbt_accept(url=VBT_DOSSIER, dry_run=False):
    """Click every "accepteren" button on the dossier page (we only react to homes we want, so any
    candidacy may be accepted), including a confirmation step's new one. Returns a message."""
    with vbt_lock:
        url, page = vbt_dossier(url.split("#")[0])
        save_debug("vbt_options.html", page)
        p, buttons = vbt_accept_buttons(page)
        if not buttons:
            raise VbtError("no accept button on the dossier page (already answered, or the layout changed: "
                           "see vbt_options.html)")
        if dry_run:
            return "would click " + ", ".join(vbt_button_name(b) for b in buttons)
        clicked = []
        for _ in range(5):
            button = buttons[0]
            action, data = submit_click(p, button, url)
            url, page = vbt_get(action, data=data, referer=url)  # data: list of pairs (keeps duplicate names)
            save_debug("vbt_options_after.html", page)
            clicked.append(vbt_button_name(button))
            if vbt_logged_out(url):
                raise VbtError("logged out while accepting")
            p, buttons = vbt_accept_buttons(page)
            if any(vbt_same_button(b, button) for b in buttons):
                raise VbtError(f"clicked {', '.join(clicked)}, but that button is still there; check the dossier")
            if not buttons:
                return "geaccepteerd (" + ", then ".join(clicked) + ")"
        raise VbtError(f"clicked {', '.join(clicked)}, but there are still accept buttons; check the dossier")


def vbt_button_name(b):
    return f"'{b['label'] or b['value']}'"


def vbt_same_button(a, b):
    return (a["postback"], a["name"], a["label"]) == (b["postback"], b["name"], b["label"])


def vbt_interest_mail(msg):
    """Mail rule action for "Ben je nog steeds geïnteresseerd in <street> te <city>?"."""
    # Only ever open vb&t's own dossier page, whatever the email links to
    link = next((u for u in mail_links(msg) if urllib.parse.urlparse(u).hostname == VBT_HOST
                 and "/dossier/" in u.lower()), VBT_DOSSIER)
    try:
        result = "✅ " + vbt_accept(link)
    except (VbtError, OSError) as e:
        result = f"❌ niet geaccepteerd: {e}\nDoe het zelf"
    return f"{result}\n{link}"


# ---------------------------------------------------------------- ikwilhuren.nu and Vesteda: request a viewing
# Both run on MVGM's platform (same login form). Logged in, the request page is one form with four tabs (on
# ikwilhuren.nu: naw, woonwerk, documenten, verklaring), prefilled from the account. It is posted once, as the last
# tab's "Verstuur formulier" does, with our remarks ("remarks" in the site's section of the secrets) in "Eventuele
# opmerkingen". The documents already on file are hidden fields; the empty file inputs with the same names are left
# out. Other homes in the same complex ("objvergelijkbaar[]") are never ticked: the number of requests is limited.
# The account's overview (last field of MVGM_SITES) shows "Aanvraag wijzigen" for a home that was requested: such a
# request is never changed, and it is how a sent request is confirmed. Opening the form may list the home there as
# "Interesse". Vesteda's form ends with a declaration ("akkoord_a"), only ticked with "agree": true in the secrets.
# The form and the answer are saved as <src>_form.html / <src>_result.html (gitignored, personal data).
MVGM_SITES = {"ikw": ("ikwilhuren.nu", IKW_BASE, IKW_BASE + "/bezichtigingsaanvraag/{}/", IKW_BASE + "/mijnwoning/"),
              "ves": ("Vesteda", VES_HIRE, VES_HIRE + "/aanvraag/{}/", VES_HIRE + "/")}
MVGM_SEND = "Verstuur formulier"
mvgm_lock = threading.Lock()


class MvgmError(Exception):
    pass


def parse_page(page):
    p = PageParser()
    p.feed(page)
    return p


def mvgm_open(src, url):
    """GET a page that needs the login; logs in when the session has expired."""
    name, base = MVGM_SITES[src][:2]
    final, page = browser_request(url)
    if 'id="frmLogin"' not in page:
        return final, page
    conf = load_secret(src, "username")
    if not conf or not conf.get("password"):
        raise MvgmError(f'not configured: fill in "{src}" username and password with ./secrets.sh edit')
    p = parse_page(page)
    form = next((f["form"] for f in p.fields if f["name"] == "txtWachtwoord"), None)
    if form is None:
        raise MvgmError("login form not recognised")
    data = {f["name"]: f["value"] for f in p.fields if f["form"] == form and f["name"]}
    data.update({"txtEmail": conf["username"], "txtWachtwoord": conf["password"]})
    browser_request(base + "/login", data=data, referer=final)
    final, page = browser_request(url)
    if 'id="frmLogin"' in page:
        raise MvgmError(f"login failed (check the {src} username/password: ./secrets.sh edit)")
    print(f"  logged in to {name}")
    return final, page


def mvgm_uuid(src, link):
    """The listing's id on the request site: the end of ikwilhuren.nu's link; on Vesteda's listing page."""
    if src == "ikw":
        m = re.search(r"([0-9a-f]{32})/?$", link)
    else:
        m = re.search(re.escape(VES_HIRE) + r"/\?p\[\]=([0-9a-f]{32})", get_text(link))
    if not m:
        raise MvgmError("no request link on the listing (no longer available, or a changed layout)")
    return m.group(1)


def mvgm_requested(src, uuid):
    """Whether the account's overview lists a viewing request for this home ("Aanvraag wijzigen")."""
    _, page = mvgm_open(src, MVGM_SITES[src][3])
    if "/logout" not in page and "Uitloggen" not in page:
        raise MvgmError("the account's overview was not recognised")
    return any(uuid in c["attrs"].get("href", "") and c["label"] == "Aanvraag wijzigen" for c in parse_page(page).clicks)


def mvgm_react(woning_id, dry_run=False):
    """Request a viewing on ikwilhuren.nu or Vesteda. Returns a short message; raises MvgmError."""
    with db() as con:
        row = con.execute("SELECT link, source FROM listings WHERE woning_id=?", (woning_id,)).fetchone()
    if not row or row["source"] not in MVGM_SITES:
        raise MvgmError(f"unknown ikwilhuren.nu / Vesteda listing {woning_id}")
    src = row["source"]
    name, base, request_url, overview = MVGM_SITES[src]
    remarks = (load_secret(src, "remarks") or {}).get("remarks")
    if not remarks:
        raise MvgmError(f'not configured: fill in "remarks" in the "{src}" section with ./secrets.sh edit')
    agree = (load_secret(src, "agree") or {}).get("agree") is True
    with mvgm_lock:
        uuid = mvgm_uuid(src, row["link"])
        if mvgm_requested(src, uuid):
            return f"already requested on {name}"
        url, page = mvgm_open(src, request_url.format(uuid))
        save_debug(f"{src}_form.html", page)
        p = parse_page(page)
        button = next((c for c in p.clicks if MVGM_SEND in (c["label"], c["value"])), None)
        box = next((f for f in p.fields if f["name"] == "AlgemeneOpmerking"), None)
        tab = next((f for f in p.fields if f["name"] == "curtab"), None)
        if not (button and box and tab and button["form"] == box["form"] == tab["form"] >= 0):
            raise MvgmError("nothing sent, request form not found (already requested, no longer available, or a changed layout)")
        for f in p.fields:   # a statement to agree to ("Ja, ik verklaar ..."): only with the user's own "agree"
            if f["form"] == box["form"] and f["type"] == "checkbox" and not f["checked"] and (
                    "required" in f["attrs"] or (f["name"] or "").startswith("akkoord")):
                if not (agree and f["name"] == "akkoord_a"):
                    raise MvgmError(f"nothing sent, the form has a box you must agree to ({f['name']}): "
                                    f'tick it on the site, or set "agree": true in the "{src}" secrets')
                f["checked"] = True
        box["value"], tab["value"] = remarks, "verklaring"
        try:
            action, data = submit_click(p, button, url)
        except VbtError as e:
            raise MvgmError(str(e)) from None
        if urllib.parse.urlparse(action).netloc != urllib.parse.urlparse(base).netloc:
            raise MvgmError(f"nothing sent, the form posts to another site ({action})")
        data = [(k, v) for k, v in data if k != "objvergelijkbaar[]"]
        if dry_run:
            return (f"would post {len(data)} fields to {action}; filled in: "
                    + ", ".join(dict.fromkeys(k for k, v in data if v and k != "_token")))
        url, page = browser_request(action, data=data, referer=url)
        save_debug(f"{src}_result.html", page)
        if not mvgm_requested(src, uuid):
            raise MvgmError(f"sent, but {name} does not list the request: check it there")
    return f"viewing requested on {name}"


SCRAPERS = {"vbt": ("vbtverhuurmakelaars.nl", scrape_vbt), "vdl": ("vanderlinden.nl", scrape_vdl),
            "nmg": ("nmgwonen.nl", scrape_nmg), "ikw": ("ikwilhuren.nu", scrape_ikw),
            "md": ("amsterdam.mijndak.nl", scrape_md), "ves": ("vesteda.com", scrape_ves),
            "bpd": ("hurenbij.bpdwoningfonds.nl", scrape_bpd), "bou": ("wonenbijbouwinvest.nl", scrape_bou),
            "nia": ("nieuwbouw-in-amsterdam.nl", scrape_nia), "hei": ("heimstaden.com", scrape_hei),
            "liv": ("livresidential.nl", scrape_liv), "vhb": ("verhuurtbeter.nl", scrape_vhb)}


def store(source, listings):
    ts = now()
    with db_lock, db() as con:
        # The first scrape of a source is the baseline: those listings are never "new"
        first_run = con.execute("SELECT COUNT(*) FROM scrapes WHERE source=?", (source,)).fetchone()[0] == 0
        known = {r[0] for r in con.execute("SELECT woning_id FROM listings")}
        added, new = 0, []
        for l in listings:
            l = {"position": None, "segment": None, "reactions": None, "price_max": None, "note": None, **l}
            if l["woning_id"] in known:
                con.execute("""UPDATE listings SET address=:address, price=:price, service_charges=:service_charges,
                               rooms=:rooms, surface=:surface, status=:status, available=:available, link=:link,
                               react_link=:react_link, image=:image, lat=:lat, lng=:lng, position=:position,
                               segment=:segment, reactions=:reactions, price_max=:price_max, note=:note, last_seen=:ts, active=1, source=:source WHERE woning_id=:woning_id""",
                            {**l, "ts": ts, "source": source})
            else:
                added += 1
                con.execute("""INSERT INTO listings (woning_id, address, price, service_charges, rooms, surface,
                               status, available, link, react_link, image, lat, lng, position, segment,
                               reactions, price_max, note, first_seen, last_seen, active, baseline, source)
                               VALUES (:woning_id, :address, :price, :service_charges, :rooms, :surface, :status,
                               :available, :link, :react_link, :image, :lat, :lng, :position, :segment,
                               :reactions, :price_max, :note, :ts, :ts, 1, :baseline, :source)""",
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
                "md": "mijndak", "ves": "Vesteda", "bpd": "BPD Woningfonds",
                "bou": "Bouwinvest", "nia": "Nieuwbouw Amsterdam", "hei": "Heimstaden",
                "liv": "LIV residential", "vhb": "Verhuurtbeter.nl"}
signal_lock = threading.Lock()
telegram_lock = threading.Lock()


def notify_message(l, map_url):
    details = ", ".join(x for x in (f"€{l['price']:,}".replace(",", ".") if l.get("price") else None,
                                    f"{l['rooms']} kamers" if l.get("rooms") else None,
                                    f"{l['surface']} m²" if l.get("surface") else None) if x)
    if l.get("price") and l.get("price_max"):   # new-build project: a price range
        details = details.replace(f"€{l['price']:,}".replace(",", "."), f"€{l['price']:,}–{l['price_max']:,}".replace(",", "."))
    station = near_station(l.get("lat"), l.get("lng"))
    bike = None if l.get("lat") is None else (   # no coordinates: unknown, no line
        f"🚲 Cyclable: within 10 min of {station.replace('Amsterdam ', '')}" if station
        else "🚲 Not cyclable: more than 10 min from Centraal, Sloterdijk, Lelylaan and Zuid")
    lines = [f"🏠 Nieuw bij {SOURCE_NAMES.get(l['source'], l['source'])}: {l['address']}", details, bike, l.get("note"),
             l["link"]]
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


def telegram_call(conf, method, payload=None, timeout=30):
    """Call the Bot API; returns its "result" or raises RuntimeError with Telegram's description."""
    req = urllib.request.Request(TELEGRAM_API.format(conf["token"], method),
                                 data=json.dumps(payload or {}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:  # 400/401/403 carry a JSON description
        try:
            body = json.load(e)
        except ValueError:
            raise RuntimeError(f"HTTP {e.code}") from None
    if not body.get("ok"):
        raise RuntimeError(body.get("description") or "request failed")
    return body["result"]


def telegram_chat_ids(conf):
    return conf["chat_id"] if isinstance(conf["chat_id"], list) else [conf["chat_id"]]


def send_telegram(text, conf, markup=None):
    for chat in telegram_chat_ids(conf):
        telegram_call(conf, "sendMessage", {"chat_id": chat, "text": text,
                                            **({"reply_markup": markup} if markup else {})})


# ---- react from Telegram: new-listing messages of these sources get a button. A press reaches us as a callback
# query over getUpdates (long polling), so the phone does not need to reach the Pi (no Tailscale, no webhook).
TELEGRAM_REACT = {"vdl": "⚡ Reageer (IDD)", "ikw": "⚡ Bezichtiging aanvragen", "ves": "⚡ Bezichtiging aanvragen"}
telegram_busy, telegram_busy_lock = set(), threading.Lock()


def telegram_button(text, data):
    return {"inline_keyboard": [[{"text": text, "callback_data": data}]]}


def telegram_react_markup(woning_id, source, status):
    if source not in TELEGRAM_REACT or status == "rentinuse":
        return None
    return telegram_button(TELEGRAM_REACT[source], f"react:{woning_id}")


def telegram_callback(conf, q):
    """Someone pressed a button: react to the listing and show the result in the chat."""
    msg = q.get("message") or {}
    chat, message_id = (msg.get("chat") or {}).get("id"), msg.get("message_id")
    who = (q.get("from") or {}).get("first_name") or "?"

    def call(method, **payload):   # showing the result is never a reason to stop or repeat reacting
        try:
            telegram_call(conf, method, payload)
        except (RuntimeError, OSError) as e:
            print(f"  telegram: {method} failed: {e}")

    def answer(text=""):
        call("answerCallbackQuery", callback_query_id=q["id"], text=text)

    def keyboard(markup):
        call("editMessageReplyMarkup", chat_id=chat, message_id=message_id, reply_markup=markup)

    if str(chat) not in map(str, telegram_chat_ids(conf)):
        print(f"  telegram: button press from a chat that is not in chat_id ({chat}) ignored")
        return answer("Deze chat mag niet reageren")
    action, _, woning_id = (q.get("data") or "").partition(":")
    if action != "react":
        return answer()
    with db() as con:
        row = con.execute("SELECT address, source, status, reacted_at FROM listings WHERE woning_id=?",
                          (woning_id,)).fetchone()
    if not row or row["source"] not in TELEGRAM_REACT:
        return answer("Onbekende woning")
    if row["reacted_at"]:
        answer("Al gereageerd")
        return keyboard(telegram_button("✅ Al gereageerd", "done"))
    with telegram_busy_lock:
        if woning_id in telegram_busy:
            return answer("Bezig met reageren…")
        telegram_busy.add(woning_id)
    try:
        answer("Bezig met reageren…")
        keyboard(telegram_button("⏳ Bezig met reageren…", "done"))
        try:
            result = vdl_react(woning_id) if row["source"] == "vdl" else mvgm_react(woning_id)
            set_reacted(woning_id, True)
        except Exception as e:  # noqa: BLE001
            print(f"  telegram react {woning_id} failed: {e!r}")
            keyboard(telegram_button(TELEGRAM_REACT[row["source"]], f"react:{woning_id}"))
            return call("sendMessage", chat_id=chat, text=f"❌ Niet gereageerd op {row['address']}: {e}",
                        reply_parameters={"message_id": message_id, "allow_sending_without_reply": True})
        print(f"  telegram react {woning_id} ({who}): {result}")
        keyboard(telegram_button(f"✅ Gereageerd ({who})", "done"))
        call("sendMessage", chat_id=chat, text=f"✅ {row['address']}: {result}",
             reply_parameters={"message_id": message_id, "allow_sending_without_reply": True})
        export_csv()
    finally:
        with telegram_busy_lock:
            telegram_busy.discard(woning_id)


def telegram_watch():
    """Run forever (in a thread): wait for button presses (and print the ids of chats we do not know)."""
    conf = load_secret("telegram", "token")
    if not conf:
        return
    offset, wait = None, 0
    print("  telegram: waiting for button presses")
    while True:
        try:
            updates = telegram_call(conf, "getUpdates", {"timeout": 50, "allowed_updates": ["message", "callback_query"],
                                                         **({"offset": offset} if offset else {})}, timeout=70)
            wait = 0
        except (RuntimeError, OSError, ValueError) as e:
            wait = min(max(wait * 2, 10), 600)
            print(f"  telegram: {e!r}; polling again in {wait}s")
            time.sleep(wait)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            if "callback_query" in u:
                threading.Thread(target=telegram_callback, args=(conf, u["callback_query"]), daemon=True).start()
            elif "message" in u:
                chat = u["message"]["chat"]
                if str(chat["id"]) not in map(str, telegram_chat_ids(conf)):
                    print(f"  telegram: message from chat_id {chat['id']} ({chat.get('title') or chat.get('first_name')})")


def telegram_chats():
    """Print the chats that recently messaged the bot, to find the telegram chat_id for the secrets."""
    conf = load_secret("telegram", "token")
    if not conf:
        raise SystemExit(f'Fill in the "telegram" token (from @BotFather) in the secrets first ({secrets_path()})')
    seen = {}
    try:
        updates = telegram_call(conf, "getUpdates")
    except RuntimeError as e:
        raise SystemExit(f"{e}\nThe server is already polling the bot: send the bot a message and look for "
                         "'message from chat_id' in: journalctl -u vbt-map.service") from None
    for u in updates:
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
                    send_telegram(notify_message(l, telegram_conf.get("map_url")), telegram_conf,
                                  telegram_react_markup(l["woning_id"], l["source"], l["status"]))
                    print(f"  telegram: sent {l['woning_id']}")
                except Exception as e:  # noqa: BLE001
                    print(f"  telegram: sending {l['woning_id']} failed: {e}")
                time.sleep(1)  # Telegram allows about one message per second per chat

    if signal_conf:
        threading.Thread(target=run_signal, daemon=True).start()
    if telegram_conf:
        threading.Thread(target=run_telegram, daemon=True).start()


# ---------------------------------------------------------------- mail: act on incoming emails (IMAP IDLE)
# The server keeps one IMAP connection to the mailbox in the "mail" secrets section and waits with IDLE,
# so the mail server pushes new mail within seconds:
#   "mail": {"username": "you@gmail.com", "password": "<16-letter app password>",
#            "host": "imap.gmail.com", "folder": "INBOX"}
# Gmail needs 2-step verification and an app password (myaccount.google.com/apppasswords).
# Each new message is matched against MAIL_RULES; a matching rule's action runs and the result goes to
# Telegram. Messages are fetched with BODY.PEEK, so they stay unread. The highest UID handled is kept in
# settings (key "mail_uid"); the very first run only records the current UID (old mail is not handled).
MAIL_IDLE_SECONDS = 5 * 60    # re-check this often even without a push (Gmail drops an IDLE after ~29 min)
MAIL_RULES = [
    # {"name": ..., "from": sender substring, "subject": regex, "body": substring, "action": func(msg) -> str}
    # The vb&t mails reach Gmail forwarded from another address, so match on subject and body, not sender
    {"name": "vb&t: nog interesse?", "subject": r"Ben je nog steeds ge.nteresseerd in",
     "body": "vbtverhuurmakelaars", "action": lambda msg: vbt_interest_mail(msg)},
]


def mail_text(msg):
    """The text of an email: its plain-text part, else the HTML part (tags kept, so links can be found)."""
    part = msg.get_body(preferencelist=("plain", "html"))
    return part.get_content() if part else ""


def mail_links(msg):
    """Every href in the HTML part (or URL in the text part), unescaped, in order."""
    part = msg.get_body(preferencelist=("html", "plain"))
    body = part.get_content() if part else ""
    if part and part.get_content_type() == "text/html":
        return [html.unescape(u) for u in re.findall(r'href=["\']([^"\']+)', body, re.I)]
    return re.findall(r'https?://[^\s<>"\']+', body)


def mail_rule(msg):
    sender, subject = str(msg.get("From", "")).lower(), str(msg.get("Subject", ""))
    for rule in MAIL_RULES:
        if rule.get("from") and rule["from"].lower() not in sender:
            continue
        if rule.get("subject") and not re.search(rule["subject"], subject, re.I):
            continue
        if rule.get("body") and rule["body"].lower() not in mail_text(msg).lower():
            continue
        return rule
    return None


def mail_handle(msg):
    rule = mail_rule(msg)
    subject = str(msg.get("Subject", ""))
    print(f"  mail: {msg.get('From')} - {subject}" + (f" -> {rule['name']}" if rule else ""))
    if not rule:
        return
    try:
        result = rule["action"](msg)
    except Exception as e:  # noqa: BLE001
        result = f"❌ mislukt: {e}"
    print(f"  mail: {rule['name']}: {result}")
    conf = load_secret("telegram", "token")
    if conf:
        try:
            send_telegram(f"📧 {rule['name']}: {subject}\n{result}", conf)
        except Exception as e:  # noqa: BLE001
            print(f"  mail: telegram failed: {e}")


def mail_state():
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key='mail_uid'").fetchone()
    return json.loads(row["value"]) if row else None


def set_mail_state(state):
    with db_lock, db() as con:
        con.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('mail_uid', ?)", (json.dumps(state),))


def mail_process(M):
    """Handle the messages that arrived since the last call."""
    validity = int(M.untagged_responses.get("UIDVALIDITY", [b"0"])[-1])
    state = mail_state()
    if not state or state["validity"] != validity:  # first run, or the folder was rebuilt: baseline
        typ, data = M.uid("search", None, "ALL")
        uids = [int(u) for u in data[0].split()] if typ == "OK" else []
        set_mail_state({"validity": validity, "uid": max(uids, default=0)})
        print(f"  mail: baseline at UID {max(uids, default=0)}")
        return
    typ, data = M.uid("search", None, f"UID {state['uid'] + 1}:*")
    # "N:*" also returns the newest message when its UID is below N, so filter
    for uid in sorted(u for u in map(int, data[0].split()) if u > state["uid"]):
        typ, data = M.uid("fetch", str(uid), "(BODY.PEEK[])")
        raw = next((d[1] for d in data if isinstance(d, tuple)), None)
        if raw:
            mail_handle(email.message_from_bytes(raw, policy=email.policy.default))
        state["uid"] = uid
        set_mail_state(state)


def mail_idle(M, seconds):
    """IDLE until the server reports new mail or `seconds` pass, then end the IDLE (the caller checks for
    new mail either way, so a push Gmail fails to send costs at most `seconds`). Returns True if pushed.
    imaplib only has idle() from Python 3.14 on; the Pi has 3.13, so speak the protocol directly."""
    def line():
        l = M.readline()
        if not l:  # imaplib's readline returns b"" at EOF instead of raising
            raise imaplib.IMAP4.abort("connection closed")
        return l

    tag = M._new_tag()
    M.send(tag + b" IDLE\r\n")
    l = line()
    if not l.startswith(b"+"):
        raise imaplib.IMAP4.error(f"IDLE refused: {l!r}")
    pushed = False
    M.sock.settimeout(seconds)
    try:
        while b"EXISTS" not in line():  # "* 12 EXISTS" = new mail; skip "* OK still here" etc.
            pass
        pushed = True
    except TimeoutError:
        # A timed-out socket file refuses further reads; the TLS socket itself is fine, so make a new file
        M.file = M.sock.makefile("rb")
    M.sock.settimeout(60)
    M.send(b"DONE\r\n")
    while not (l := line()).startswith(tag):
        pass
    if b" OK" not in l:
        raise imaplib.IMAP4.error(f"IDLE ended with {l!r}")
    return pushed


def mail_watch():
    """Run forever (in a thread): connect, handle new mail, IDLE, repeat."""
    conf = load_secret("mail", "password")
    if not conf:
        print('  mail: not watching (no "mail" section with a password in the secrets)')
        return
    wait = 10
    while True:
        M = None
        try:
            M = imaplib.IMAP4_SSL(conf.get("host", "imap.gmail.com"), timeout=60)
            M.login(conf["username"], conf["password"])
            # Read-write: Gmail did not push new mail to a read-only (EXAMINE) IDLE. BODY.PEEK keeps it unread.
            M.select(conf.get("folder", "INBOX"))
            if wait:
                print(f"  mail: watching {conf['username']} {conf.get('folder', 'INBOX')} (IDLE)")
            wait = 0
            while True:
                mail_process(M)
                if mail_idle(M, MAIL_IDLE_SECONDS):
                    print("  mail: new mail pushed")
                M.noop()
        except (OSError, imaplib.IMAP4.error) as e:
            wait = min(max(wait * 2, 10), 600)
            print(f"  mail: {e!r}; reconnecting in {wait}s")
            time.sleep(wait)
        finally:
            if M is not None:
                try:
                    M.shutdown()
                except OSError:
                    pass


def mail_dump(search):
    """Print the newest message matching an IMAP search (e.g. 'FROM "x@y.nl"') with its links."""
    conf = load_secret("mail", "password")
    if not conf:
        raise SystemExit(f'Fill in the "mail" section in the secrets first ({secrets_path()})')
    M = imaplib.IMAP4_SSL(conf.get("host", "imap.gmail.com"), timeout=60)
    M.login(conf["username"], conf["password"])
    M.select(conf.get("folder", "INBOX"), readonly=True)
    typ, data = M.uid("search", None, search)
    uids = data[0].split() if typ == "OK" else []
    if not uids:
        raise SystemExit(f"No message matches {search}")
    typ, data = M.uid("fetch", uids[-1], "(BODY.PEEK[])")
    msg = email.message_from_bytes(next(d[1] for d in data if isinstance(d, tuple)), policy=email.policy.default)
    print(f"From: {msg['From']}\nSubject: {msg['Subject']}\nDate: {msg['Date']}\n")
    print(mail_text(msg))
    print("\nLinks:")
    for u in mail_links(msg):
        print(" ", u)
    print("Rule:", (mail_rule(msg) or {}).get("name"))
    M.logout()


def listings_payload():
    bbox = get_bbox()
    cutoff = (datetime.now() - timedelta(hours=NEW_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as con:
        last = con.execute("SELECT at FROM scrapes ORDER BY id DESC LIMIT 1").fetchone()
        rows = con.execute("SELECT * FROM listings WHERE active=1").fetchall()
        # every listing we ever reacted to, also the ones that are no longer on their website
        total_reacted, gone_reacted = con.execute("""SELECT COUNT(*), COALESCE(SUM(active=0), 0) FROM listings
                                                     WHERE reacted_at IS NOT NULL""").fetchone()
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
            "position": r["position"], "segment": r["segment"], "reactions": r["reactions"],
            "priceMax": r["price_max"], "note": r["note"],
            "isNew": (not r["baseline"]) and r["first_seen"] >= cutoff,
            "inBox": in_bbox(r["lat"], r["lng"], bbox),
            "nearStation": near_station(r["lat"], r["lng"]),
        })
    return {"scrapedAt": last["at"] if last else None, "bbox": bbox, "defaultBbox": BBOX, "newHours": NEW_HOURS,
            "goneReacted": gone_reacted, "totalReacted": total_reacted, "listings": out,
            # per website: its domain and the last successful scrape (a failed scrape stores nothing)
            "sources": {src: {"site": SCRAPERS[src][0],
                              **next(({"lastScrape": s["at"], "found": s["found"]} for s in last_scrapes
                                      if s["source"] == src), {})} for src in SCRAPERS}}


def stats_payload():
    """Every listing ever seen (also the archived ones), for the statistics page (stats.html)."""
    bbox = get_bbox()
    with db() as con:
        rows = con.execute("SELECT * FROM listings").fetchall()
        since = con.execute("SELECT MIN(first_seen) FROM listings").fetchone()[0]
    return {"now": now(), "since": since or now(), "names": SOURCE_NAMES, "listings": [{
        "address": r["address"], "price": r["price"], "rooms": r["rooms"], "surface": r["surface"],
        "status": r["status"], "link": r["link"], "firstSeen": r["first_seen"], "lastSeen": r["last_seen"],
        "active": r["active"], "baseline": r["baseline"], "reactedAt": r["reacted_at"], "source": r["source"],
        "position": r["position"], "segment": r["segment"], "reactions": r["reactions"],
        "inBox": in_bbox(r["lat"], r["lng"], bbox), "station": near_station(r["lat"], r["lng"])} for r in rows]}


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
        elif path == "/stats.json":
            return self.send_json(stats_payload())
        elif path == "/refresh":
            try:
                run_scrape()
                return self.send_json({"ok": True})
            except Exception as e:  # noqa: BLE001
                return self.send_json({"ok": False, "error": str(e)}, 500)
        elif path not in ("/map.html", "/stats.html", "/listings.csv", "/vbt-reageer.user.js", "/stations_10min.geojson"):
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
        if path == "/api/mvgm-react":
            # Body: {"woningId": "ikw-64286"} (or "ves-..."): request a viewing, then mark it reacted
            try:
                n = int(self.headers.get("Content-Length") or 0)
                woning_id = str(json.loads(self.rfile.read(n) or b"{}")["woningId"])
                msg = mvgm_react(woning_id)
                set_reacted(woning_id, True)
                export_csv()
                print(f"  mvgm react {woning_id}: {msg}")
                return self.send_json({"ok": True, "message": msg})
            except MvgmError as e:
                print(f"  mvgm react failed: {e}")
                return self.send_json({"ok": False, "error": str(e)}, 502)
            except Exception as e:  # noqa: BLE001
                print(f"  mvgm react failed: {e!r}")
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
    ap.add_argument("--vbt-accept", action="store_true",
                    help="log in to vb&t and show which accept buttons would be clicked; add --really to click them")
    ap.add_argument("--mvgm-react", metavar="WONING_ID",
                    help="log in to ikwilhuren.nu / Vesteda and show what a viewing request would send; add --really to send it")
    ap.add_argument("--really", action="store_true", help="with --vbt-accept / --mvgm-react: actually click / send")
    ap.add_argument("--mail-dump", metavar="SEARCH",
                    help="print the newest email matching an IMAP search, e.g. 'FROM \"x@y.nl\"', and exit")
    args = ap.parse_args()
    try:
        if args.telegram_chats:
            return telegram_chats()
        if args.test_notify:
            return test_notify()
        if args.mail_dump:
            return mail_dump(args.mail_dump)
        if args.vbt_accept:
            return print(vbt_accept(dry_run=not args.really))
        if args.mvgm_react:
            print(mvgm_react(args.mvgm_react, dry_run=not args.really))
            if args.really:
                set_reacted(args.mvgm_react, True)
            return
    except (RuntimeError, OSError, subprocess.CalledProcessError, VbtError, MvgmError) as e:
        raise SystemExit(f"Failed: {getattr(e, 'stderr', None) or e}") from None
    init_db()
    try:
        run_scrape()
    except RuntimeError as e:
        print(f"Scrape incomplete: {e}")
    if args.no_serve:
        return
    threading.Thread(target=mail_watch, daemon=True).start()
    threading.Thread(target=telegram_watch, daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Map running at http://{args.host}:{args.port}  (Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
