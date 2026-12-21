"""Live Dbus stop arrivals and vehicle positions, from the Dbus mobile app's web service.

The public Open Data feed writes GPS fixes long after they are taken (about 100-215 s old when they reach us),
so it cannot be used for a fresh map position. The official Android app talks to a much faster JSON service:

    http://app.dbus.eus/SSIIMovilWSv2/ws/cons/tiemposParada?codParada=<GTFS stop_id>&idioma=eu
    http://app.dbus.eus/SSIIMovilWSv2/ws/cons/datosVehiculo?codVehiculo=<id>&codEmpresa=1&petItinerario=false

`tiemposParada` gives the next buses at a stop (line, destination, whole minutes) and is also used for the station
view. `datosVehiculo` gives the current GPS position of one vehicle; it refreshes every few seconds and is called
only for vehicles currently in service (see core.py). `codParada` is the GTFS stop_id (not the website's internal
`parada_id`). There is no bulk vehicle endpoint in the app, so one request per active vehicle is needed.

Being polite: requests share one token bucket (DBUS_RATE per second, a small burst, a few in parallel), interactive
stop requests keep a reserved share of the budget over background tracker requests, answers are cached, and repeated
failures pause the client with exponential back-off (circuit breaker).

Environment: DBUS_LIVE=0 switches it off; DBUS_RATE sets requests per second (default 2.0).
"""
import gzip
import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque

from .lurraldebus import _Bucket

log = logging.getLogger("moveuskadi")

BASE = os.environ.get("DBUS_API", "http://app.dbus.eus/SSIIMovilWSv2/ws/cons/")
FLEET_URL = os.environ.get("DBUS_FLEET_URL", "https://dbus.eus/konpainia/autobusen-flota/")
UA = "mugitu/1.0 (personal use; low-rate, cached)"
ENABLED = os.environ.get("DBUS_LIVE", "1") != "0"


def _env_float(name, default):
    try:
        return max(0.05, float(os.environ.get(name, default)))
    except ValueError:
        return default


RATE = _env_float("DBUS_RATE", 2.0)
BURST = 4
BG_RESERVE = 1               # tokens background requests must leave for interactive ones
MAX_PARALLEL = 3
TIMEOUT = 10
TTL_STOP = 30                # a stop arrival answer is reused for this long (s)
TTL_EMPTY = 120              # a stop/vehicle with no information is not asked again for this long
TTL_VEH = 20                 # a vehicle position is reused for this long (s)
TTL_ITIN = 6 * 3600          # an itinerary definition hardly ever changes (s)
TTL_ITIN_EMPTY = 1800
FLEET_TTL = 6 * 3600         # fleet list refresh period (s)
STALE_MAX = 300              # while the service fails, answers up to this old are still served
MAX_BYTES = 1 << 20
_ID_RE = re.compile(r"^\d{1,8}$")
_LANG = os.environ.get("DBUS_LANGUAGE", "eu")

_EMPTY_STATES = {"NO DESC", "NO DATOS", "SIN SERVICIO", "SIN_SERVICIO", "NO ITINERARIOS"}

# The fleet page lists the numbers of the buses; used only to discover active vehicle ids when the public vehicle
# feed is empty (at night the Open Data feed publishes no vehicles even when some buses are running).
FLEET_FALLBACK = (
    410, 411, 412, 413, 414, 415, 416, 420, 421, 422, 423, 424, 425, 426, 427, 428, 430, 431, 432, 433, 434, 435,
    436, 437, 441, 442, 443, 444, 481, 482, 483, 484, 485, 486, 487, 489, 564, 566, 567, 568, 569, 570, 580, 581,
    582, 583, 584, 585, 729, 730, 731, 732, 733, 734, 737, 738, 739, 740, 741, 742, 743, 745, 746, 747, 750, 751,
    752, 780, 785, 786, 787, 788, 789, 790, 791, 792, 793, 794, 795, 796, 797, 798, 799, 800, 801, 802, 803, 804,
    805, 806, 807, 808, 809, 810, 811, 812, 813, 814, 815, 816, 817, 820, 821, 822, 823, 824, 825, 826, 827, 828,
    829, 830, 831, 845, 846, 847, 848, 849, 850, 851, 852, 853, 854, 855, 856, 857, 858, 859, 860, 861, 862, 864,
    865, 866, 867, 868, 869, 870, 871, 872, 873, 874, 875, 876, 877, 878, 879, 880, 881, 882,
)
_fleet = {"t": 0.0, "ids": list(FLEET_FALLBACK)}
_fleet_lock = threading.Lock()


def valid_id(value):
    return bool(value is not None and _ID_RE.match(str(value)))


