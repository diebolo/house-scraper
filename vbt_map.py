#!/usr/bin/env python3
"""
Scrape vb&t Verhuurmakelaars rental listings, track them in a SQLite database,
and show them on a map.

Filters:
  Plaats: Amsterdam, +0 km | Huurprijs: 1500 - 2000 | Kamers: 3+ | Type: Appartement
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

No third-party dependencies (stdlib only).
"""
import argparse
import csv
import json
import os
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://vbtverhuurmakelaars.nl"
SEARCH_API = BASE + "/api/properties/search"
REACT_URL = "https://vbth.eye-move.nl/Contact/WoningReactie.html?WoningID={}"
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "listings.db")
OUT_CSV = os.path.join(HERE, "listings.csv")

FILTER = {
    "city": "Amsterdam",
    "radius": 0,
    "priceRental": {"min": 1000, "max": 2000},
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
            reacted_at      TEXT
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS scrapes (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            at     TEXT NOT NULL,
            found  INTEGER,
            added  INTEGER
        );
        """)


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


def scrape():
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


def store(listings):
    ts = now()
    with db_lock, db() as con:
        first_run = con.execute("SELECT COUNT(*) FROM scrapes").fetchone()[0] == 0
        known = {r[0] for r in con.execute("SELECT woning_id FROM listings")}
        added = 0
        for l in listings:
            if l["woning_id"] in known:
                con.execute("""UPDATE listings SET address=:address, price=:price, service_charges=:service_charges,
                               rooms=:rooms, surface=:surface, status=:status, available=:available, link=:link,
                               react_link=:react_link, image=:image, lat=:lat, lng=:lng,
                               last_seen=:ts, active=1 WHERE woning_id=:woning_id""", {**l, "ts": ts})
            else:
                added += 1
                con.execute("""INSERT INTO listings (woning_id, address, price, service_charges, rooms, surface,
                               status, available, link, react_link, image, lat, lng, first_seen, last_seen,
                               active, baseline)
                               VALUES (:woning_id, :address, :price, :service_charges, :rooms, :surface, :status,
                               :available, :link, :react_link, :image, :lat, :lng, :ts, :ts, 1, :baseline)""",
                            {**l, "ts": ts, "baseline": 1 if first_run else 0})
        # Anything not returned this time is gone from the site (or no longer matches the filters)
        con.execute("UPDATE listings SET active=0 WHERE last_seen <> ?", (ts,))
        con.execute("INSERT INTO scrapes (at, found, added) VALUES (?, ?, ?)", (ts, len(listings), added))
    print(f"Stored {len(listings)} listings ({added} new) in {DB_PATH}")
    export_csv()


def export_csv():
    bbox = get_bbox()
    with db() as con:
        rows = con.execute("""SELECT address, price, rooms, surface, status, woning_id, first_seen, reacted_at,
                              react_link, link, lat, lng FROM listings WHERE active=1 ORDER BY price""").fetchall()
    rows = [r for r in rows if in_bbox(r["lat"], r["lng"], bbox)]
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(rows[0].keys()[:-2] if rows else [])
        w.writerows([tuple(r)[:-2] for r in rows])


def run_scrape():
    print("Scraping vbtverhuurmakelaars.nl ...")
    store(scrape())


def listings_payload():
    bbox = get_bbox()
    cutoff = (datetime.now() - timedelta(hours=NEW_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as con:
        last = con.execute("SELECT at FROM scrapes ORDER BY id DESC LIMIT 1").fetchone()
        rows = con.execute("SELECT * FROM listings WHERE active=1").fetchall()
        gone_reacted = con.execute("SELECT COUNT(*) FROM listings WHERE active=0 AND reacted_at IS NOT NULL").fetchone()[0]
    out = []
    for r in rows:
        out.append({
            "woningId": r["woning_id"], "address": r["address"], "price": r["price"],
            "serviceCharges": r["service_charges"], "rooms": r["rooms"], "surface": r["surface"],
            "status": r["status"], "available": r["available"], "link": r["link"],
            "reactLink": r["react_link"], "image": r["image"], "lat": r["lat"], "lng": r["lng"],
            "firstSeen": r["first_seen"], "reactedAt": r["reacted_at"],
            "isNew": (not r["baseline"]) and r["first_seen"] >= cutoff,
            "inBox": in_bbox(r["lat"], r["lng"], bbox),
        })
    return {"scrapedAt": last["at"] if last else None, "bbox": bbox, "defaultBbox": BBOX, "newHours": NEW_HOURS,
            "goneReacted": gone_reacted, "listings": out}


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
    args = ap.parse_args()
    init_db()
    run_scrape()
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
