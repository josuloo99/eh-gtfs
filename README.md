# Mugitu

Live map + next departures/arrivals for buses, trains, metro and trams across Euskal Herria (Euskadi, Nafarroa and
Ipar Euskal Herria), built on open GTFS and GTFS-RT feeds. The three areas are handled the same way: every operator
has a region (`eus`, `nav`, `ipar`) and the UI lists them side by side.

## Data sources

| Area | Source | Operators |
|---|---|---|
| Euskadi | Open Data Euskadi / MovEuskadi (`data-index.json`, read by `mugitu/core.py`) | all of them (Euskotren, Bizkaibus, Lurraldebus, ...) |
| Ipar Euskal Herria | transport.data.gouv.fr (configured in `mugitu/gtfs/sources.py`) | Txik Txak |
| Ipar Euskal Herria | SNCF open data (GTFS, GTFS-RT, RFN line shapes) | SNCF trains: TER, Intercités, TGV (Hendaye, Biarritz, Bayonne, Cambo, Donibane Garazi...) |
| Nafarroa | Spanish Ministry's National Access Point, NAP (`mugitu/gtfs/sources.py`, needs `NAP_API_KEY`) | Interurbano de Navarra, Villavesas (Comarca de Pamplona) |
| Nafarroa | PDFs typed by hand (`feeds/`, see below) | La Baztanesa (Elizondo - Pamplona - Donostia) |
| Several areas | NAP and renfe.com | ALSA (NAP), Renfe Cercanias, Renfe Larga y Media Distancia |

Adding an operator outside the MovEuskadi index is one entry in `mugitu/gtfs/sources.py` (dataset id, resource ids, region and
optional quirks). Everything after that (import, real time, UI) is shared.

### La Baztanesa (no GTFS: transcribed from PDFs)