def parse_stop(obj):
    """Parse a `tiemposParada` JSON object -> (status, arrivals).

    status: 'ok' (arrivals is not empty), 'empty' (a valid answer without buses) or 'unparsed' (unknown answer).
    Each arrival: {line, headsign, minutes, hour, itinerary, created}."""
    if not isinstance(obj, dict) or "estado" not in obj:
        return "unparsed", []
    state = str(obj.get("estado") or "").strip()
    if state == "DATOS":
        out = []
        for t in obj.get("tiempos") or []:
            if not isinstance(t, dict):
                continue
            it = t.get("itinerario") or {}
            ln = it.get("linea") or {}
            line = str(ln.get("cod") or "").strip()
            try:
                minutes = int(t.get("minutos"))
            except (TypeError, ValueError):
                continue
            if not line or minutes < 0:
                continue
            out.append({
                "line": line,
                "headsign": str(it.get("destino") or "").strip(),
                "minutes": minutes,
                "hour": str(t.get("hora") or "").strip(),
                "itinerary": str(it.get("id") or "").strip(),
                "created": str(t.get("creacion") or "").strip(),
            })
        return ("ok" if out else "empty"), out
    if state in _EMPTY_STATES:
        return "empty", []
    return "unparsed", []


def parse_fleet(page):
    """Bus numbers listed on the Dbus fleet page (the "Autobus zenbakiak:" lines)."""
    ids = set()
    for m in re.finditer(r"Autobus[^<]{0,40}zenbakiak?\s*:([^<]*)", page, re.I):
        for x in re.findall(r"\b\d{3,4}\b", html.unescape(m.group(1))):
            ids.add(int(x))
    return sorted(ids)


