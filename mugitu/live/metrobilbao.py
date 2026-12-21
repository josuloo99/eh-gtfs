"""Live Metro Bilbao arrivals, from the operator's public website API.

    GET https://api.metrobilbao.eus/api/stations/<station code>?lang=eu

Each station is addressed by its three-letter code (`URD` for Urduliz, the same as the `code` column of the GTFS
stops). The JSON answer includes two platforms, each with the next trains: line (L1/L2), destination, minutes and the
expected arrival/departure time in local time with seconds. There is no vehicle id.

The module is deliberately defensive: an answer without the known `platforms.Platforms` structure counts as a
failure (the site changed), valid empty platforms as "no trains". All callers share a cache, one request per station
at a time, a token-bucket rate limit and a circuit breaker with exponential back-off.

Being polite: requests share one token bucket, background tracker requests leave a reserved share for
interactive station views, answers are cached and repeated failures pause the client with exponential back-off.

Environment: METRO_BILBAO_LIVE=0 switches it off; METRO_BILBAO_RATE sets requests per second (default 1.0);
METRO_BILBAO_LANGUAGE sets the lang query parameter (default eu).
"""
import gzip
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime

from ..gtfs.store import TZ
from .lurraldebus import _Bucket

log = logging.getLogger("moveuskadi")

BASE = os.environ.get("METRO_BILBAO_API", "https://api.metrobilbao.eus/api/stations/")
UA = "mugitu/1.0 (personal use; low-rate, cached)"
ENABLED = os.environ.get("METRO_BILBAO_LIVE", "1") != "0"


def _env_float(name, default):
    try:
        return max(0.05, float(os.environ.get(name, default)))
    except ValueError:
        return default


RATE = _env_float("METRO_BILBAO_RATE", 1.0)
BURST = 2
BG_RESERVE = 1               # tokens background requests must leave for interactive ones
MAX_PARALLEL = 1
TIMEOUT = 12
TTL_OK = 30                 # an answer with trains is reused for this long (s)
TTL_EMPTY = 120             # a station without trains is not asked again for this long
STALE_MAX = 300             # while the service fails, answers up to this old are still served
MAX_BYTES = 1 << 20
_LANG = os.environ.get("METRO_BILBAO_LANGUAGE", "eu")
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,12}$")


def _parse_time(value):
    """ISO local datetime from the API ('2026-12-21T22:04:32') -> epoch, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.timestamp()
    except ValueError:
        return None


def valid_code(code):
    return bool(code and _CODE_RE.match(str(code)))


def parse_station(obj, now=None):
    """Parse a station JSON answer -> (status, arrivals).

    status: 'ok', 'empty' or 'unparsed'. Each arrival: {line, headsign, direction, minutes, time}."""
    if not isinstance(obj, dict) or "platforms" not in obj:
        return "unparsed", []
    platforms = obj.get("platforms")
    if not isinstance(platforms, dict) or not isinstance(platforms.get("Platforms"), list):
        return "unparsed", []
    out = []
    for plat in platforms.get("Platforms") or []:
        if not isinstance(plat, list):
            continue
        for x in plat:
            if not isinstance(x, dict):
                continue
            headsign = str(x.get("Destination") or "").strip()
            line = str(x.get("line") or "").strip()
            try:
                minutes = int(x.get("Minutes"))
            except (TypeError, ValueError):
                minutes = None
            exp = _parse_time(x.get("Time"))
            if exp is None and minutes is not None:
                exp = (now or time.time()) + max(minutes, 0) * 60
            if not headsign or exp is None:
                continue
            out.append({
                "line": line,
                "headsign": headsign,
                "direction": str(x.get("Direction") or "").strip(),
                "minutes": minutes if minutes is not None else max(0, int(round((exp - (now or time.time())) / 60))),
                "time": exp,
            })
    return ("ok" if out else "empty"), out


class Client:
    def __init__(self, rate=None, fetch=None):
        self.bucket = _Bucket(RATE if rate is None else rate, BURST)
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self.cache = {}                    # code -> result dict
        self.locks = {}
        self.meta = threading.Lock()
        self.fail = 0
        self.open_until = 0.0
        self.last_ok = 0.0
        self.last_error = ""
        self.sent = deque(maxlen=4000)
        self.errors = deque(maxlen=200)
        self._fetch = fetch or self._http

    def _http(self, code):
        req = urllib.request.Request(BASE + code + "?lang=" + _LANG, headers={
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
                log.warning("api.metrobilbao.eus failing (%s); pausing requests for %ds", why, delay)

    def _succeeded(self):
        with self.meta:
            self.fail, self.open_until, self.last_ok = 0, 0.0, time.time()

    def _lock(self, key):
        with self.meta:
            return self.locks.setdefault(key, threading.Lock())

    def peek(self, code):
        return self.cache.get(str(code))

    def get(self, code, max_age=TTL_OK, background=False, wait=4.0):
        """Live departures of a station code: {status, arrivals, fetched, stale} or None."""
        if not ENABLED or not valid_code(code):
            return None
        code = str(code)
        now = time.time()

        def fresh(h, t):
            return bool(h and t - h["fetched"] <= (max(max_age, TTL_EMPTY) if h["status"] == "empty" else max_age))
        hit = self.cache.get(code)
        if fresh(hit, now):
            return hit
        with self._lock(code):
            hit = self.cache.get(code)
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
                    text = self._fetch(code)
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
            status, arrivals = parse_station(obj, fetched)
            if status == "unparsed":
                self._failed("unrecognised answer")
                return dict(stale, stale=True) if stale else None
            self._succeeded()
            res = {"station_code": code, "status": status, "arrivals": arrivals, "fetched": fetched,
                   "t_asked": t0, "stale": False, "ms": int((fetched - t0) * 1000)}
            self.cache[code] = res
            return res

    def stats(self):
        now = time.time()
        state = "off" if not ENABLED else "paused" if now < self.open_until else \
            "live" if self.last_ok and now - self.last_ok < 600 else "idle"
        return {"state": state, "requests_hour": sum(1 for t in self.sent if now - t < 3600),
                "errors_hour": sum(1 for t in self.errors if now - t < 3600), "cached": len(self.cache),
                "last_ok": int(self.last_ok) or None, "last_error": self.last_error,
                "paused_for": max(0, int(self.open_until - now))}


client = Client()
