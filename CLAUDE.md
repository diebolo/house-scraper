# Huis tools

Rental listings tracker (see `README.md`): `vbt_map.py` scrapes several rental websites into
`listings.db` and serves `map.html` (the "Amscanner" map). Stdlib-only Python; keep it that way (the Pi runs it without a venv).

## Adding a website (a new "source")

1. **Find the cheapest complete data source** before writing any HTML parsing:
   - Fetch the listing overview with `curl -A 'Mozilla/5.0 (listing-map)'` into the scratchpad.
   - Look for a JSON API or a map feed: the site's map page (`/kaart/`, `data-feed`, `var X = {...}`
     in a script, `fetch(` / `ajax url:` in its JS bundles). A map feed usually has **every** listing
     with coordinates in one request (NMG: `var Wonen`, ikwilhuren: `/aanbod/feed/projects.json`).
   - Prefer that over paginated list pages or session/CSRF-based search forms. If the feed has no
     filters, filter locally.
   - Open one listing page to see what the overview lacks (rooms vs. bedrooms, type, react flow).
   - Survey all values across the feed (status labels, price formats such as "p/j" or ranges,
     missing m², city spellings like "Amsterdam Zuidoost") before writing the filters.
2. **Write `scrape_<src>()` in `vbt_map.py`** next to the other scrapers. `<src>` is a short code
   (`vbt`, `vdl`, `nmg`, `ikw`). It returns a list of dicts with exactly these keys:
   `woning_id` (prefixed `"<src>-<stable id>"`, must be unique across sources), `address`
   ("Street 1, City"), `price` (int €/month), `service_charges`, `rooms`, `surface`,
   `status` (`available` | `option` | `rentinuse`, or `upcoming` for a project not open yet), `available` (YYYY-MM-DD or None), `link`,
   `react_link` (the listing URL if reacting needs a login), `image` (absolute URL), `lat`, `lng`.
   Optional: `position` (our queue position, int), `reacted` (True marks the listing reacted) and
   `segment` (mijndak's "Sociale huur" / "Middenhuur" / "Vrije sector", picks the pin colour), `reactions`
   (how many people reacted), and for projects `price_max` (top of the price range) and `note` (extra card line).
   - Apply the same filters as the others: `FILTER["city"]`, `FILTER["priceRental"]` min/max,
     `MIN_ROOMS`; count `outside` with `in_bbox()` but keep those listings (the map shows them faded).
   - Print the same summary line: `N matching (X inside the box, Y outside), Z skipped by the filters`.
   - Raise (don't return `[]`) when the page layout is not recognised: `store()` marks every listing
     of a source inactive that a scrape did not return, so an empty result wipes the source.
3. **Register it** in `SCRAPERS` and `SOURCE_NAMES` (`vbt_map.py`), `SOURCES`, the module docstring,
   and in `SOURCE` in `map.html` (name, colour class, react capabilities for the Websites panel);
   add its colour as `--src-<src>` / `.src-<src>` in the CSS and to the legend.
4. **Document it** in `README.md` under its own heading: where the data comes from, id format,
   label → status mapping, filter quirks, how reacting works.
5. **Test against a copy of the database**, never the real `listings.db`:
   copy `vbt_map.py` and `listings.db` to the scratchpad, then
   `python3 -c "import vbt_map as m; m.init_db(); ls = m.scrape_<src>(); print(ls[:2]); m.store('<src>', ls)"`.
   The first `store()` of a new source is the baseline (no "new" listings, no Signal messages).
6. Deploy with `./deploy.sh` (copies code only, never the Pi's `listings.db`) after the user agrees.

## Conventions

- Secrets (site logins, Telegram/Signal) are one JSON file (`secrets.example.json`), on the Pi an
  encrypted systemd credential edited with `./secrets.sh edit`; read them with `load_secret()`, never
  from a new plaintext file. `cookies.txt` (the shared session cookie jar of every logged-in site,
  `session_opener()` / `save_cookies()`) lives only on the Pi. All are gitignored.