def fleet_ids():
    """Known Dbus bus numbers, refreshed from the official fleet page every few hours."""
    now = time.time()
    with _fleet_lock:
        if _fleet["ids"] and now - _fleet["t"] < FLEET_TTL:
            return list(_fleet["ids"])
    ids = []
    try:
        req = urllib.request.Request(FLEET_URL, headers={
            "User-Agent": UA, "Accept": "text/html", "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read(MAX_BYTES)
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        ids = parse_fleet(raw.decode("utf-8", "replace"))
    except Exception as e:
        log.warning("dbus fleet page failed: %s", e)
    with _fleet_lock:
        if ids:
            _fleet["ids"], _fleet["t"] = ids, now
        elif not _fleet["ids"]:
            _fleet["ids"], _fleet["t"] = list(FLEET_FALLBACK), now
        return list(_fleet["ids"])


def parse_itinerary(obj):
    """Parse a `paradasItinerario` JSON object -> (status, [{"id", "cod"}, ...])."""
    if not isinstance(obj, dict) or "estado" not in obj:
        return "unparsed", []
    state = str(obj.get("estado") or "").strip()
    if state == "DATOS":
        out = []
        for x in obj.get("lista") or []:
            if not isinstance(x, dict):
                continue
            sid, cod = str(x.get("id") or "").strip(), str(x.get("cod") or "").strip()
            if sid and cod:
                out.append({"id": sid, "cod": cod})
        return ("ok" if out else "empty"), out
    if state in _EMPTY_STATES:
        return "empty", []
    return "unparsed", []


def parse_vehicle(obj):
    """Parse a `datosVehiculo` JSON object -> (status, data).

    status: 'ok' (data has lat/lon), 'empty' (vehicle not in service) or 'unparsed'."""
    if not isinstance(obj, dict) or "estado" not in obj:
        return "unparsed", None
    state = str(obj.get("estado") or "").strip()
    if state == "DATOS":
        v = obj.get("vehiculo") or {}
        pos = v.get("pos") or {}
        try:
            lat, lon = float(pos.get("lat")), float(pos.get("lon"))
        except (TypeError, ValueError):
            return "unparsed", None
        if abs(lat) < 1 or abs(lon) < 1:
            return "unparsed", None
        return "ok", {"id": str(v.get("cod") or ""), "lat": lat, "lon": lon,
                      "itinerary": str(obj.get("idItinerarioActual") or ""),
                      "stop": str(obj.get("idParadaActual") or "")}
    if state in _EMPTY_STATES:
        return "empty", None
    return "unparsed", None


class Client:
    def __init__(self, rate=None, fetch=None):
        self.bucket = _Bucket(RATE if rate is None else rate, BURST)
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self.cache = {}                    # stop_id -> result dict
        self.vcache = {}                   # vehicle_id -> result dict
        self.icache = {}                   # itinerary_id -> result dict
        self.locks = {}
        self.meta = threading.Lock()
        self.fail = 0                      # consecutive failures
        self.open_until = 0.0              # circuit breaker
        self.last_ok = 0.0
        self.last_error = ""
        self.sent = deque(maxlen=4000)
        self.errors = deque(maxlen=200)
        self._fetch = fetch or self._http

    def _http(self, path):
        req = urllib.request.Request(BASE + path, headers={
            "User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read(MAX_BYTES)
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")

    def _failed(self, why, retry_after=0):
        with self.meta:
            self.fail += 1
            self.last_error = why[:120]
            self.errors.append(time.time())
            if self.fail >= 3 or retry_after:
                delay = max(retry_after, min(30 * 2 ** (self.fail - 3), 600))
                self.open_until = time.time() + delay
                log.warning("app.dbus.eus failing (%s); pausing requests for %ds", why, delay)

    def _succeeded(self):
        with self.meta:
            self.fail, self.open_until, self.last_ok = 0, 0.0, time.time()

    def _lock(self, key):
        with self.meta:
            return self.locks.setdefault(key, threading.Lock())

    def peek_stop(self, stop_id):
        return self.cache.get("s:" + str(stop_id))

    def peek_vehicle(self, vehicle_id):
        return self.vcache.get("v:" + str(vehicle_id))

    def peek_itinerary(self, itinerary_id):
        return self.icache.get("i:" + str(itinerary_id))

    def active_vehicles(self, max_age, now=None):
        """[(vehicle_id, result)] of vehicles with a fresh successful GPS answer."""
        now = now or time.time()
        out = []
        for skey, res in list(self.vcache.items()):
            if skey.startswith("v:") and res.get("status") == "ok" and now - res.get("fetched", 0) <= max_age:
                out.append((skey[2:], res))
        return out

    def _get(self, cache, prefix, key, path, parser, empty_ttl, max_age, background, wait):
        skey = prefix + str(key)
        now = time.time()

        def fresh(h, t):
            return bool(h and t - h["fetched"] <= (empty_ttl if h["status"] == "empty" else max_age))
        hit = cache.get(skey)
        if fresh(hit, now):
            return hit
        with self._lock(skey):
            hit = cache.get(skey)
            now = time.time()
            if fresh(hit, now):
                return hit
            stale = hit if hit and now - hit["fetched"] <= STALE_MAX else None
            if now < self.open_until:
                return dict(stale, stale=True) if stale else None
            if not self.bucket.take(wait, BG_RESERVE if background else 0):
                return dict(stale, stale=True) if stale else None
            with self.slots:
                t0 = time.time()
                self.sent.append(t0)
                try:
                    text = self._fetch(path)
                except urllib.error.HTTPError as e:
                    ra = e.headers.get("Retry-After", "") if e.headers else ""
                    self._failed("HTTP %s" % e.code, int(ra) if ra.isdigit() and e.code in (429, 503) else 0)
                    return dict(stale, stale=True) if stale else None
                except Exception as e:
                    self._failed(type(e).__name__)
                    return dict(stale, stale=True) if stale else None
            fetched = time.time()
            try:
                obj = json.loads(text)
            except ValueError:
                self._failed("bad JSON")
                return dict(stale, stale=True) if stale else None
            status, payload = parser(obj)
            if status == "unparsed":
                self._failed("unrecognised answer")
                return dict(stale, stale=True) if stale else None
            self._succeeded()
            res = {"status": status, "payload": payload, "fetched": fetched, "t_asked": t0,
                   "stale": False, "ms": int((fetched - t0) * 1000)}
            cache[skey] = res
            return res

    def get_stop(self, stop_id, max_age=TTL_STOP, background=False, wait=4.0):
        """Live arrivals at a stop: {status, arrivals, fetched, stale} or None."""
        sid = str(stop_id)
        if not ENABLED or not valid_id(sid):
            return None
        res = self._get(self.cache, "s:", sid,
                        "tiemposParada?codParada=%s&idioma=%s" % (sid, _LANG),
                        lambda o: parse_stop(o), TTL_EMPTY, max_age, background, wait)
        if res is not None:
            res.setdefault("stop_id", sid)
            res.setdefault("arrivals", res.get("payload") or [])
        return res

    def get_vehicle(self, vehicle_id, max_age=TTL_VEH, background=False, wait=5.0):
        """Current GPS position of one vehicle: {status, data, fetched, stale} or None."""
        vid = str(vehicle_id)
        if not ENABLED or not valid_id(vid):
            return None
        res = self._get(self.vcache, "v:", vid,
                        "datosVehiculo?codVehiculo=%s&codEmpresa=1&petItinerario=false" % vid,
                        lambda o: parse_vehicle(o), TTL_EMPTY, max_age, background, wait)
        if res is not None:
            res.setdefault("vehicle_id", vid)
            res.setdefault("data", res.get("payload"))
        return res

    def get_itinerary(self, itinerary_id, max_age=TTL_ITIN, background=False, wait=5.0):
        """Stops of one app itinerary (id -> GTFS stop code): {status, stops, fetched, stale} or None."""
        iid = str(itinerary_id)
        if not ENABLED or not valid_id(iid):
            return None
        res = self._get(self.icache, "i:", iid, "paradasItinerario?idItinerario=%s" % iid,
                        parse_itinerary, TTL_ITIN_EMPTY, max_age, background, wait)
        if res is not None:
            res.setdefault("itinerary_id", iid)
            res.setdefault("stops", res.get("payload") or [])
        return res

    def stats(self):
        now = time.time()
        state = "off" if not ENABLED else "paused" if now < self.open_until else \
            "live" if self.last_ok and now - self.last_ok < 600 else "idle"
        return {"state": state, "requests_hour": sum(1 for t in self.sent if now - t < 3600),
                "errors_hour": sum(1 for t in self.errors if now - t < 3600),
                "cached": len(self.cache), "vehicles_cached": len(self.vcache),
                "itineraries_cached": len(self.icache),
                "last_ok": int(self.last_ok) or None, "last_error": self.last_error,
                "paused_for": max(0, int(self.open_until - now))}


client = Client()
