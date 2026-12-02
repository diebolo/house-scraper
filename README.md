# Huis tools

Rental listings tracker for Amsterdam: scrapes vb&t Verhuurmakelaars, Makelaardij Van der Linden, NMG Wonen,
ikwilhuren.nu, mijndak (Regio Amsterdam), Vesteda, BPD Woningfonds, Bouwinvest, Heimstaden, LIV residential and Verhuurtbeter.nl, plus the new-build
rental projects of nieuwbouw-in-amsterdam.nl, keeps every listing in `listings.db`, and shows them on a map, **Amscanner** (`vbt_map.py` + `map.html`).

## The map

- Side-by-side list and map; drag the divider to resize the list (double-click resets it).
- Sort by discovery date (newest / oldest first), price, rooms or m². Filter on website (chips, multi-select,
  double-click a chip to show only that one), "Only new" and "Hide reacted". Filters are remembered per browser.
- Pin colour = website: vb&t dark blue, Van der Linden orange, NMG Wonen purple, ikwilhuren.nu light blue,
  Vesteda green, BPD Woningfonds brown, Bouwinvest mint, Heimstaden hot pink, LIV residential dark cyan, Verhuurtbeter.nl burgundy, new-build projects lime, mijndak gold (social housing) or white (middenhuur / vrije sector). Reacted listings are gray, new ones
  have a red ring, rented ones are struck through, "onder optie" has a dashed border, outside the box is faded.
- The stats bar counts what is shown ("12 reacted": still listed, inside the box, passing the filters) and
  "N reacted in total": every listing ever reacted to on any website, also the ones that are no longer listed
  (they stay in `listings.db` with `active=0`; the tooltip says how many).
- New-build projects (Nieuwbouw Amsterdam) are one pin per project with a price range ("€1.600+" on the pin), the
  number of rental homes and a badge: "inschrijving open" (you can sign up now) or "binnenkort" (dotted pin).
- Cards show how many people reacted ("16 reacties", vb&t, BPD Woningfonds, Bouwinvest, Verhuurtbeter.nl and mijndak) and, for mijndak, our queue position
  ("positie 404 / 467" = our place / reactions). Sort "Fewest reactions" puts listings without a count last.
  The other websites show neither, not even logged in (Van der Linden and NMG use the same EyeMove dossier as
  vb&t, which lists the homes we reacted to without a position).
- "🚲 10 min from a station" (filter chip) swaps the box for the area within 10 minutes by bike of Amsterdam
  Centraal, Sloterdijk, Lelylaan or Zuid: the list, the faded pins and the stats then use that area, which is
  drawn in green (the box outline fades). Cards in the area say which station ("🚲 Lelylaan"). New-listing alerts
  still go out for the box, with a line "🚲 Cyclable: within 10 min of Lelylaan" or "🚲 Not cyclable: ..."
  (none when the listing has no coordinates).
- "ⓘ Websites" lists every website with its listings count, last successful scrape and what it can do
  (instant react, reacted synced, queue position, login needed). The capabilities are in `SOURCE` in `map.html`.

### Statistics (stats.html)

- `/stats.html` (the 📊 button on the map) draws every listing ever seen, archived ones included, from `/stats.json`
  (`stats_payload()`). Plain SVG, no libraries. New-build projects are left out: they are not single homes.
- Reactions are the last count stored per home (only vb&t, mijndak, Verhuurtbeter.nl, Bouwinvest and BPD Woningfonds
  show them); there is no history of the counts. mijndak counts are much higher, so the axis is logarithmic by default.
- "How long homes stay listed" is a Kaplan-Meier curve over homes we saw appear (`baseline=0`, and not in a batch of 9+ from one scrape: a bulk import): homes still listed
  count as "at least this long". Everything is limited to what our search keeps (rent, rooms, Amsterdam).

### Near a station (stations_10min.geojson)