La Baztanesa publishes three scanned PDFs (https://www.labaztanesa.com/c_horarios.html), images without a text layer,
so there is nothing to download or parse. The timetable was read from the PDFs and typed once into
`feeds/labaztanesa.json`; `mugitu/gtfs/staticfeeds.py` turns it into a GTFS at import time and from there it is an operator like
any other (no real time).

- **Checkable:** `tables` repeats each printed table column by column (a `null` is a grey cell), so every row can be
  compared with the PDF by eye. `corrections` lists the two typos of the PDFs that were fixed (a swapped
  Arraioz/Irurita pair on Sunday evenings and a `21.10`), `known_discrepancies` the one cell on which two PDFs disagree.
- **Calendar:** "lunes a sábados laborables" and "domingos y festivos" as printed. The Sunday timetable also runs on the
  2026 holidays of Navarra, and there is no service on 25 December and 1 January. **The file is valid for 2026 only**
  (`validity.to`): when the operator publishes the next year, retype the changed rows, update `validity` and
  `calendar`, and the operator is re-imported on the next start (the import stamp is a hash of the files).
- **Mugaire is the transfer point** (green cells in the PDFs). Where two tables give identical times for the same
  stretch of road, it is stored once so a stop never lists one bus twice: Elizondo to Donostia is stored from Elizondo
  to Mugaire (the rest is the Pamplona to Donostia bus), Donostia to Pamplona from Mugaire to Pamplona (before that it is
  the Donostia to Elizondo bus). The `twin` fields name the table each was checked against; the times agree to the minute.
- **Stop positions** are not in the PDFs. Each stop has an `osm` reference and a `confidence`: *high* = an OpenStreetMap
  stop with that name or address (often mapped as "Parada de la Baztanesa"), *medium* = right place, exact side or
  position of the stop unknown (e.g. the clinic for "Ambulatorio Solchaga"), *low* = a guess among the OSM stops of the
  town (Lesaka-Puente, Bera-Aguerra). Coordinates come from OpenStreetMap contributors (ODbL).
- **Shapes** (`feeds/labaztanesa_shapes.json`) are the roads between the stops, drawn once with
  `python3 tools/make_shapes.py labaztanesa` (public OSRM server, OpenStreetMap roads) and committed; the app never
  calls the router. Run it again only when stops or patterns change.

To add another operator that only has PDFs: copy the structure of `feeds/labaztanesa.json`, add an entry with
`"static_feed": "<name>"` to `mugitu/gtfs/sources.py`, and run `tools/make_shapes.py <name>`.

### NAP (Nafarroa, ALSA)

`nap.transportes.gob.es` publishes timetables behind a personal API key. Get yours on the NAP site and give it to
the app in the environment variable `NAP_API_KEY`; it is never written in the code, the logs or `data/`:

    NAP_API_KEY=your-key python3 server.py            # local run
    echo 'NAP_API_KEY=your-key' >> .env               # Docker: .env next to docker-compose.yml (git ignores it)

How it works: the API (key sent in the `ApiKey` header) says which file is current for a dataset and when it was
updated; that date is the change stamp, so a timetable is downloaded again only when it changes. The download link
the API returns is pre-signed and expires after 15 minutes, so it is asked for just before downloading and fetched
without the key. Without a key (or with a wrong one) nothing new is downloaded, and the operators already imported
keep working; the log says `NAP_API_KEY is not set`.

Datasets: 963 Interurbano de Navarra (Gobierno de Navarra), 976 Villavesas (Infotuc), 932 ALSA. They have no
real-time feed. ALSA publishes one GTFS for all of Spain; only the trips that call inside Euskal Herria are kept
(whole lines, so their far ends appear too). The Interurbano feed has no trip headsigns, so each trip gets the town
of its last stop. Villavesas stops are named by street only (no town), as published.

### API keys (Txik Txak)

The Txik Txak feeds are hosted by Mecatran and need `?apiKey=...`, which may change. No key is stored in the code.
`mugitu/gtfs/sources.py` resolves the URLs from the portal at run time: it asks the dataset API of transport.data.gouv.fr for the
resources, follows the permanent data.gouv.fr link (a 302 that always points to the publisher's current keyed URL),
and falls back to the dataset's `original_url` and then to the last URLs that worked (`data/sources.json`).
They are resolved again every 30 minutes and immediately after a 401/403 from a feed or from the GTFS download
(at most once every 5 minutes per operator), so a rotated key heals itself.

### Txik Txak real-time quality

The portal's validator reports thousands of errors on this GTFS-RT feed; checked against the live feed:

- The validator's "times must increase" error (E022) and the missing `vehicle_id` are harmless here.
- The feed publishes an update for every trip of the day, tracked or not. A bus that is really followed has a delay
  that is never exactly 0 s and stays constant along the trip; about half of the trips have exactly 0 s on every
  stop, which is just the timetable. Those are not shown as "live" and draw no vehicle; only their SKIPPED stops are
  kept.
- SKIPPED stops are mostly real: they match the roadworks/detours of the alerts feed (same stops skipped by every
  trip of the line). They are shown as "Stop not served", not as a cancelled trip.
- An arrival/departure pair where one event is hours off and the other is sane (seen: -3.8 h) uses the sane one.
- There is no vehicle-position feed, so buses are placed from the trip updates and drawn dashed, like Euskotren.
  The trips without live data are drawn from the timetable (theoretical vehicles).

### SNCF trains (Ipar Euskal Herria)

SNCF publishes one GTFS for the whole of France (`Export_OpenData_SNCF_GTFS_NewTripId.zip`, whose trip ids match the
real-time feeds) and national GTFS-RT trip updates and service alerts (through `proxy.transport.data.gouv.fr`). It is
configured like Renfe, as a national feed (`store.BBOX_AGENCIES`): the importer keeps only the trips with a stop inside
Euskal Herria (about 960 trips: Bordeaux - Dax - Bayonne - Hendaye, Bayonne - Cambo - Donibane Garazi, Bayonne - Pau,
Paris - Hendaye...) and the real-time entities are cut to them.

- `trip_headsign` is the train number, so every trip gets the name of its last stop as destination
  (`headsign_last_stop`); a few night trains have no route name (`INCONNU`) and are named "first stop → last stop".
- The GTFS-RT trip-updates feed covers every train in the next 60 minutes, including on-time ones (0 s delay), and
  its trip ids match the static GTFS directly. Every update is therefore treated as live (`trip_updates_live`): a
  zero delay means on time, not "no information". No vehicle GPS is published, so live trains are placed from their
  updated stop times (estimated vehicles), and only inside Euskal Herria.
- Trains outside the 60-minute trip-updates window are still drawn from the timetable as theoretical vehicles
  (`schedule_fallback`), skipping the ones the live feed already covers.
- The static GTFS has no `shapes.txt` (SNCF publishes timetables only), so its lines and vehicles would be straight
  lines between stations. `feeds/sncf_shapes.json` holds the real track geometry for every stop pattern, generated
  once from SNCF's Réseau Ferré National line shapes (`formes-des-lignes-du-rfn` dataset on data.sncf.com) with
  `python3 tools/make_sncf_shapes.py` and committed; the importer attaches the matching shape to each trip
  (`pattern_shapes`). Re-run it only if the SNCF timetable's stop patterns change.

## Run

    python3 server.py            # http://127.0.0.1:8000  (use --host 0.0.0.0 --port N to change)

Python 3.9+ standard library only, no pip install needed. On first start the server downloads every
operator's GTFS zip and builds SQLite databases in `data/db/` (about 40 s). It refreshes them when the
index (`data-index.json`) reports a newer timetable. Real-time `.pb` feeds are fetched on demand
(15 s cache) and decoded by a built-in protobuf reader (`mugitu/live/gtfsrt.py`).

## Project layout

    server.py            launcher (same as `python3 -m mugitu`)
    mugitu/              the backend, standard library only
      server.py          HTTP server, JSON API, security headers
      core.py            operators, vehicles, departures, trackers (ties the rest together)
      paths.py           repository folders: data/, feeds/, static/
      gtfs/              timetable data: store.py (SQLite import/queries), sources.py (where each feed comes from),
                         staticfeeds.py (hand-typed feeds), region.py (territory outline)
      live/              real-time providers: gtfsrt.py (protobuf reader), dbus.py, metrobilbao.py, lurraldebus.py, bizkaibus.py, villavesa.py
      planning/          directions: planner.py, walk.py (walking router client), places.py + places.json
    static/              the web app (HTML, JS, CSS, service worker, icons)
    feeds/               timetables typed by hand from PDFs (+ their shapes)
    tools/               one-off generators (make_places.py, make_region.py, make_shapes.py, make_sncf_shapes.py)
    data/                downloaded GTFS and SQLite databases (runtime, not in git)

## Notes

- A backend is required: the opendata hosts send no CORS headers and the `.pb` files need decoding.
- Many operators publish empty feeds (15-byte files). The UI shows "scheduled" for those.
- Euskotren publishes trip updates but no vehicle positions: train positions are estimated from
  the trip updates and shown with a dashed outline.
- Vehicles on the map come in three kinds (`kind` in `/api/vehicles`), most to least eye-catching:
  `gps` (real position from the operator: solid pill with a coloured ring), `est` (estimated from live
  arrival data, Euskotren / Lurraldebus / Txik Txak: dashed outline) and `sched` (operator without any live data,
  e.g. Navarra interurban: position computed from the timetable only, drawn faded with a dotted
  outline below the others; zoomed out, the count bubbles include every kind alike). Each kind can be shown or hidden in the Filters tab.
- AlavaBus encodes entity timestamps as local time; `LOCAL_EPOCH` in `mugitu/core.py` corrects this.
- The Renfe feeds cover all of Spain; see "Limited to Euskal Herria" below.
- Renfe's servers give the same file slightly different `Last-Modified` / `ETag` values (seconds apart), so a file
  counts as new only when its date differs by more than 10 minutes or its size changes (`sources._same_file`);
  otherwise every start would download and import it again.

## Cache busting

`index.html` is rendered by the server: every local css / js / image / manifest it references gets
`?v=<hash of the file's content>`, so a changed file gets a new URL and browsers fetch it again. Versioned URLs are
served `Cache-Control: public, max-age=31536000, immutable`; `index.html`, `sw.js` and any URL without the current
hash are always revalidated (ETag, `304 Not Modified` when unchanged); `/api/*` is `no-cache` (not `no-store`, which
would keep the page out of the back/forward cache). Nothing to do on deploy, the hashes are computed from the files at
run time. The service worker serves versioned files cache first (they never go stale; instant and offline) and
everything else network first, and keeps only the newest version of each file.

## Security headers

Every response carries `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`,
`Permissions-Policy` (only geolocation, for "nearby stops"), `X-Frame-Options: DENY` and
`Cross-Origin-Opener-Policy: same-origin`; `/api/*` also `Cross-Origin-Resource-Policy: same-origin`, and
`Strict-Transport-Security` when the reverse proxy says the request was HTTPS (`X-Forwarded-Proto`).

The page has a Content-Security-Policy built when `index.html` is rendered (`server.csp_for`): scripts only from this
origin, the external scripts the page itself loads (analytics) and its inline scripts **by hash**, so editing an
inline script needs no change; styles only as attributes, no `<style>` blocks; images and requests only to this origin,
OpenFreeMap and OpenStreetMap tiles; workers from `blob:` (MapLibre); no framing; no plugins. If you add another
external host (a tile server, an API) add it to `MAP_HOSTS` / `RASTER_HOSTS` in `mugitu/server.py`, or the browser blocks it
(the console shows the violation).

## Colour scheme

The page follows the system's light/dark setting. The theme button pins `light` or `dark` only when that differs
from the system; pressing it again returns to "follow the system" (nothing stored). The choice is mirrored in
`<meta name="color-scheme">` and applied before first paint by a small inline script in `index.html`.

## Map

Two basemaps, chosen in the Filters tab:

- **Simple** (default): [OpenFreeMap](https://openfreemap.org) vector tiles, free and without an API key. The style
  follows the theme: **Positron** in the light theme, **Fiord** in the dark one. Place names are in **Basque**: the
  tiles carry every OpenStreetMap language as `name:xx`, and `static/app.js` (`basqueLabels`) changes the style's label
  expressions from the English name to `name:eu`, falling back to the local name where a place has no Basque name
  (so the labels are only as Basque as OpenStreetMap is: Iruñea, Baiona, Miarritze, Jaka, Tutera, but Bilbao, whose
  `name:eu` in OSM is "Bilbao"). The language of these labels is fixed and does not follow the interface language.
- **Detailed**: the standard OpenStreetMap raster tiles (dark theme: inverted).

The app draws the map with Leaflet; vector tiles are drawn by MapLibre GL inside it through the official
[`@maplibre/maplibre-gl-leaflet`](https://github.com/maplibre/maplibre-gl-leaflet) binding. Both are vendored in
`static/vendor/maplibre/` (maplibre-gl 5.24.1, binding 0.1.4, pinned; the 5.x line is used because 6.x is ES-module only
and this app has no bundler). To update, download the same files from the same npm paths. The style is fetched from
`tiles.openfreemap.org/styles/{positron,fiord}` when the map starts; changing theme swaps the style on the same map.
If the browser has no WebGL or OpenFreeMap cannot be reached, the map falls back to the OpenStreetMap raster tiles.
The dark style (Fiord) draws a few lighter rectangles over the open sea; they also appear with plain MapLibre and no code of this app, so they come from OpenFreeMap's style or data.

## Zoom levels

All kinds of stops (bus, train, metro, tram, funicular) appear from zoom 16. Live vehicles are drawn one by
one from zoom 15; zoomed further out they are grouped into count bubbles (click one to zoom in), so the opening
view of the whole territory shows where the service is running. Picking a line, a trip or up to three operators
shows their vehicles one by one at any zoom. The thresholds are `STOP_MIN_ZOOM` and `VEHICLE_MIN_ZOOM` in
`static/app.js`.

## Stops on the map

A stop is a dot coloured by its mode (bus, train, metro, tram, funicular); rail stops are slightly larger. In a
stop's panel, the line chips work like the transport-mode chips: nothing picked shows every line, picking one shows
only it, picking more adds them (live and by date) whenever two or more lines call there.

## Limited to Euskal Herria

Everything shown is limited to Euskal Herria (outline: OpenStreetMap relation 11107464, simplified to about
1000 points in `mugitu/gtfs/region.py`; `python3 tools/make_region.py` rebuilds it). The rule is applied to every operator
when its timetable is imported: **a trip is kept only if at least one of its stops is inside the territory**.
A trip that is kept keeps all its stops, so a line that leaves the territory still shows where it goes; a line
whose stops are all outside is not stored, so it appears nowhere (map, lines, search, departures, alerts).
Real-time entities (vehicles, trip updates, alerts) of the Renfe national feeds, or of any operator with cut
trips, are filtered to the kept trips, lines and stops. An operator with nothing inside is reported as
"no stops inside Euskal Herria" in the Sources tab. The border is approximate (a couple of hundred metres).
Changing `store.IMPORT_TAG` re-imports every operator, the old database serving until the new one is ready.

## Timetable for another date

The station and line views have a date bar at the top. In a station, today shows every remaining scheduled service
of the current service day from now onward with live data merged in, including after-midnight calls (GTFS times
`>= 24:00`, shown with tomorrow as their clock day); picking another date shows that day's theoretical timetable
(no real-time data is merged). The line view always shows the timetable of its date
(today by default); trips opened from it show the same date.
The selectable range is today minus `SCHEDULE_PAST_DAYS` (default 7) to today plus `SCHEDULE_FUTURE_DAYS`
(default 60), narrowed to the period each operator's published GTFS covers (calendar and calendar_dates),
so it is often shorter, e.g. Euskotren publishes about 6 weeks.
API: `/api/departures?...&whole_day=1` (today's full day with live data), `/api/departures?...&date=YYYYMMDD`
(theoretical timetable), `/api/route_schedule?agency&route&date`, `/api/trip?...&sched=1`.

## Lurraldebus live arrivals

The seven "(Lurraldebus)" operators in Gipuzkoa publish empty GTFS-RT feeds. The official Android app calls a JSON
API per stop (`POST https://app.lurraldebus.eus/search/ajax_parada_info_app.json` with `{"paradaId": "<stop_id>"}`,
same stop ids as the GTFS), which gives the same next buses as the public real-time page
(`https://lurraldebus.eus/real/result/0/<stop_id>`) in a much smaller response (~3 kB vs ~400 kB, ~60 kB gzipped)
with `TiempoEstimado` including seconds, occupancy and the pick-up/drop-off flag. `mugitu/live/lurraldebus.py`
uses that API first and falls back to the HTML page if it fails or changes shape (`mugitu/core.py`, section
"Lurraldebus live arrivals", does the rest):

- Both Renfe timetables are read straight from Renfe, not from the MovEuskadi copy: Cercanias
  (`ssl.renfe.com/ftransit/Fichero_CER_FOMENTO/fomento_transit.zip`) and long/medium distance
  (`ssl.renfe.com/gtransit/Fichero_AV_LD/google_transit.zip`, Alvia/Intercity/Regional/Avant; no high speed
  reaches Euskal Herria). Long-distance lines have no name in the feed, so they are named
  "first stop → last stop". Only Cercanias has real time: Renfe's national feeds (`gtfsrt.renfe.com`:
  vehicle positions, trip updates, alerts), set in `mugitu/gtfs/sources.py` next to the static GTFS.
- Each prediction is matched to the scheduled trip it most likely belongs to (same line, closest scheduled time,
  same direction) and stored as a synthetic trip update. Station departures then show live times, trip pages show
  the delay carried to the other stops, and buses appear on the map as estimated (dashed) vehicles, like Euskotren.
- The page has no trip id, so the match is an inference. On lines with a long headway a very late bus can be
  attributed to the wrong trip (its position stays right, its "late/early" label may not).
- Predictions have seconds from the app API (whole minutes when falling back to the web page) and can disagree
  slightly between stops; positions are clamped along the timetable so a bus is never drawn past a stop whose
  announced arrival is still in the future.
- Occupancy is the number of passengers on board, as published by the site.
- Destinations use the site's wording (learned per line and direction), not the lowercase GTFS route name.
- "Drop-off only" / "Pick-up only" stops are flagged.
- A stop with no information, or the site being down, simply falls back to the timetable.

Keeping the load on the operator's servers low (the app API is ~3 kB per stop and the fallback page ~400 kB):

- One shared cache and one request per stop at a time, whatever the number of users: 30 s for a stop somebody
  opened, 100 s for the map tracker, 2 min for "no information" answers.
- A stop view only calls the site when the timetable has a bus there in the next ~75 minutes.
- The map tracker runs only while a client shows buses (zoom >= 16, or a line/operator filter) and only covers
  trips that reach the visible area. It picks the fewest stops that see every active trip (greedy set cover),
  e.g. roughly 20 stops for a city view and 58 for the whole province, refreshed every 2 minutes at most.
- Token bucket (default 1 request/s, 2 parallel connections) with part of the budget reserved for users, so the
  tracker never delays someone opening a stop. Circuit breaker with exponential back-off (and `Retry-After`)
  when the site fails; data up to 5 min old is served meanwhile. A page layout change is detected and treated as
  a failure instead of "no buses".

Settings (optional environment variables, e.g. under `environment:` in `docker-compose.yml`):
`LURRALDEBUS_LIVE=0` disables everything, `LURRALDEBUS_TRACK=0` disables only the map tracker,
`LURRALDEBUS_RATE` (requests/s, default 1.0) and `LURRALDEBUS_MAX_STOPS` (default 60) tune the limits. The Info tab shows the source status per
operator.

## Old GPS fixes (Bizkaibus, Alavabus, Tuvisa, ...)

Some Open Data Euskadi vehicle feeds are written well after the GPS fixes are taken. Bizkaibus snapshots are 130-215 s
old when the app gets them (not moved the median error is about 700 m, advanced 450 m); Alavabus 120 s, Tuvisa
95 s; Renfe, 11 s, is not moved. `core.advance_fix` moves each fix forward along the bus's route (the
trip's shape) by the age of the fix, following the timetable: the point where the bus was seen becomes a scheduled
time, that time is advanced by the age of the fix, and the schedule gives the position. The bus must be on its route
(within 120 m) and between the stops around the one it is heading to; the move is limited to 240 s. Buses that do not
match (no shape, off route) stay where they were reported. The vehicle card says when a position was moved, and by
about how much; the time shown is still the fix's.

This was measured on Dbus (339 pairs: median 409 m behind before, about 100 m after; later 906 pairs: median 91 m,
90th percentile 286 m), but **Dbus no longer uses it**: its public feed is still old (100-215 s), and its own app API
gives fresh GPS and stop arrivals instead (see below). Bizkaibus was measured; the other operators have not been
measured yet. Metro Bilbao no longer uses its old vehicle positions either: it now estimates train positions from
its live station arrivals (see below). `ADVANCE_FIXES=bizkaibus,alavabus,tuvisa` changes the list and
`ADVANCE_FIXES=none` turns it off.

### Dbus: live arrivals and GPS from the app API

The official Android app (`https://dbus.eus/descargas/dbus-22.apk`) uses a fast JSON service at
`http://app.dbus.eus/SSIIMovilWSv2/ws/cons/` (`mugitu/live/dbus.py`):

- `tiemposParada?codParada=<GTFS stop_id>&idioma=eu` gives every line's next buses at a stop in ~0.1 s (whole
  minutes, no vehicle id). `codParada` is the **GTFS stop_id** (`34` for Boulevard 17), not the website's internal
  `parada_id` (`1587`, from the WordPress markers XML, whose per-line maps have duplicates and zero-padded ids).
  Each prediction is matched to a scheduled Dbus trip (same line, closest time, destination tokens) and stored as a
  synthetic trip update: the station view shows live times, the trip page carries the delay, and the planner uses it.
- `datosVehiculo?codVehiculo=<id>&codEmpresa=1&petItinerario=false` gives one vehicle's current GPS position, refreshed
  every few seconds. The public GTFS-RT vehicle list is read **only as the index of active vehicle ids and their
  scheduled trip**; its coordinates and timestamps are ignored and `advance_fix` is not used for Dbus. There is no
  bulk vehicle endpoint in the app, so the tracker asks one request per active vehicle while somebody is polling
  `/api/vehicles`. At night the Open Data vehicle feed is empty even when some buses run: then the tracker probes
  the bus numbers listed on Dbus's fleet page in small background batches, and ties a new vehicle to its route and
  stops through the app's itinerary definition (`paradasItinerario`). If a trip has no fresh GPS observation, its
  position is interpolated from the `tiemposParada` arrivals (`est` vehicles), using a small stop set cover polled
  in the background.
- Requests are rate limited to 2 per second by default (token bucket, burst 4, interactive stop requests keep a
  reserved share), cached, and circuit-broken with back-off. `DBUS_LIVE=0` disables everything, `DBUS_RATE` changes
  the requests per second, `DBUS_MAX_STOPS` (default 40) limits the fallback stop poller, `DBUS_PROBE_BATCH`
  (default 40) limits fleet-id probes per tracker cycle when the public roster is empty, and `DBUS_LANGUAGE` changes
  the `idioma` parameter (default `eu`).

### Metro Bilbao: live arrivals from the website API

The Metro Bilbao website calls `https://api.metrobilbao.eus/api/stations/<code>?lang=eu` for a station (for example
`URD` for Urduliz). The three-letter code is already the GTFS `stops.code` of the platform stop (every one of the 42
Metro Bilbao stations has it), so no external mapping is needed. The answer's `platforms.Platforms` lists the next
trains per platform: line (`L1`/`L2`), destination, minutes and the expected local time with seconds.

`mugitu/live/metrobilbao.py` reads it (one cached request per station, ~0.5 s, token-bucket rate limited and
circuit-broken). `core.py` matches each train to its scheduled trip (closest departure, destination tokens) and
stores it as a synthetic trip update. The station view, trip pages and planner use these live times, and the map
estimates vehicle positions by interpolating between the live station calls, like Lurraldebus (the GTFS-RT vehicle
positions are no longer used for Metro Bilbao). While a client is looking at a map area with the metro, a small
greedy stop-set tracker refreshes the stations needed to cover every active trip; it shares the rate limit with
interactive station requests. `METRO_BILBAO_LIVE=0` disables it, `METRO_BILBAO_RATE` sets requests per second
(default 1.0), `METRO_BILBAO_MAX_STOPS` (default 30) limits stations per tracker round and `METRO_BILBAO_LANGUAGE`
changes the `lang` parameter (default `eu`).

### Bizkaibus: positions from the stop arrival service

Bizkaibus publishes one snapshot of all its buses (a single timestamp), rebuilt about every two minutes, and numbers
the vehicles of each snapshot afresh (`<snapshot time>_<n>`), so the ids change every time: the app identifies a bus by
its trip instead (stable markers, and no junk label). Advancing the snapshot along the timetable is not enough for
buses that run fast on long stretches, but bizkaia.eus has a service that tells, for a stop, how many minutes **and
metres** the next two buses of every line still have to travel (`mugitu/live/bizkaibus.py`, no key, 0.5 s per answer). The metres
place the bus on its route right now.

- **Matching.** The answer has no bus id: the line's buses before the stop are taken from the latest snapshot in the
  order of their distance to it, and the first bus listed is the first of them that has not already gone by (a bus
  cannot move backwards) and could have got there at a possible speed (28 m/s) since its snapshot; the second listed is
  the next one. A match becomes an observation (`trip`, metres along the route, time) that is advanced along the
  timetable by its age for as long as it is at most 90 s old; after that, or without one, the snapshot is advanced along
  the timetable. The vehicle card says which one was used.
- **Who is asked.** Only while a client shows buses on the map (the same map areas the Lurraldebus tracker follows),
  only about buses in view, and the fewest stops that show them: stops 350 m to 8 km ahead of each bus, chosen greedily
  by how many buses they reveal (two per line). A city view needs about 50 stops per round (about 8 buses per request
  for the best ones). No request is made when nobody is looking. Requests are rate limited (`BIZKAIBUS_RATE`, default
  1.5 per second for everybody, two at a time), a stop is not asked again within 25 s, and repeated failures pause the
  client (circuit breaker). `BIZKAIBUS_LIVE=0` turns the whole thing off. The stop code is the GTFS `stop_id` **padded
  to four digits** (`0307`; `307` is "unknown").
- **Measured.** The tracker was run for 20 minutes with a Bilbao view (1,227 requests, no errors) and every answer and
  snapshot recorded and replayed. At the fix time of each later snapshot, the position the app would have shown was
  compared with where the bus really was (1,393 comparisons): median error 159 m (90th percentile 495 m) with the stop
  service, against 332 m (1,031 m) for the snapshot advanced along the timetable, and 640 m (1,800 m) for the snapshot
  as published. Only 0.6% of the buses were more than 1.5 km off. An observation older than 90 s is no better than the
  advanced snapshot, which is why it is not used for longer. A rule rejecting matches that travelled far more than the
  timetable allows made no difference, so there is none.
- **Cost.** A vehicle list takes about 50 ms more to build (0.05 s to 0.10 s). The stop service also gives live
  arrival minutes for the stop view; that is not used yet.

## Villavesas live GPS

Villavesas (Comarca de Pamplona) publishes no GTFS-RT, but its web map (tuvillavesa.es/eu/interactive-map) shows
live buses from a SIRI-VM service, one request per line (`mugitu/live/villavesa.py`). The positions are real GPS, so they are
drawn as `gps` vehicles, like Bizkaibus or Dbus.

- The service needs a bearer token (a JWT valid for 5 minutes). The web page gets it from a Next.js server action
  without any login; `mugitu/live/villavesa.py` calls the same action when it needs a token. Nothing is configured or stored.
  The action is identified by a hash that changes when the site is rebuilt: when it stops answering, the page's
  scripts are scanned for hashes and each one is tried until one returns a JWT.
- Each `VehicleJourneyRef` is the GTFS `trip_id` of the NAP dataset, so a bus is tied to its scheduled trip (trip
  page, headsign, route shape). Lines that are not in that GTFS (R1-R5 on match days, A to the airport) are drawn
  with the name and colour the service publishes. SIRI sends no heading: it is taken from the bus's movement, or
  from the direction of the trip's route at that point.
- Being polite to their server: nothing is requested while nobody uses the app, the result is shared by all
  clients and refreshed in the background every 30 s at most, only the lines with a trip scheduled now are asked
  for (about 25 by day, a few at night), 3 requests run at once, and the lines the GTFS lacks are asked for less
  often when they are empty. If the service fails, the last positions are kept for 90 s and then the operator goes
  back to theoretical (timetable) positions.
- Positions are therefore up to about a minute old. Optional environment variables: `VILLAVESA_LIVE=0` turns it
  off, `VILLAVESA_TTL` (seconds, default 30) changes the refresh period.

## Directions (journey planner)

The top bar has a *Directions* button (and every stop has "from here" / "to here"): pick a start and a destination
and the app finds how to get there by walking and by every operator's services, mixing them freely.

- **Start and destination** can be your location, a stop or station, a town or neighbourhood (a gazetteer of
  4,883 places in `mugitu/planning/places.json`, searched in Basque, Spanish and French, offline), or any point: choose it on the
  map, or right-click / long-press the map ("Directions from here / to here"). A pinned point can be dragged.
- **When**: *Now* uses the live data (delays, cancellations, skipped stops, Lurraldebus arrivals) exactly as the stop
  screens do; *Leave* and *Arrive* take a date and a time and use the published timetables only. "Earlier options" and
  "Later options" look further. A journey that is not today says which day it is.
- **Result**: up to a handful of options (fastest, fewest changes, the next departures), each with its legs, stops,
  live delay, the service alerts of its lines, walking directions (turn by turn, in the interface language) and the
  route on the map. A direct walk is offered when it is short. The selected option has a share button which copies
  (or hands to the native share sheet) a text summary and a `#plan&…` link that reopens the same ends, time, walk
  limit and selected journey; the address bar keeps that link while the planner is open.

### How it works

- `mugitu/planning/planner.py` reads every operator's timetable into memory once (about 5 s, 300 MB for all of Euskal Herria): trips
  that call at the same stops are grouped into patterns with their times in columns. It then runs **RAPTOR** (rounds of
  "ride one more vehicle") for the fastest journey with 1, 2, 3, 4 and 5 vehicles. Searching backwards in time
  ("arrive by") is the same search over a mirrored timetable. A search takes 0.1 to 2 seconds.
- After the fastest arrival the search is run backwards from it, to leave as late as possible without arriving later
  (no pointless waiting at the first stop); the next options start after that.
- **Walking** is a separate service, **[Valhalla](https://github.com/valhalla/valhalla)** (pedestrian profile),
  built from the OpenStreetMap extracts of Euskadi, Nafarroa and Aquitaine (which holds Iparralde). It times the
  stops worth walking to at both ends (the nearest stop of every line, and the stations: one matrix request),
  checks every change on foot that a journey uses, and gives the path and the turn-by-turn steps. A change that
  turns out longer than the straight-line estimate is forbidden and the search runs again.
  (Valhalla was chosen over GraphHopper because it builds one graph from several regional extracts, has a many to many
  matrix, and is a single container.)
- **Without Valhalla** (`VALHALLA_URL` empty, or the service down, or still building) everything still works with walking
  times estimated from the straight line, and the screen says so.
- Not covered: fares, accessibility of stops, bikes, and real-time data for a future date.

### Running it

With Docker nothing is needed: `docker compose up -d` starts the app **and** the `valhalla` service. On its first start
Valhalla downloads about 400 MB of OpenStreetMap data and builds its graph: **about 10 minutes, up to 3 GB of RAM while
building**, then 2 GB of RAM and 1.5 GB of disk at rest. The graph is kept in the `valhalla-data` volume, so later starts take
seconds. The app is usable meanwhile (walking times are estimated until the graph is ready). To refresh the map data,
remove the volume (`docker compose down && docker volume rm <project>_valhalla-data`). To run without it, delete the
`valhalla` service and the `VALHALLA_URL` line from `docker-compose.yml`.

Without Docker, run Valhalla yourself (for example `docker run -p 8002:8002 -v $PWD/valhalla:/custom_files -e
tile_urls="<the three extracts of docker-compose.yml>" ghcr.io/nilsnolde/docker-valhalla/valhalla:3.5.1`) and start the
app with `VALHALLA_URL=http://127.0.0.1:8002 python3 server.py` (that is also the default address).

| Variable | Default | Meaning |
|---|---|---|
| `VALHALLA_URL` | `http://127.0.0.1:8002` | Walking router. Empty disables it. |
| `WALK_SPEED_KMH` | `4.8` | Walking speed used by the router and by the estimates. |

### API

- `GET /api/plan?from=<point>&to=<point>&mode=now|dep|arr&date=YYYYMMDD&time=HH:MM&max_walk=1000&lang=eu`, where a point
  is `ll:<lat>,<lon>` or `st:<operator>|<station id>`; `from_name` / `to_name` label them. `t=<epoch>` replaces date
  and time and `live=1` keeps live data when paging. Returns the journeys (legs, times, shapes, steps, alerts) or an
  `error` (`no_route`, `no_stops_near`, `out_of_area`, `date_out_of_range`, `warming_up`, ...).
- `GET /api/geocode?q=<text>` (towns, neighbourhoods and stops) or `?lat=&lon=` (the place a point is near).
- `GET /api/station?agency=<operator>&station=<station id>`: name, position and modes of one station, used when
  opening a shared journey link.
- `GET /api/plan_status`: whether the timetable index is ready and which walking engine is in use.

### The gazetteer

`mugitu/planning/places.json` comes from OpenStreetMap (ODbL). To refresh it: `python3 tools/make_places.py` (asks the Overpass API once,
keeps the places inside the territory outline of `mugitu/gtfs/region.py`).


## Docker

The image is built by GitHub Actions (`.github/workflows/docker.yml`) on every push to `master` and published to
the GitHub Container Registry as `ghcr.io/josuloo99/mugitu` (the name is fixed, whatever the repository is called)
for `linux/amd64` and `linux/arm64` (so it runs on a Raspberry Pi too). Tags: `latest` (master), `sha-<commit>`
(every push) and `1.2.3` / `1.2` for git tags like `v1.2.3`.

Run it anywhere, without cloning the code or building anything, with just `docker-compose.yml` (no `.env`
needed):

    docker compose up -d             # pulls the image, http://localhost:8000
    docker compose pull && docker compose up -d    # update to the latest image

The first start imports all timetables (about a minute); they are kept in the `mugitu-data` volume. The compose file
also starts the walking router for the directions screen (see "Directions": its first start builds a graph, about
10 minutes).
To use another port, change the left number in `ports:`. The container runs as `APP_UID:APP_GID` (default
1000:1000); only if you replace the `mugitu-data` volume with a host folder, set them in a `.env` next to the
compose file to your own ids (the output of `id -u` and `id -g`, e.g. `APP_UID=1000`, `APP_GID=1000`) and make the folder writable by them.
The container needs outbound HTTPS access to
opendata.euskadi.eus, transport.data.gouv.fr, app.mecatran.com (and download.geofabrik.de, from the `valhalla` container, on its first start) and, in the browser, tiles.openfreemap.org and tile.openstreetmap.org. Put a reverse proxy (Caddy, nginx, Traefik) in
front for HTTPS if you expose it publicly; installing the app on a phone requires HTTPS.

First publish: GitHub keeps a new package private. After the first workflow run open the repository's
Packages, then mugitu, then Package settings and set the visibility to Public (or run `docker login ghcr.io`
with a token that has `read:packages` on the machine that pulls). In the repository settings, Actions must be
allowed to write packages (Settings, Actions, General, Workflow permissions).

To build from your own checkout instead (for example while changing the code):

    docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build

## Install as an app (phone)

The UI is a Progressive Web App: it has a manifest (`static/manifest.webmanifest`), icons and a service
worker (`static/sw.js`) that keeps the app shell available offline. Live data and map tiles still need a connection.

- Android / Chrome: open the site, then use the "Install app" button in the Info tab (or the browser menu, "Install app").
- iPhone / Safari: Share, then "Add to Home Screen".

It opens full screen with the Mugitu name and icon. Installing and the service worker require HTTPS
(or `localhost`), so put a reverse proxy with a certificate in front when you expose it publicly.
The icon sources are `static/icon.svg` (rounded) and `static/icon-maskable.svg`; the PNGs were rendered from them
with `rsvg-convert -w <size> -h <size>`.