- One polygon per station, computed **once** (2026-11-26) with the public Valhalla isochrone API
  (`valhalla1.openstreetmap.de/isochrone`, `costing: bicycle` = a hybrid bike at 18 km/h, `contours: [{time: 10}]`,
  `denoise: 0.5`, `generalize: 25`), from the station coordinates in each feature's properties. It reaches about
  2 km (up to ~2.9 km); the IJ cuts Centraal's area off to the north. Committed in git and copied by `deploy.sh`.
- The server tests every listing against it (`near_station()`, ray casting, no dependencies) and sends
  `nearStation` (the station's name or null) in `listings.json`; the map loads the file only to draw it.
- To change the stations or the minutes, run the same request again (one GET per station) and rewrite the file.

## Deployment (raspi)

Runs on a Raspberry Pi 3 (Debian 13, aarch64), reachable over Tailscale as `raspi`.

- Code lives in `~/huis-tools` on the Pi. Deploy with `./deploy.sh`: it copies the code and restarts
  the service, and never overwrites the live `listings.db` on the Pi.
- `vbt-map.service` (systemd) runs `vbt_map.py --host 127.0.0.1 --port 8000` as user `pi`.
- `deploy.sh` restarts it with `sudo -n`; `/etc/sudoers.d/vbt-map` lets `pi` run only
  `/usr/bin/systemctl restart vbt-map.service` without a password.
- `vbt-scrape.timer` calls `/refresh` every 5 minutes from 07:00 to 22:00 (Pi time, Europe/Amsterdam;
  `OnCalendar=*-*-* 07..21:00/5:00` plus `22:00:00`), not at night.
- `tailscale serve --bg 8000` publishes it tailnet-only at https://raspi.tail3ad68b.ts.net/
  (Tailscale Serve had to be enabled once in the tailnet admin).

### Secrets

All logins and channel settings are in **one JSON file** with a section per site (`vbt`, `vdl`, `nmg`,
`ikw`, `ves`, `md`: `username` / `password`) and per channel (`telegram`, `signal`). The template is
`secrets.example.json`. So far `vdl` (reacting) and `md` (only listings we may react to) are used by the code; the other logins are stored for later.

On the Pi it is a **systemd credential**, encrypted at rest:

- `/etc/credstore.encrypted/huis-secrets.cred`, encrypted with the Pi's root-only host key
  (`/var/lib/systemd/credential.secret`; a Pi 3 has no TPM).
- `vbt-map.service` has `LoadCredentialEncrypted=huis-secrets:/etc/credstore.encrypted/huis-secrets.cred`
  (drop-in `/etc/systemd/system/vbt-map.service.d/secrets.conf`; the short form without the path does not
  find the `.cred` file). systemd decrypts it into a private in-memory directory for the service only,
  and `vbt_map.py` reads it from `$CREDENTIALS_DIRECTORY`.
- `./secrets.sh init` created the credential once, taking over the old plaintext `vdl.conf`,
  `telegram.conf` and `signal.conf` (since shredded).
- This protects against reading the files as `pi`, in backups or by accident. It does not protect against
  root, or against someone who has the whole SD card (the key is on it too).

#### How to access the passwords

Everything goes through `secrets.sh` on the Pi, which asks for `pi`'s sudo password (decrypting needs root).
From the laptop, `ssh -t` so sudo and the editor get a terminal:

```sh
ssh -t raspi 'cd huis-tools && ./secrets.sh show'        # print all secrets
ssh -t raspi 'cd huis-tools && ./secrets.sh show vdl'    # one section: vbt vdl nmg ikw ves md telegram signal
ssh -t raspi 'cd huis-tools && ./secrets.sh edit'        # change or add a password (nano; EDITOR=vi to change)
ssh -t raspi 'cd huis-tools && ./secrets.sh run --test-notify'     # vbt_map.py CLI commands with the secrets
ssh -t raspi 'cd huis-tools && ./secrets.sh run --telegram-chats'
```

- `edit` decrypts into `/dev/shm` (RAM), checks the JSON when you close the editor, encrypts it again,
  shreds the plain copy and restarts `vbt-map.service` so the server uses the new values.
  Leave a section's `username` (or the `telegram` token / `signal` account) empty to switch it off.
- `show` prints to the terminal only; nothing is written to disk.
- Without `secrets.sh` (it is a thin wrapper):
  `sudo systemd-creds decrypt --name=huis-secrets /etc/credstore.encrypted/huis-secrets.cred -`.
- In code: `load_secret("<section>", "<required field>")` in `vbt_map.py` returns the section's dict,
  or None when it is not filled in.
- **Keep the passwords in a password manager too.** The `.cred` file can only be decrypted with this Pi's
  host key, so a new SD card or a reinstall means filling in a fresh `secrets.example.json` and running
  `./secrets.sh init` again.

Locally (no `$CREDENTIALS_DIRECTORY`) `vbt_map.py` falls back to a plain `secrets.json` (gitignored).

Other files on the Pi that are not in git: `cookies.txt`, the session cookies of every logged-in site
(Van der Linden, mijndak) in one file, `chmod 600`. It replaced `vdl_cookies.txt` / `md_cookies.txt`, which
are taken over and removed the first time a session is saved.

## Van der Linden

- All rentals are on one server-rendered page (`/woning-huren/`); coordinates come from the
  `PruneCluster.Marker(lat, lng); marker.data.id = <id>` lines in the map script. Ids are stored as `vdl-<id>`.
- Skipped: "Belangstellendenlijst" cards (projects with a price range) and "Seniorenwoning".
  The overview page does not show the property type, so houses can show up too.
- **Reacting:** logged in, a listing's react form is a single button (POST `save=1` to the listing URL,
  no CSRF token). The server does this from the map's "Reageer (IDD)" button and from Ctrl+drag,
  so it works from a phone without a userscript.
- **Login:** `/auth/connect/` redirects to an OpenID login at `auth.eye-move.nl` (username/password form
  with `__RequestVerificationToken`, no captcha). Without browser-like headers
  (`Upgrade-Insecure-Requests`, `Sec-Fetch-*`) vanderlinden.nl sends an `http://` redirect_uri and
  the login server answers `unauthorized_client`. See `VDL_HEADERS` in `vbt_map.py`.

## vb&t

- JSON API (`/api/properties/search`). `interestedParties` is the number of reactions (the site shows it
  as "N geïnteresseerden"), stored in `reactions`. There is no queue position, not in the dossier either.
  Status `rentreserved` (code 2) is stored as is. Reacting needs a captcha, so it opens the react page;
  `vbt-reageer.user.js` (Tampermonkey) ticks the privacy box, fills the note and, after you submit,
  marks the listing reacted on the Pi.
- **Accepting a candidacy.** When we are a selected candidate, vb&t mails "Ben je nog steeds geïnteresseerd
  in <street> te <city>?" (it reaches Gmail forwarded from the live.nl address, so the mail rule matches on
  subject + "vbtverhuurmakelaars" in the body, not on the sender). The server then logs in to the dossier
  (`vbth.eye-move.nl/dossier/HuizenLijstKoopHuur.aspx`) with the `vbt` username/password, via auth.eye-move.nl
  like Van der Linden but with `response_mode=form_post`: the login returns a self-submitting form with
  `code` + `id_token`, which `vbt_get()` posts to `vbth.eye-move.nl/connect` itself. The page is ASP.NET
  WebForms; every accept button ("accept" in its text/value/name/id, not "afwijzen") is clicked by posting
  the form's fields (`__VIEWSTATE`, `__EVENTVALIDATION`, ...) plus the button's name or its `__doPostBack`
  target, then the next one (a confirmation step or another candidacy), until none is left (at most 5).
  The address is not matched: we only react to homes we want, so any candidacy may be accepted.
  Telegram gets ✅/❌ plus the link in either case.
  The pages before/after are saved as `vbt_options.html` / `vbt_options_after.html` (gitignored) on the Pi.
  The dossier page has sections Interesses / Reservelijst / Kandidaten / Opties; the Opties section
  (`Main_OptiesSectie`, the email's link anchor) only exists while an invitation is open, and an accepted
  home moves to Kandidaten. Its buttons are `<a class="submit" onclick="return confirm(...)"
  href="javascript:__doPostBack('ctl00$...','')">`; the confirm dialog is client-side only, so posting the
  target is the click. Tested end to end (mail → login → dossier → Telegram) on 2026-11-23, but not yet on
  an open invitation, so the first real one may still need a look. Check by hand:
  `./secrets.sh run --vbt-accept` logs in and says which buttons it would click; add `--really` to click them.

## NMG Wonen

- `/huur/` is a WordPress page (eyemove plugin), paginated by 12, but the map script
  `var Wonen = {"maps": [...]}` holds every listing matching the query (`adres_plaats_postcode`,
  `huurprijs[min]`, `huurprijs[max]`) with its coordinates and card HTML, so one request is enough.
  Ids are stored as `nmg-<url slug>`.
- The card's door icon is "Aantal kamers". Labels: `Onder optie` → option, `Verhuurd …` → rented,
  `Ingetrokken` skipped. Any property type is kept.
- React link: `nmgwonen.mijnklantdossier.nl/Contact/WoningReactie/?WoningID=<id>`. The id is not on
  the overview page, but it is the photo folder (`/eyemove/wonen/34.914.653/` → `34914653`).
  Reacting needs a login there.

## ikwilhuren.nu

- MVGM's site for all of the Netherlands. The map page (`/aanbod/kaart/`) loads `/aanbod/feed/projects.json`:
  a JSON object `{"<id>": {"Lat", "Lng", "UUId", "cardInnerHtml"}}` with **every** listing (~900, all
  statuses), so one GET is enough and the filters are applied locally. Ids are stored as `ikw-<id>`.
  (The `/aanbod/` list page itself filters through a session: POST forms with a Laravel CSRF token.)
- Cards and listing pages show bedrooms ("2 slaapkamers"), not rooms or the property type: 2+ bedrooms
  counts as 3+ rooms and `rooms` is stored as bedrooms + 1. "Amsterdam Zuidoost" counts as Amsterdam.
- Labels: `Te huur` → available; `Verhuurd`, `Verhuurd onder voorbehoud` and `Gereserveerd` → rented
  (a tenant has already been chosen, so there is no "option" state).
- The feed leaves out "Externe link" listings (reacting on the landlord's own site, e.g. BPD Woningfonds);
  those are scraped from the landlord's site instead (see *BPD Woningfonds*).
- **Reacting:** the map's "⚡ Bezichtiging aanvragen" button lets the server request a viewing (`mvgm_react()`,
  POST `/api/mvgm-react`). It logs in with the `ikw` username/password (plain form with a `_token`, no captcha; session
  in `cookies.txt`) and gets `/bezichtigingsaanvraag/<uuid>/`: one form with four tabs, prefilled from the account. It is
  posted once as the last tab, with `remarks` from the `ikw` secrets in "Eventuele opmerkingen" (`AlgemeneOpmerking`).
  Documents must already be on file, and payslips may not be older than 3 months, so keep the account up to date.
- The site limits the number of requests ("U kunt nog N extra aanvragen doen"), so other homes in the complex are
  never ticked and Ctrl+drag only opens the listings in tabs.
- Dry run: `./secrets.sh run --mvgm-react ikw-<id>` logs in and lists the fields it would send; `--really` sends them.
  The form and the answer are saved as `<src>_form.html` / `<src>_result.html` on the Pi (gitignored, personal data).
  Opening the form can list the home as "Interesse" under Mijn reacties (no request yet), also in a dry run.
- A home whose overview entry (`/mijnwoning/`, on Vesteda `/`) says "Aanvraag wijzigen" was already requested: it is
  only marked reacted. After sending, the same entry confirms the request; if it is missing that is an error and the
  listing is not marked. **Not tested on a real request yet** (`curtab` = `verklaring` is an assumption).

## Vesteda

- The search page (`/nl/woning-zoeken`) is a Vue app that POSTs its filter to `/api/units/search/facet`
  (`vesteda.apiUrl` in the page + the path in `app.js`). Body: `place`, `placeObject` / `latitude` /
  `longitude`, `placeType: 1` (location), `radius` (km, max 200), `priceFrom` / `priceTo`, `filters` (facet
  ids, e.g. 6873 = 2 bedrooms), `sorting`, `language`. The answer has every matching unit with its
  coordinates in one go (no paging), so `scrape_ves()` asks for everything within 20 km of the centre and
  filters locally. Ids are stored as `ves-<unit id>`.
- `results.objects` are units; `results.complexes` are project pages without a unit or price (skipped).
  65+ units (`onlySixtyFivePlus`) are skipped. Any property type is kept.
- Units list bedrooms (`numberOfBedRooms`), like ikwilhuren.nu: 2+ bedrooms counts as 3+ rooms and
  `rooms` is stored as bedrooms + 1. Service charges and the available date are only on the listing page,
  so they are left empty.
- `status` (`UnitStatus` in `app.js`): 1 For rent and 5 New → available; 2 Verhuurd, 3 Verhuurd onder
  voorbehoud, 4 Gereserveerd → rented.
- **Reacting** works as on ikwilhuren.nu (same platform, `mvgm_react()`), with the `ves` secrets: "Direct inschrijven"
  goes to `hurenbij.vesteda.com` (not mijn.vesteda.com, which is for tenants). The unit's uuid comes from the
  `hurenbij.vesteda.com/?p[]=<uuid>` link on the listing page; the request form is `/aanvraag/<uuid>`.
  Same form as ikwilhuren.nu plus a declaration ("Ja, ik verklaar dit formulier naar waarheid te hebben ingevuld",
  `akkoord_a`); it is only ticked with `"agree": true` in the `ves` secrets, otherwise nothing is sent.

## BPD Woningfonds

- `hurenbij.bpdwoningfonds.nl` is run by MVGM on the same platform as ikwilhuren.nu (same `/object/<hash>/`
  ids), but ikwilhuren's map feed leaves these listings out ("Externe link"). BPD has few listings (~20 in the
  whole country), all on the one `/aanbod/` page; there is no map feed and no paging. `scrape_bpd()` raises
  when the page says more "resultaten" than it shows cards (paginated after all). Ids are stored as `bpd-<hash>`.
- The cards have street, city, price, bedrooms, m², the status label and "Nx bezichtigingen aangevraagd"
  (stored in `reactions`), but no coordinates. So the listing page (`/object/<hash>/`) is fetched for each card
  that passes the city and price filters: `data-lat` / `data-lng`, the "Kenmerken" table (`Servicekosten`,
  `Beschikbaar per` "1 januari 2027" / "Per direct", `Woningsoort`) and the count again.
- Rooms: `Woningsoort` "3-K Flatwoning" = 3 rooms (it can have only 1 bedroom); other types ("Hoekwoning",
  "Flat") have only bedrooms, then rooms = bedrooms + 1. Any property type is kept.
- Prices can have cents ("€ 1.072,67"); the card's rounded price ("1.073,-") is used.
- Labels: `Te huur` → available; `Gereserveerd`, `Verhuurd onder voorbehoud`, `Verhuurd` → rented.
- Requesting a viewing needs a login on hurenbij.bpdwoningfonds.nl, so the map links to the listing page.

## Bouwinvest

- `wonenbijbouwinvest.nl` (Bouwinvest's homes, rented out by MVGM). The huuraanbod page is a Vue app on a JSON
  API: `GET /api/search?query=Amsterdam&page=N` (7 per page, `meta.last_page`; `per_page` is ignored).
  Ids are stored as `bou-<id>`, the link is the item's `url`.
- `class: "ProjectProperty"` items are homes; `class: "Project"` items are the complexes they are in (in Amsterdam
  all existing buildings, `constructionType: "existing"`; their "Nog N beschikbaar" units are the homes), skipped.
- Fields: `price.price`, `price.service_cost`, `price.on_request` ("ja" = no price, skipped),
  `properties.total_rooms` (0 = not filled in, skipped), `total_sleepingrooms`, `sizes.surface`, `coordinates`,
  `images.main[0]`, and `properties.total_interested` (stored in `reactions`).
- Labels (`labels.stickerbar`): `Onder optie` → option, `Per direct beschikbaar` / none → available. No dates.
- Reacting needs an account on wonenbijbouwinvest.nl, so the map links to the listing.

## Heimstaden

- `heimstaden.com/nl/huurwoningen/` renders **every** Dutch listing as a card (the search filters them in the
  browser; the `admin-ajax.php` `action=hose_search` call needs the whole form), with `data-latitude` /
  `data-longitude`, so one GET is enough. Ids are stored as `hei-<object uuid>`.
- Card fields: `object-card__location` ("Amsterdam / Amsterdam"), `__address`, `__data-prize` ("1.400 euro/maand"),
  `__data-rooms` (rooms), `__data-size`, `__availability` ("Beschikbaar Direct" or a date). Only listings for rent
  are shown, so all are `available`. Any property type is kept. Few listings (1 in the whole country on 2026-11-26).
- Requesting a viewing needs a Heimstaden account, so the map links to the listing.

## LIV residential

- The search page (`livresidential.nl/huurwoningen`) is a Vue app on a Meilisearch index. Its host, index name and
  public browser key are attributes of `<property-listing>` in the HTML, read again on every scrape. One
  `POST <host>/indexes/<index>/search` with `{"q": "", "limit": 1000}` returns **every** Dutch listing (60 on
  2026-12-02), filtered locally. Ids are stored as `liv-<id>`.
- `price` excludes service charges (`price_excl`); those are only on the listing page, so left empty. `rooms` is the
  number of rooms. Any property type is kept. `available_at` is midnight Dutch time in UTC.
- `status`: `option`, `contract` and `delivery` → option (the site shows "Onder optie" for all three), otherwise
  (`Leasable`) → available. No rented homes were in the index on 2026-12-02 (only `Leasable` and `option`).
- Most listings have no `lat` / `lng`. `geocode()` then looks up postcode + house number with PDOK (Kadaster's free
  geocoder, no key), once per address per server run; the location is the building's, good enough for the box.
- Requesting a viewing is a HubSpot form on the listing page, without a login, so the map links to the listing.

## Verhuurtbeter.nl

- `verhuurtbeter.nl/aanbod` renders **every** listing (51 on 2026-12-02, nearly all in Amsterdam) as an `object-item`
  card; the filters hide cards in the browser. Each card has coordinates (`filter-lat` / `filter-lng`), so one GET is
  enough. Ids are stored as `vhb-<data-object-id>`.
- Price is `data-price` in cents, rounded to euros (the bare rent); service charges are only on the listing page, so
  left empty. `N Kamers` is the number of rooms. "8 januari 2027" → date, "Per direct" → none. Any property type is kept.
- Cards with `object-onder-optie` ("Deze woning is onder optie") → option (no date or count), the rest → available.
  "Getoonde interesse" (the number next to the heart) is stored in `reactions`.
- Requesting a home ("Deze woning wil ik huren") goes through an account on wonen.verhuurtbeter.nl, so the map links
  to the listing.

## Nieuwbouw Amsterdam (new-build projects)

- `nieuwbouw-in-amsterdam.nl/projecten/?fs=&hk[]=h` lists every new-build project with rental homes on one
  server-rendered page; each card has `data-pid` and `data-posx` (lng) / `data-posy` (lat). Ids are stored as
  `nia-<project id>`. Cards that link to a partner site (`https://www.nieuwbouw-diemen.nl/...`, Zaanstad,
  Amstelveen) are other towns, skipped, like everything outside the city.
- A **project** is stored as one listing: `price` = lowest rent, `price_max` = highest (both empty for
  "Huurprijs n.n.b."), no rooms or m² (many home types), `note` = district · rental homes · m² range · dates ·
  offer. Kept when the price range overlaps ours or is not known; rooms are not checked.
- "Beschikbaar aanbod: N" → `available` (you can sign up now; N can include homes for sale),
  "Toekomstig aanbod" → `upcoming`.
- Signing up happens on each project's own site, linked from the project page, so the map links there.

## mijndak (Regio Amsterdam)

- `amsterdam.mijndak.nl` is WoningNet's portal for the Amsterdam region, an OutSystems app. Social housing
  is mostly not for us (household size, income, age), so with the `md` login in the secrets only the listings
  we may react to are scraped (see *Logged in* below). The logged-out
  offer page (`/Woningaanbod`) gets **every** listing of the region (~170, with coordinates) from one POST to
  `/screenservices/DAKWP/Overzicht/Woningaanbod/DataActionHaalUitgelogdAanbod`, so filters are applied locally.
  Ids are stored as `md-<PublicatieId>`, the listing page is `/HuisDetails?PublicatieId=<id>`.
- The request needs: `versionInfo` (`moduleVersion` = `versionToken` from `/moduleservices/moduleinfo`,
  `apiVersion` = the token next to the action's URL in `DAKWP.Overzicht.Woningaanbod.mvc.js`; both change
  when the site is redeployed, so `scrape_md()` reads them each time), the header
  `X-CSRFToken: T6C+9iB49TLra4jEsMeSckDMNhQ=` (OutSystems' fixed token for anonymous users) and the client
  variable `SamenwerkingsverbandId: "2"` (Regio Amsterdam; without it the list comes back empty).
- `segment` is `PublicatieModule` (`Sociale huur`, `Middenhuur` or `Vrije sector`); the map colours social
  housing gold and the rest white.
- `price` is the net rent (`NettoHuur`), `service_charges` is gross minus net. The feed has social rent
  (up to ~€933), Middenhuur and Vrije sector listings.
- Every listing in the feed is open for reactions until its deadline, so all are `available`;
  `available` is the delivery date (`Opleverdatum`). Parking spaces (`EenheidSoort` not `Woonruimte`) and
  homes for seniors (`Doelgroep` `Senioren`) are skipped; youth homes (`Jongeren`, youth contract) are kept. The city must be
  exactly "Amsterdam" (the region also covers Amstelveen, Zaandam, Diemen, ...).
- **Logged in** (`md` username/password in the secrets): the overview's
  `/screenservices/DAKWP/Overzicht/WoningOverzicht/DataActionHaalPassendAanbod` returns only the "passend"
  listings (same item format as the logged-out feed; the rest is on the "niet passend" page,
  `DataActionHaalNietPassendAanbod`). Together they are the whole logged-out feed.
  - Login: POST `/screenservices/DAKWP/Inloggen/Inloggen/ActionLoginServer` with `Gebruikersnaam`,
    `Wachtwoord`, `SwvClient: 2` and `IsIngelogdBlijven: true` ("stay logged in"). Success is
    `IsNaarWoningOverzicht: true`; the account has no MFA (`MFA_WachtOpApp` would mean it waits for the app).
  - It sets the cookies `nr1Users` / `nr2Users`, kept in `cookies.txt`. Logged-in requests send the
    `crf=...` part of `nr2Users` as `X-CSRFToken` instead of the anonymous token.
  - With an expired session the passend action answers with an exception ("Er is geen inschrijving gevonden
    voor deze regio"); `scrape_md()` then logs in and retries once. If the login fails the scrape fails
    (it does not fall back to the whole feed, which would bring back all the listings we cannot react to).
  - Logged in, each listing also has our provisional queue position (`VoorlopigePositie`, stored in the
    `position` column and shown as "positie N" on the map; `0` = not known, e.g. vrije sector or lottery)
    and `HeeftGereageerd`: when that is true the listing is marked reacted (only marked, never unmarked,
    so a manual mark on the map stays). `AantalReactiesOpPublicatie` is the number of reactions (stored in
    `reactions`; also set for lottery listings, which have no position). The site shows both as
    "voorlopige positie: N / M". Logged out every count and position is 0.
  - Without the `md` login the logged-out feed is used, as before.
- Reacting needs a WoningNet / mijndak login, so the map links to the listing page.

## Email (Gmail, IMAP IDLE)

The server keeps one IMAP connection open to the mailbox in the `"mail"` secrets section
(`username`, `password`, `host` = `imap.gmail.com`, `folder` = `INBOX`) and waits with IDLE, so new mail
arrives within seconds. Gmail needs 2-step verification and an **app password**
(myaccount.google.com/apppasswords), not the account password. The folder is opened read-write: Gmail
did not push new mail to a read-only (EXAMINE) IDLE. Messages are fetched with `BODY.PEEK`, so they stay
unread. Every 5 minutes the IDLE is ended and new mail is looked up anyway, so a missed push costs at most
5 minutes (`mail: new mail pushed` in the log means the push worked).

Every new message is matched against `MAIL_RULES` in `vbt_map.py` (sender / body substring + subject regex,
currently one rule: vb&t's "Ben je nog steeds geïnteresseerd in", see vb&t above); a
matching rule runs its action and the result goes to Telegram. The last handled UID is stored in
`settings` (`mail_uid`); the first run only records the current UID, so old mail is never acted on.

To write a rule, look at a real email on the Pi:
`./secrets.sh run --mail-dump 'FROM "noreply@example.nl"'` prints the newest match, its text and links.

## Telegram notifications

New listings inside the box are sent by a Telegram bot after each scrape (`notify_new` in `vbt_map.py`,
plain HTTPS to the Bot API, no extra software). Messages from a bot notify like any other chat; a bot
needs no phone number of its own. Without a `telegram` token in the secrets nothing is sent.

- Bot created with @BotFather (`/newbot`), which gives the token.
- `telegram` section of the secrets: `{"token": ..., "chat_id": ..., "map_url": "https://raspi.tail3ad68b.ts.net/"}`
  (`chat_id` may be a list, e.g. for a second person or a group with the bot in it).
- **React button:** messages about Van der Linden, ikwilhuren.nu and Vesteda homes have a "⚡" button that reacts like
  the one on the map. It is a callback button: the press goes to Telegram and the server picks it up by long polling
  (`telegram_watch()`, `getUpdates`), so the phone does not need Tailscale and the Pi needs no open port. Presses
  only count from a chat in `chat_id`, but from every member of that group. The button then shows
  "✅ Gereageerd (name)", or comes back with a ❌ reply saying why it failed.
- To find the chat id: send the bot a message (in a group: `/start@<botname>`) and look for `message from chat_id` in
  `journalctl -u vbt-map.service`. `./secrets.sh run --telegram-chats` only works while the service is stopped
  (Telegram allows one `getUpdates` poller).
- `./secrets.sh run --test-notify` sends a test message to every configured channel.

## Signal notifications

New listings inside the box are sent with signal-cli after each scrape (`notify_new` in `vbt_map.py`);
without a `signal` account in the secrets nothing is sent.

- signal-cli 0.14.10 is installed in `/opt` (Java 25 from Debian, `openjdk-25-jre-headless`).
- signal-cli does **not** ship libsignal for Linux aarch64. `libsignal_jni.so` was cross-compiled from
  `signalapp/libsignal` at the matching tag (v0.106.1, see the `libsignal-client-*.jar` name) in a
  `rust:1-bookworm` container with `gcc-aarch64-linux-gnu`, a CMake toolchain file for BoringSSL
  (`CMAKE_TOOLCHAIN_FILE_aarch64_unknown_linux_gnu`, otherwise BoringSSL is built for the host and linking
  fails with "file in wrong format"), then added to the jar as `libsignal_jni_aarch64.so`
  (original kept as `.jar.orig`). **Redo this after upgrading signal-cli.**
- The Pi is a linked device of our own Signal account (`signal-cli link`; the QR/link request
  expires after a few minutes, scan it from Signal's own "Link new device" scanner).
- **Finding:** messages from a linked device come from our own account, and Signal never notifies
  you about your own messages, so Note to Self (or a group) arrives silently. For notifications that
  buzz, the Pi needs its own Signal account (separate number), or use another channel such as ntfy.
- signal-cli-rest-api (Docker) wraps the same signal-cli, so it would not be lighter on a Pi 3.
- WhatsApp has no personal-account CLI: the official route is the Business Platform (business
  account, separate number, template messages); unofficial companion-device libraries (whatsmeow,
  Baileys) break the terms of service and risk a ban.
