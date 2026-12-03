#!/usr/bin/env python3
"""
GO × WorldPop: sex and age around IFRC GO emergencies
=====================================================

Pick an emergency from the last few months and see the sex- and age-
disaggregated population (WorldPop) of the districts named in its field
reports, measured inside each district's bounding box from IFRC GO.

How the location is found
  1. GO  /api/v2/event/              -> event.field_reports[].id
  2. GO  /api/v2/field-report/{id}/  -> districts_details[] (id, name, code)
  3. GO  /api/v2/district/{id}/      -> bbox (GeoJSON polygon). If that lookup
                                        fails, the district code is matched in
                                        the country's district list instead.
  4. WorldPop R2025A age-sex rasters for the district's country and year
     (one GeoTIFF per sex and five-year age group). The bbox window of each
     raster is read and its valid pixels (finite, > 0, not nodata) summed.

Two grids
  1km   (default) UN-adjusted files of a few MB each. The 40 files for a
        country and year are downloaded once into worldpop_rasters/ next to
        this script and reused for every box in that country.
  100m  Only the box is read from WorldPop's server (HTTP range requests),
        because a full country at 100 m runs to several GB.

Run it
  pip install rasterio numpy                 (only the WorldPop step needs them)
  python go_worldpop_explorer.py             opens http://127.0.0.1:8765
  python go_worldpop_explorer.py --check     tests GO, WorldPop and rasterio

Options
  --months 6            period shown when the page opens
  --year 2026           WorldPop year, 2015-2030 (default: this year)
  --grid 1km|100m       default grid (can be switched in the page)
  --host HOST           interface to bind (default 127.0.0.1; use 0.0.0.0 in Docker/VMs)
  --data-dir DIR        where downloaded rasters go
  --tiles URL           your own basemap tile template, {z}/{x}/{y}
  --port 8765  --no-browser  --cache FILE

Box results are kept in go_worldpop_cache.json next to this file, so a box is
computed once per year and grid. The page loads Leaflet and two Google Fonts
from public CDNs; without them it still works, minus the basemap.
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import hashlib
import json
import math
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.1"
USER_AGENT = f"go-worldpop-explorer/{VERSION} (Python {sys.version_info[0]}.{sys.version_info[1]})"

CONFIG = {
    "go_api": "https://goadmin.ifrc.org/api/v2",
    "worldpop_base": "https://data.worldpop.org/GIS/AgeSex_structures/Global_2015_2030/R2025A",
    "data_dir": None,
    "months": 6,
    "year": 2026,
    "grid": "1km",
    "tiles": None,
    "tiles_attribution": None,
}
WORLDPOP_RELEASE = "R2025A"
WORLDPOP_YEARS = list(range(2030, 2014, -1))            # R2025A covers 2015-2030
AGE_CLASSES = [0, 1, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90]
GRIDS = ("1km", "100m")
MAX_EVENT_PAGES = 30
LOCK = threading.Lock()
STATS = {"go_calls": 0}


def log(tag, message):
    line = f"{time.strftime('%H:%M:%S')} [{tag}] {message}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:   # e.g. a Windows console code page
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)


def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# HTTP client
# --------------------------------------------------------------------------
class UpstreamError(Exception):
    """A GO or WorldPop request failed. status is the HTTP code, if any."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def _host(url):
    return urllib.parse.urlsplit(url).netloc


def _short(url):
    parts = urllib.parse.urlsplit(url)
    query = re.sub(r"geojson=[^&]*", "geojson=...", parts.query)
    text = parts.path + ("?" + query if query else "")
    return text if len(text) <= 110 else text[:107] + "..."


def http_get_json(url, timeout=60, retries=2, tag="GO"):
    last_error = None
    for attempt in range(retries + 1):
        with LOCK:
            STATS["go_calls"] += 1
        started = time.time()
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise UpstreamError(f"{_host(url)} sent a response that isn't JSON")
            log(tag, f"{_short(url)}  ok {time.time() - started:.1f}s")
            return data
        except urllib.error.HTTPError as error:
            payload = None
            try:
                payload = json.loads(error.read().decode("utf-8"))
            except Exception:
                pass
            message = f"{_host(url)} answered HTTP {error.code}"
            if isinstance(payload, dict):
                detail = payload.get("error_message") or payload.get("detail")
                if isinstance(detail, str) and detail:
                    message += f": {detail}"
            last_error = UpstreamError(message, status=error.code, payload=payload)
            log(tag, f"{_short(url)}  HTTP {error.code}")
            if error.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise last_error
        except UpstreamError:
            raise
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError) as error:
            reason = str(getattr(error, "reason", error))
            if "CERTIFICATE_VERIFY_FAILED" in reason:
                reason += " (on macOS, run 'Install Certificates.command' in your Python folder)"
            last_error = UpstreamError(f"Couldn't reach {_host(url)}: {reason}")
            log(tag, f"{_short(url)}  failed: {reason}")
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise last_error
    raise last_error


# --------------------------------------------------------------------------
# Caches
# --------------------------------------------------------------------------
class TTLCache:
    def __init__(self, ttl_seconds):
        self.ttl = ttl_seconds
        self._data = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            item = self._data.get(key)
            if item and time.time() - item[0] < self.ttl:
                return item[1]
        return None

    def set(self, key, value):
        with self._lock:
            self._data[key] = (time.time(), value)
        return value

    def values(self):
        with self._lock:
            now = time.time()
            return [value for stamp, value in self._data.values() if now - stamp < self.ttl]


class JsonStore:
    """WorldPop results on disk, so a box is computed once per year."""

    def __init__(self, path):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._data = {}
        if self.path and self.path.exists():
            try:
                self._data = json.loads(self.path.read_text("utf-8"))
            except (OSError, ValueError):
                log("cache", f"Couldn't read {self.path}; starting with an empty cache")

    def get(self, key):
        with self._lock:
            return self._data.get(key)

    def set(self, key, value):
        with self._lock:
            self._data[key] = value
            if not self.path:
                return
            try:
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps(self._data), "utf-8")
                os.replace(tmp, self.path)
            except OSError as error:
                log("cache", f"Couldn't write {self.path}: {error}")

    def __len__(self):
        with self._lock:
            return len(self._data)


EVENT_LISTS = TTLCache(30 * 60)
CHAINS = TTLCache(30 * 60)
FIELD_REPORTS = TTLCache(60 * 60)
DISTRICTS = TTLCache(6 * 60 * 60)
COUNTRY_DISTRICTS = TTLCache(6 * 60 * 60)
WP_STORE = JsonStore(None)  # replaced in main()


# --------------------------------------------------------------------------
# Step 1: events in the period
# --------------------------------------------------------------------------
def months_ago(today, months):
    year, month = today.year, today.month - months
    while month <= 0:
        month += 12
        year -= 1
    return dt.date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def iso_date(value):
    if isinstance(value, str) and len(value) >= 10:
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _countries(items):
    return [{"id": c.get("id"), "iso": c.get("iso"), "iso3": c.get("iso3"), "name": c.get("name")}
            for c in items or [] if isinstance(c, dict)]


def slim_event(raw):
    fr_ids = []
    for report in raw.get("field_reports") or []:
        report_id = report.get("id") if isinstance(report, dict) else report
        if isinstance(report_id, int) and report_id not in fr_ids:
            fr_ids.append(report_id)
    dtype = raw.get("dtype")
    return {
        "id": raw.get("id"),
        "name": (raw.get("name") or "").strip(),
        "dtype": dtype.get("name") if isinstance(dtype, dict) else None,
        "countries": _countries(raw.get("countries")),
        "start": (raw.get("disaster_start_date") or "")[:10] or None,
        "created": (raw.get("created_at") or "")[:10] or None,
        "severity": raw.get("ifrc_severity_level_display"),
        "glide": raw.get("glide") or None,
        "appeals": [a.get("code") for a in raw.get("appeals") or [] if isinstance(a, dict) and a.get("code")],
        "fr_ids": sorted(fr_ids, reverse=True),
        "has_fr_field": "field_reports" in raw,
    }


def fetch_events(months, refresh=False):
    if not refresh:
        cached = EVENT_LISTS.get(months)
        if cached:
            return cached
    today = dt.date.today()
    cutoff = months_ago(today, months)
    query = urllib.parse.urlencode({
        "disaster_start_date__gte": cutoff.isoformat(),
        "ordering": "-disaster_start_date",
        "limit": 100,
    })
    url = f"{CONFIG['go_api']}/event/?{query}"
    events, seen, pages = [], set(), 0
    while url and pages < MAX_EVENT_PAGES:
        page = http_get_json(url)
        pages += 1
        results = page.get("results") or []
        in_window = 0
        for raw in results:
            start = iso_date(raw.get("disaster_start_date"))
            if start and start >= cutoff and raw.get("id") not in seen:
                seen.add(raw.get("id"))
                events.append(slim_event(raw))
                in_window += 1
        if results and in_window == 0:
            break   # newest first, so every later page is older than the period
        url = page.get("next")
    events.sort(key=lambda e: (e["start"] or "", e["id"] or 0), reverse=True)
    log("GO", f"{len(events)} emergencies since {cutoff} ({pages} page{'s' if pages != 1 else ''})")
    return EVENT_LISTS.set(months, {"cutoff": cutoff.isoformat(), "today": today.isoformat(),
                                    "months": months, "events": events, "fetched_at": now_iso()})


def find_event(event_id):
    for listing in EVENT_LISTS.values():
        for event in listing["events"]:
            if event["id"] == event_id:
                return event
    return None


# --------------------------------------------------------------------------
# Step 2: field reports -> districts
# --------------------------------------------------------------------------
FIGURE_FIELDS = [
    ("num_affected", "affected", "Red Cross Red Crescent"),
    ("gov_num_affected", "affected", "government"),
    ("other_num_affected", "affected", "other sources"),
    ("num_potentially_affected", "potentially affected", "Red Cross Red Crescent"),
    ("gov_num_potentially_affected", "potentially affected", "government"),
    ("other_num_potentially_affected", "potentially affected", "other sources"),
    ("num_displaced", "displaced", "Red Cross Red Crescent"),
    ("gov_num_displaced", "displaced", "government"),
    ("other_num_displaced", "displaced", "other sources"),
]


def fetch_field_report(report_id):
    cached = FIELD_REPORTS.get(report_id)
    if cached:
        return cached
    try:
        report = http_get_json(f"{CONFIG['go_api']}/field-report/{report_id}/")
    except UpstreamError as error:
        if error.status not in (404, 405):
            raise
        page = http_get_json(f"{CONFIG['go_api']}/field-report/?id={report_id}")
        matches = [r for r in page.get("results") or [] if r.get("id") == report_id]
        if not matches:
            raise UpstreamError(f"Field report {report_id} isn't public in GO, so its districts can't be read",
                                status=404)
        report = matches[0]
    return FIELD_REPORTS.set(report_id, report)


def slim_field_report(raw):
    details = raw.get("districts_details")
    if not details and raw.get("districts"):
        details = [d if isinstance(d, dict) else {"id": d} for d in raw["districts"]]
    districts = [{"id": d.get("id"), "name": d.get("name"), "code": d.get("code")}
                 for d in details or [] if isinstance(d, dict) and d.get("id") is not None]
    figures = []
    for field, kind, source in FIGURE_FIELDS:
        value = raw.get(field)
        if isinstance(value, (int, float)) and value > 0:
            figures.append({"field": field, "kind": kind, "source": source, "value": value})
    return {
        "id": raw.get("id"),
        "title": raw.get("title") or raw.get("summary"),
        "summary": raw.get("summary"),
        "report_date": (raw.get("report_date") or raw.get("created_at") or "")[:10] or None,
        "fr_num": raw.get("fr_num"),
        "countries": _countries(raw.get("countries_details")),
        "districts": districts,
        "figures": figures,
    }


# --------------------------------------------------------------------------
# Step 3: districts -> bounding boxes
# --------------------------------------------------------------------------
def bbox_bounds(geometry):
    """[west, south, east, north] of a GeoJSON Polygon or MultiPolygon."""
    points = []

    def walk(node):
        if isinstance(node, (list, tuple)) and node and isinstance(node[0], (int, float)):
            points.append(node)
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child)

    if isinstance(geometry, dict):
        walk(geometry.get("coordinates"))
    if not points:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def area_km2(bounds):
    west, south, east, north = bounds
    return abs(east - west) * 111.32 * math.cos(math.radians((south + north) / 2)) * abs(north - south) * 110.57


def country_district_index(country_id):
    """code -> district record for one country (the code-matching fallback)."""
    cached = COUNTRY_DISTRICTS.get(country_id)
    if cached is not None:
        return cached
    url = f"{CONFIG['go_api']}/district/?" + urllib.parse.urlencode({"country": country_id, "limit": 500})
    index, pages = {}, 0
    while url and pages < 10:
        page = http_get_json(url)
        pages += 1
        for record in page.get("results") or []:
            if record.get("code"):
                index[record["code"]] = record
        url = page.get("next")
    return COUNTRY_DISTRICTS.set(country_id, index)


def district_country(record, ref):
    """ISO3 and name of a district's country. The district detail endpoint may
    leave them out, so fall back to the field report's countries: by country id,
    by the ISO2 prefix of the district code (CD122 -> CD -> COD), or the only one."""
    countries = ref.get("countries") or []
    iso3, name = record.get("country_iso3"), record.get("country_name")
    for nested in (record.get("country"), record.get("country_details")):
        if isinstance(nested, dict):
            iso3, name = iso3 or nested.get("iso3"), name or nested.get("name")
    if not iso3 and isinstance(record.get("country"), int):
        for c in countries:
            if c.get("id") == record["country"]:
                iso3, name = c.get("iso3"), name or c.get("name")
    code = (record.get("code") or ref.get("code") or "").upper()
    if not iso3 and len(code) >= 2:
        for c in countries:
            if (c.get("iso") or "").upper() == code[:2]:
                iso3, name = c.get("iso3"), name or c.get("name")
    if not iso3 and len(countries) == 1:
        iso3, name = countries[0].get("iso3"), name or countries[0].get("name")
    return (iso3.upper() if iso3 else None), name


def resolve_district(ref):
    district_id = ref["id"]
    cached = DISTRICTS.get(district_id)
    if cached:
        return cached
    record, matched_by, note = None, None, None
    try:
        record = http_get_json(f"{CONFIG['go_api']}/district/{district_id}/")
        matched_by = "id"
    except UpstreamError as error:
        if error.status is None:
            raise          # network trouble: the fallback would fail the same way
        note = str(error)
    code = ref.get("code")
    wrong_code = record is not None and code and record.get("code") and record.get("code") != code
    if code and (record is None or not record.get("bbox") or wrong_code):
        for country_id in [c["id"] for c in ref.get("countries") or [] if c.get("id") is not None]:
            found = country_district_index(country_id).get(code)
            if found and found.get("bbox"):
                record, matched_by = found, "code"
                break
    if not record or not record.get("bbox"):
        label = f"{ref.get('name') or district_id} ({code or 'no code'})"
        raise UpstreamError(f"GO has no bounding box for {label}" + (f": {note}" if note else ""), status=404)
    bounds = bbox_bounds(record["bbox"])
    if not bounds:
        raise UpstreamError(f"The bounding box GO gives for {ref.get('name') or district_id} is empty", status=404)
    iso3, country_name = district_country(record, ref)
    return DISTRICTS.set(district_id, {
        "id": record.get("id", district_id),
        "name": record.get("name") or ref.get("name"),
        "code": record.get("code") or code,
        "country_iso3": iso3,
        "country_name": country_name,
        "bbox": record["bbox"],
        "bounds": [round(v, 6) for v in bounds],
        "centroid": record.get("centroid"),
        "area_km2": round(area_km2(bounds)),
        "matched_by": matched_by,
        "is_deprecated": bool(record.get("is_deprecated")),
    })


def build_event_chain(event_id, refresh=False):
    if not refresh:
        cached = CHAINS.get(event_id)
        if cached:
            return cached
    event = find_event(event_id)
    if event is None:
        event = slim_event(http_get_json(f"{CONFIG['go_api']}/event/{event_id}/"))
    report_ids = list(event["fr_ids"])
    if not report_ids and not event.get("has_fr_field"):
        # Event payload without a field_reports key: ask the field-report endpoint,
        # keeping only reports that really belong to this event.
        page = http_get_json(f"{CONFIG['go_api']}/field-report/?"
                             + urllib.parse.urlencode({"event": event_id, "limit": 100}))
        report_ids = [r["id"] for r in page.get("results") or []
                      if r.get("event") == event_id or (r.get("event_details") or {}).get("id") == event_id]

    reports, refs = [], {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [(rid, pool.submit(fetch_field_report, rid)) for rid in report_ids]
        for rid, future in futures:
            try:
                report = slim_field_report(future.result())
            except UpstreamError as error:
                reports.append({"id": rid, "error": str(error), "districts": [], "figures": [], "countries": []})
                continue
            reports.append(report)
            for district in report["districts"]:
                ref = refs.setdefault(district["id"], {**district, "fr_ids": [], "countries": []})
                if report["id"] not in ref["fr_ids"]:
                    ref["fr_ids"].append(report["id"])
                known = {c.get("id") for c in ref["countries"]}
                ref["countries"].extend(c for c in report["countries"] if c.get("id") not in known)

        districts = []
        for ref, future in [(ref, pool.submit(resolve_district, ref)) for ref in refs.values()]:
            try:
                district = dict(future.result())
            except UpstreamError as error:
                district = {"id": ref["id"], "name": ref.get("name"), "code": ref.get("code"), "error": str(error)}
            district["fr_ids"] = ref["fr_ids"]
            district["fr_code"] = ref.get("code")
            districts.append(district)

    reports.sort(key=lambda r: (r.get("report_date") or "", r["id"]), reverse=True)
    districts.sort(key=lambda d: (d.get("code") or "", d.get("name") or ""))
    log("chain", f"event {event_id}: {len(reports)} field report(s), {len(districts)} district(s)")
    return CHAINS.set(event_id, {"event": event, "field_reports": reports, "districts": districts,
                                 "built_at": now_iso()})


# --------------------------------------------------------------------------
# Step 4: WorldPop age-sex rasters, summed inside each bounding box
# --------------------------------------------------------------------------
class MissingRaster(Exception):
    """WorldPop has no file for this country, year and grid."""


def parse_bounds(text):
    try:
        values = [float(v) for v in text.split(",")]
    except ValueError:
        raise ValueError("bounds must be four numbers: west,south,east,north")
    if len(values) != 4 or not all(math.isfinite(v) for v in values):
        raise ValueError("bounds must be four numbers: west,south,east,north")
    west, south, east, north = values
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("bounds are outside the valid longitude/latitude range")
    return values


def raster_url(iso3, sex, age, year, grid):
    lower = iso3.lower()
    if grid == "1km":
        folder, name = "1km_ua/constrained", f"{lower}_{sex}_{age:02d}_{year}_CN_1km_R2025A_UA_v1.tif"
    else:
        folder, name = "100m/constrained", f"{lower}_{sex}_{age:02d}_{year}_CN_100m_R2025A_v1.tif"
    return f"{CONFIG['worldpop_base']}/{year}/{iso3.upper()}/v1/{folder}/{name}"


def raster_libs():
    try:
        import numpy
        import rasterio
        from rasterio.windows import Window, from_bounds
    except ImportError:
        raise RuntimeError("Reading WorldPop rasters needs rasterio and numpy. "
                           "Install them with: pip install rasterio numpy, then restart the app.")
    return numpy, rasterio, Window, from_bounds


def box_sum(src, bounds):
    """Sum of valid pixels inside bounds, the same rule as the original notebook:
    window from the bounds, offsets and lengths rounded, clipped to the raster,
    then pixels that are finite, > 0 and not nodata. Read in row chunks."""
    np, _, Window, from_bounds = raster_libs()
    window = from_bounds(*bounds, transform=src.transform).round_offsets().round_lengths()
    col0, row0 = max(0, int(window.col_off)), max(0, int(window.row_off))
    col1 = min(src.width, int(window.col_off + window.width))
    row1 = min(src.height, int(window.row_off + window.height))
    if col1 <= col0 or row1 <= row0:
        return 0.0
    nodata = src.nodata
    step = max(1, min(row1 - row0, 4_000_000 // (col1 - col0)))    # about 16 MB of float32 per read
    total = 0.0
    for row in range(row0, row1, step):
        values = src.read(1, window=Window(col0, row, col1 - col0, min(step, row1 - row)))
        valid = np.isfinite(values) & (values > 0)
        if nodata is not None and math.isfinite(nodata):
            valid &= values != nodata
        total += float(values[valid].sum(dtype=np.float64))
    return total


FILE_LOCKS = {}


def local_copy(url, job=None):
    """Download a raster once into the data folder (mirroring WorldPop's layout)."""
    relative = url[len(CONFIG["worldpop_base"]):].lstrip("/")
    path = Path(CONFIG["data_dir"]) / WORLDPOP_RELEASE / relative
    if path.exists():
        return path
    with LOCK:
        file_lock = FILE_LOCKS.setdefault(str(path), threading.Lock())
    with file_lock:                       # boxes in the same country share one download
        if path.exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=120) as response, open(partial, "wb") as out:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    if job:
                        job.add_bytes(len(chunk))
            os.replace(partial, path)
        except urllib.error.HTTPError as error:
            partial.unlink(missing_ok=True)
            if error.code == 404:
                raise MissingRaster(path.name)
            raise UpstreamError(f"data.worldpop.org answered HTTP {error.code} for {path.name}", status=error.code)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError) as error:
            partial.unlink(missing_ok=True)
            reason = str(getattr(error, "reason", error))
            if "CERTIFICATE_VERIFY_FAILED" in reason:
                reason += " (on macOS, run 'Install Certificates.command' in your Python folder)"
            raise UpstreamError(f"Couldn't download {path.name} from WorldPop: {reason}")
    log("WorldPop", f"saved {path.name} ({path.stat().st_size / 1e6:.1f} MB)")
    return path


GDAL_HTTP_OPTIONS = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",       # don't list WorldPop's folders
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_MAX_RETRY": "3",
    "GDAL_HTTP_RETRY_DELAY": "2",
    "GDAL_HTTP_TIMEOUT": "120",
    "VSI_CACHE": "TRUE",
    "GDAL_HTTP_USERAGENT": USER_AGENT,
}


def remote_box_sum(url, bounds):
    """100 m: read only the box from WorldPop's server with HTTP range requests."""
    _, rasterio, _, _ = raster_libs()
    try:
        with rasterio.Env(**GDAL_HTTP_OPTIONS):
            with rasterio.open(url) as src:
                return box_sum(src, bounds)
    except rasterio.errors.RasterioIOError as error:
        text = str(error)
        if "404" in text or "does not exist" in text or "No such file" in text:
            raise MissingRaster(url.rsplit("/", 1)[-1])
        raise UpstreamError(f"Couldn't read {url.rsplit('/', 1)[-1]} from WorldPop: {text}")


def local_box_sum(path, bounds):
    """bounds=None sums the whole raster: the national total for that layer."""
    _, rasterio, _, _ = raster_libs()
    with rasterio.open(path) as src:
        return box_sum(src, bounds if bounds is not None else list(src.bounds))


def wp_key(iso3, year, grid, bounds):
    return f"{WORLDPOP_RELEASE}|{grid}|{iso3}|{year}|" + ",".join(f"{v:.5f}" for v in bounds)


def age_label(lower, upper):
    if upper is None:
        return f"{lower}+"
    if lower == 0 and upper == 1:
        return "<1"
    return f"{lower}\u2013{upper - 1}"


class Job:
    def __init__(self, key, iso3, bounds, year, grid):
        self.id = hashlib.sha1(f"{key}|{time.time()}".encode()).hexdigest()[:20]
        self.key, self.iso3, self.bounds, self.year, self.grid = key, iso3, bounds, year, grid
        self.status, self.phase, self.done, self.bytes = "pending", "queued", 0, 0
        self.total = 2 * len(AGE_CLASSES)
        self.result = self.error = None
        self._lock = threading.Lock()

    def add_bytes(self, count):
        with self._lock:
            self.bytes += count

    def step(self):
        with self._lock:
            self.done += 1

    def progress(self):
        with self._lock:
            return {"phase": self.phase, "done": self.done, "total": self.total, "mb": round(self.bytes / 1e6, 1)}


JOBS, JOBS_BY_KEY = {}, {}
JOB_POOL = ThreadPoolExecutor(max_workers=2)
IO_POOL = ThreadPoolExecutor(max_workers=6)


def run_job(job):
    try:
        raster_libs()
        layers = [(sex, age) for age in AGE_CLASSES for sex in ("m", "f")]
        urls = {layer: raster_url(job.iso3, layer[0], layer[1], job.year, job.grid) for layer in layers}
        sums = {}
        if job.grid == "1km":
            job.phase = "download"
            futures = {IO_POOL.submit(local_copy, urls[layer], job): layer for layer in layers}
            paths = {}
            for future in as_completed(futures):
                paths[futures[future]] = future.result()
                job.step()
            job.phase, job.done = "read", 0
            for layer in layers:
                sums[layer] = local_box_sum(paths[layer], job.bounds)
                job.step()
        else:
            job.phase = "remote"
            futures = {IO_POOL.submit(remote_box_sum, urls[layer], job.bounds): layer for layer in layers}
            for future in as_completed(futures):
                sums[futures[future]] = future.result()
                job.step()
        pyramid = []
        for i, age in enumerate(AGE_CLASSES):
            upper = AGE_CLASSES[i + 1] if i + 1 < len(AGE_CLASSES) else None
            pyramid.append({"class": age, "label": age_label(age, upper),
                            "male": sums[("m", age)], "female": sums[("f", age)]})
        national = job.bounds is None
        if sum(r["male"] + r["female"] for r in pyramid) <= 0:
            raise RuntimeError(f"WorldPop's {job.iso3} rasters have nobody in them." if national else
                               f"WorldPop's {job.iso3} rasters have nobody inside this box. "
                               "The box may lie outside the country, or the country code may be wrong.")
        job.result = {"pyramid": pyramid, "computed_at": now_iso(), "iso3": job.iso3, "year": job.year,
                      "grid": job.grid, "release": WORLDPOP_RELEASE, "scope": "national" if national else "box",
                      "files": [urls[l].rsplit("/", 1)[-1] for l in layers[:2]]}
        WP_STORE.set(job.key, job.result)
        job.status = "finished"
        log("WorldPop", f"{job.iso3} {job.year} {job.grid}: {'national pyramid' if national else 'box'} computed")
    except MissingRaster as error:
        grid = "1 km" if job.grid == "1km" else "100 m"
        job.status, job.error = "error", (f"WorldPop has no {grid} age and sex file for {job.iso3} in {job.year} "
                                          f"({error}). Try another year or grid.")
    except Exception as error:     # report anything else in the page
        job.status, job.error = "error", str(error) or repr(error)
    if job.status == "error":
        log("WorldPop", f"{job.iso3} {job.year} {job.grid}: {job.error}")


def job_response(job):
    if job.status == "finished":
        return {"status": "finished", "cached": False, **job.result}
    if job.status == "error":
        return {"status": "error", "error": job.error}
    return {"status": "pending", "taskid": job.id, "progress": job.progress()}


def worldpop_submit(iso3, bounds, year, grid):
    key = wp_key(iso3, year, grid, bounds)
    cached = WP_STORE.get(key)
    if cached:
        return {"status": "finished", "cached": True, **cached}
    with LOCK:
        job = JOBS_BY_KEY.get(key)
        if job is None or job.status == "error":
            job = Job(key, iso3, bounds, year, grid)
            JOBS[job.id] = JOBS_BY_KEY[key] = job
            JOB_POOL.submit(run_job, job)
    return job_response(job)


def worldpop_national(iso3, year):
    """The whole country's age-sex pyramid, for the comparison overlay. Always
    from the 1 km files: they are small, and the box job for the same country
    and year downloads the very same files."""
    key = f"{WORLDPOP_RELEASE}|1km|{iso3}|{year}|national"
    cached = WP_STORE.get(key)
    if cached:
        return {"status": "finished", "cached": True, **cached}
    with LOCK:
        job = JOBS_BY_KEY.get(key)
        if job is None or job.status == "error":
            job = Job(key, iso3, None, year, "1km")
            JOBS[job.id] = JOBS_BY_KEY[key] = job
            JOB_POOL.submit(run_job, job)
    return job_response(job)


def worldpop_task(task_id):
    if not re.fullmatch(r"[0-9a-f]{20}", task_id):
        raise ValueError("That isn't a task id")
    job = JOBS.get(task_id)
    if job is None:
        return {"status": "error", "error": "This calculation isn't running any more (was the app restarted?). Try again."}
    return job_response(job)


# --------------------------------------------------------------------------
# Local web server
# --------------------------------------------------------------------------
INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GO × WorldPop: sex and age around emergencies</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Poppins:wght@300;400;500;600;700&display=swap">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js" defer></script>
<style>
/* Design tokens from IFRC GO's UI library (go-web-app/packages/ui/src/index.css) */
*,*::before,*::after{box-sizing:border-box}
:root{
  color-scheme:light;
  --red:#F5333F;--red-hover:#DE2934;--red-tint:rgba(245,51,63,.1);--red-wash:rgba(245,51,63,.05);
  --navy:#011E41;
  --text:rgba(0,0,0,.8);--text-black:#000;--text-light:#6F6F6F;
  --sep:rgba(0,0,0,.1);--bg-soft:#F5F5F5;--element:rgba(0,0,0,.06);--gray-40:#C6C6C6;
  --male:#236192;--female:#FF8000;--ghost:#E0E0E0;
  --shadow:0 1pt 5pt -2pt rgba(0,0,0,.375);
  --r-md:4px;--r-lg:8px;
  --font:Poppins,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  --fs-sm:.75rem;--fs-md:.875rem;--fs-lg:.9875rem;--fs-xl:1.25rem;--fs-2xl:1.5rem;--fs-3xl:1.875rem;
  --sp-3xs:.3125rem;--sp-2xs:.47rem;--sp-xs:.656rem;--sp-sm:.875rem;--sp-md:1.125rem;--sp-lg:1.47rem;--sp-xl:1.94rem;--sp-2xl:2.56rem;
}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#fff;color:var(--text);font:400 var(--fs-md)/1.5 var(--font);-webkit-font-smoothing:antialiased}
button,input,select{font:inherit;color:inherit}
a{color:var(--red);text-decoration:none}
a:hover{text-decoration:underline}
:focus-visible{outline:2px solid var(--navy);outline-offset:2px}
.num,.data td,.groups td{font-variant-numeric:tabular-nums}
.muted{color:var(--text-light)}
.err-text{color:var(--red)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
[hidden]{display:none!important}
code{font-size:.92em;padding:1px 5px;border-radius:var(--r-md);background:var(--element)}
.ext{width:.9em;height:.9em;margin-left:.3em;vertical-align:-.08em}

/* GO top bar: white, with the 2pt red rule */
.top{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:var(--sp-sm) var(--sp-xl);padding:var(--sp-sm) var(--sp-lg);background:#fff;border-bottom:2pt solid var(--red)}
.brand h1{margin:0;font-size:var(--fs-xl);font-weight:600;line-height:1.25;color:var(--text-black)}
.brand p{margin:2px 0 0;font-size:var(--fs-sm);color:var(--text-light)}
.controls{display:flex;flex-wrap:wrap;align-items:flex-end;gap:var(--sp-sm) var(--sp-md)}
.field{display:grid;gap:2px;font-size:var(--fs-sm);color:var(--text-light)}
select,input[type=search],input[type=text]{min-height:36px;padding:6px 10px;border:0;border-bottom:1pt solid transparent;border-radius:var(--r-md);background:var(--element);color:var(--text);font-size:var(--fs-md)}
select:hover,select:focus,input[type=search]:hover,input[type=search]:focus,input[type=text]:hover,input[type=text]:focus{border-bottom-color:var(--red)}

/* GO buttons: pill, red outline, filled on hover */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:36px;padding:6px 16px;border:1pt solid var(--red);border-radius:100vh;background:#fff;color:var(--red);font:500 var(--fs-md)/1.25 var(--font);text-decoration:none;cursor:pointer;transition:background-color .2s,color .2s}
.btn:hover{background:var(--red);color:#fff;text-decoration:none}
.link{border:0;background:none;padding:0;color:var(--red);font:inherit;cursor:pointer}
.link:hover{text-decoration:underline}

/* GO spinner */
.spinner{display:inline-flex;flex:none;gap:.2em;padding:.2em;border-radius:100vh;background:var(--gray-40);font-size:10px;line-height:0}
.spinner i{width:.6em;height:.6em;border-radius:50%;background:#fff;animation:go-bounce 2s infinite ease-in-out both}
.spinner i:nth-child(1){animation-delay:.5s}.spinner i:nth-child(2){animation-delay:1s}.spinner i:nth-child(3){animation-delay:1.5s}
@keyframes go-bounce{0%,80%,100%{transform:scale(0)}40%{transform:scale(1)}}

/* app shell */
.layout{display:grid;grid-template-columns:minmax(280px,340px) minmax(0,1fr)}
.index{display:flex;flex-direction:column;min-height:0;background:#fff;border-right:1pt solid var(--sep)}
.detail{min-width:0;padding:var(--sp-lg) clamp(16px,3vw,48px) 72px}
@media (min-width:901px){
  body{height:100vh;display:flex;flex-direction:column;overflow:hidden}
  .layout{flex:1;min-height:0}
  .event-list,.detail{overflow:auto}
}
@media (max-width:900px){
  .layout{grid-template-columns:1fr}
  .index{border-right:0;border-bottom:1pt solid var(--sep)}
  .event-list{max-height:46vh;overflow:auto}
  .top{padding:var(--sp-sm) var(--sp-md)}
}

/* emergencies list: GO vertical tabs */
.index-tools{display:grid;gap:var(--sp-2xs);padding:var(--sp-md) var(--sp-md) var(--sp-sm);border-bottom:1pt solid var(--sep)}
.index-tools input[type=search]{width:100%}
.check{display:flex;align-items:center;gap:8px;font-size:var(--fs-sm)}
.check input{width:16px;height:16px;margin:0;accent-color:var(--red)}
.count{margin:0;font-size:var(--fs-sm);color:var(--text-light)}
.event-list{flex:1;min-height:0;list-style:none;margin:0;padding:0 0 28px}
.month h2{margin:0;padding:var(--sp-md) var(--sp-md) var(--sp-3xs);font-size:var(--fs-sm);font-weight:600;color:var(--text-light)}
.ev{display:grid;grid-template-columns:36px minmax(0,1fr);gap:var(--sp-sm);width:100%;padding:var(--sp-xs) var(--sp-md) var(--sp-xs) calc(var(--sp-md) - 2pt);border:0;border-left:2pt solid var(--sep);background:none;text-align:left;cursor:pointer}
.ev:hover{background:var(--red-wash)}
.ev[aria-current="true"]{padding-left:calc(var(--sp-md) - 4pt);border-left:4pt solid var(--red);background:var(--red-tint)}
.ev[aria-current="true"] .ev-name{color:var(--red);font-weight:500}
.ev-day{display:flex;flex-direction:column;align-items:center;padding-top:2px}
.ev-day b{font-size:var(--fs-xl);font-weight:600;line-height:1;color:var(--text-black)}
.ev-day small{font-size:var(--fs-sm);line-height:1.4;color:var(--text-light)}
.ev-body{display:grid;gap:1px;min-width:0}
.ev-meta{display:flex;gap:10px;min-width:0;font-size:var(--fs-sm);color:var(--text-light)}
.ev-meta span:last-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ev-iso{font-weight:600;color:var(--text)}
.ev-name{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.4;color:var(--text)}
.ev-fr{font-size:var(--fs-sm);color:var(--text-light)}
.none{padding:var(--sp-md);color:var(--text-light)}
.skel{height:56px;margin:8px var(--sp-md);border-radius:var(--r-md);background:var(--bg-soft)}

/* GO page header */
.detail-inner{max-width:1180px;margin:0 auto}
.empty{max-width:560px;margin:12vh auto 0;text-align:center}
.empty h2{margin:0 0 var(--sp-xs);font-size:var(--fs-3xl);font-weight:600;line-height:1.125;color:var(--text)}
.empty p{margin:0;color:var(--text-light)}
.page-head{display:grid;gap:var(--sp-sm);padding-bottom:var(--sp-xl);border-bottom:1pt solid var(--sep)}
.ph-actions{display:flex;justify-content:flex-end}
.ph-title{margin:0 auto;max-width:56rem;text-align:center;font-size:clamp(1.25rem,.8rem + 1.3vw,2.125rem);font-weight:600;line-height:1.15;letter-spacing:.06rem;color:var(--text);text-wrap:balance}
.ph-desc{display:flex;flex-wrap:wrap;justify-content:center;gap:var(--sp-2xs) var(--sp-lg);margin:0;padding:0;list-style:none;color:var(--text-light)}
.section{margin-top:var(--sp-2xl)}
.section h3{margin:0 0 var(--sp-2xs);font-size:1.125rem;font-weight:600;line-height:1.125;text-transform:uppercase;color:var(--text)}
.section h4{margin:var(--sp-lg) 0 var(--sp-xs);font-size:1rem;font-weight:600}
.lede{max-width:72ch;margin:0 0 var(--sp-md);color:var(--text-light)}

/* GO pill tabs and segment input */
.tabs{display:flex;flex-wrap:wrap;gap:var(--sp-3xs);margin:0 0 var(--sp-md)}
.tab{padding:6px 14px;border:1pt solid var(--sep);border-radius:100vh;background:#fff;color:var(--text);font:500 var(--fs-md)/1.25 var(--font);cursor:pointer}
.tab:hover{background:var(--red-wash)}
.tab[aria-pressed="true"]{border-color:var(--red);background:var(--red);color:#fff}
.tab .code{margin-left:6px;font-size:var(--fs-sm);opacity:.75}
.seg{display:inline-flex;gap:2px;padding:3px;border-radius:100vh;background:var(--bg-soft)}
.seg button{padding:5px 12px;border:0;border-radius:100vh;background:transparent;color:var(--text);font:500 var(--fs-sm)/1.25 var(--font);cursor:pointer}
.seg button[aria-pressed="true"]{background:var(--red);color:#fff}

.progress{display:flex;align-items:center;gap:10px;min-height:1.5em;margin:0 0 var(--sp-sm);color:var(--text-light)}
.progress:empty{display:none}
.fails{max-width:84ch;margin:0 0 var(--sp-md);padding:var(--sp-sm) var(--sp-md);border-left:4pt solid var(--red)}
.fails p{margin:0}
.fails ul{margin:6px 0 0;padding-left:18px}
.fails li+li{margin-top:4px}
.fails .code{color:var(--text-light)}
.fails .hint{margin-top:8px;color:var(--text-light)}

/* GO containers and key figures */
.card{border-radius:var(--r-lg);background:#fff;box-shadow:var(--shadow)}
.kf-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:var(--sp-md);margin:0 0 var(--sp-md)}
.kf{display:flex;flex-direction:column;gap:2px;padding:var(--sp-md) var(--sp-lg)}
.kf-value{font-size:var(--fs-3xl);font-weight:500;line-height:1.125;color:var(--text-black);font-variant-numeric:tabular-nums}
.kf-label{color:var(--text)}
.kf-sub{font-size:var(--fs-sm);color:var(--text-light)}
.hero{display:grid;grid-template-columns:minmax(0,1fr) minmax(250px,310px);gap:var(--sp-lg) var(--sp-xl);align-items:start;padding:var(--sp-lg)}
@media (max-width:1100px){.hero{grid-template-columns:1fr}}
.hero.waiting{grid-template-columns:1fr}
.hero.waiting svg{max-width:720px;margin:0 auto}
.hero > *,.apply > *{min-width:0}
.wait{margin:0 0 6px;color:var(--text-light)}
.side-label{margin:0 0 var(--sp-3xs);font-size:var(--fs-sm);color:var(--text-light)}
.side .side-label:not(:first-child){margin-top:var(--sp-md)}
.split{display:flex;height:8px;margin:0 0 6px;border-radius:100vh;overflow:hidden;background:var(--ghost)}
.split i{display:block;height:100%}
.split .m{background:var(--male)}
.split .f{background:var(--female)}
.split-legend{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 12px;font-size:var(--fs-sm)}
.split-legend b{font-weight:600;color:var(--text-black)}
.nat-split{margin:6px 0 0;font-size:var(--fs-sm);color:var(--text-light)}
.dot{display:inline-block;flex:none;width:.8em;height:.8em;margin-right:6px;border-radius:50%;vertical-align:-.05em}
.dot.m{background:var(--male)}
.dot.f{background:var(--female)}
.dot.box{background:linear-gradient(90deg,var(--male) 50%,var(--female) 50%)}
.dot.nat{background:linear-gradient(90deg,rgba(35,97,146,.22) 50%,rgba(255,128,0,.22) 50%);box-shadow:inset 0 0 0 1px rgba(0,0,0,.28)}
table.groups{width:100%;border-collapse:separate;border-spacing:0;font-size:var(--fs-sm)}
.groups th,.groups td{padding:7px 8px;border-bottom:1pt solid var(--sep);text-align:right;font-weight:400;white-space:nowrap}
.groups th:first-child{padding-left:8px;text-align:left}
.groups thead th{border-bottom:0;background:var(--bg-soft);font-weight:600}
.groups tbody th{color:var(--text)}
.groups td.nat{color:var(--text-light)}
.groups tfoot th,.groups tfoot td{border-bottom:0;font-weight:600}
.overlap{margin:var(--sp-sm) 0 0;font-size:var(--fs-sm);color:var(--text-light)}

/* pyramid */
.pyr-wrap{min-width:0}
.pyr-tools{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:var(--sp-2xs)}
.legend{display:flex;flex-wrap:wrap;align-items:center;gap:var(--sp-2xs) var(--sp-md);min-height:1.5em;margin:0 0 var(--sp-2xs);font-size:var(--fs-sm);color:var(--text)}
.legend:empty{display:none}
.lg{display:inline-flex;align-items:center;gap:var(--sp-2xs)}
.lg .dot{margin-right:0}
svg.pyr{display:block;width:100%;height:auto;overflow:visible}
.pyr .head{font:600 13px var(--font);fill:var(--text)}
.pyr .hd.m{fill:var(--male)}
.pyr .hd.f{fill:var(--female)}
.pyr .age{font:500 12px var(--font);fill:var(--text)}
.pyr .tick{font:400 11px var(--font);fill:var(--text-light)}
.pyr .grid{stroke:var(--sep);stroke-width:1}
.pyr .hit{fill:transparent}
.pyr .row:hover .hit{fill:var(--bg-soft)}
.pyr .bar{transform-box:fill-box}
.pyr .bar.m{fill:var(--male);transform-origin:right center}
.pyr .bar.f{fill:var(--female);transform-origin:left center}
.pyr .bar.ghost{fill:var(--ghost)}
.pyr .bar.nat{fill-opacity:.2;stroke-width:1;stroke-opacity:.6}
.pyr .bar.nat.m{stroke:var(--male)}
.pyr .bar.nat.f{stroke:var(--female)}
.pyr.grow .bar{animation:grow .6s cubic-bezier(.2,.75,.25,1) both;animation-delay:var(--d,0ms)}
@keyframes grow{from{transform:scaleX(0)}to{transform:scaleX(1)}}
@media (prefers-reduced-motion:reduce){.pyr.grow .bar,.spinner i{animation:none}}
.readout{min-height:1.5em;margin:var(--sp-2xs) 0 0;font-size:var(--fs-sm);color:var(--text-light)}
.readout b{color:var(--text)}
details.more{margin-top:var(--sp-sm)}
details.more summary{width:max-content;color:var(--red);font-weight:500;cursor:pointer}

/* GO tables */
.tablewrap{overflow-x:auto}
table.data{width:100%;border-collapse:separate;border-spacing:0;font-size:var(--fs-md)}
.data th,.data td{padding:var(--sp-xs);border-bottom:1pt solid var(--sep);text-align:right;vertical-align:top}
.data th:first-child,.data td:first-child{text-align:left}
.data thead th{border-bottom:0;background:var(--bg-soft);font-size:var(--fs-sm);font-weight:600;color:var(--text);white-space:nowrap}
.data th[scope=row]{font-weight:400;white-space:nowrap}
.data tfoot th,.data tfoot td{border-bottom:0;font-weight:600}
.data.left th,.data.left td{text-align:left}
.data .code{color:var(--text-light)}

.apply{display:grid;grid-template-columns:minmax(240px,340px) minmax(0,1fr);gap:var(--sp-lg) var(--sp-xl);align-items:start;padding:var(--sp-lg)}
@media (max-width:1000px){.apply{grid-template-columns:1fr}}
.apply-in{display:grid;gap:6px}
.apply-in label{font-size:var(--fs-sm);color:var(--text-light)}
.apply-in select,.apply-in input{width:100%;min-width:0;max-width:100%;text-overflow:ellipsis}
.apply-in p{margin:4px 0 0;font-size:var(--fs-sm);color:var(--text-light)}
.apply-note{margin:0 0 var(--sp-2xs);font-size:var(--fs-sm);color:var(--text-light)}

#map{height:340px;border-radius:var(--r-lg);overflow:hidden;background:var(--bg-soft);box-shadow:var(--shadow);z-index:0}
.map-off{margin:0;padding:var(--sp-md);color:var(--text-light)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{padding:1px 10px;border:1pt solid var(--gray-40);border-radius:100vh;background:var(--bg-soft);font-size:var(--fs-sm);white-space:nowrap}
.chip .code{margin-left:4px}
.status .run{color:var(--text)}
.notes{max-width:76ch;margin-top:var(--sp-2xl);padding-top:var(--sp-md);border-top:1pt solid var(--sep);font-size:var(--fs-sm);color:var(--text-light)}
.notes p{margin:0 0 10px}
.leaflet-container{font:12px/1.4 var(--font)}
@media (max-width:600px){
  .hero,.apply{padding:var(--sp-md)}
  .kf{padding:var(--sp-sm) var(--sp-md)}
  .kf-value{font-size:var(--fs-2xl)}
  table.data th,table.data td{padding:6px 5px}
  table.data thead th{white-space:normal;vertical-align:bottom}
  table.data th:first-child,table.data td:first-child{padding-left:0}
}
</style>
</head>
<body>
<header class="top">
  <div class="brand">
    <h1>GO × WorldPop</h1>
    <p>Sex and age of the people living where IFRC GO emergencies are reported</p>
  </div>
  <div class="controls">
    <label class="field"><span>Period</span><select id="months"></select></label>
    <label class="field"><span>WorldPop year</span><select id="year"></select></label>
    <label class="field"><span>Grid</span><select id="grid" title="1 km downloads each country’s files once; 100 m reads only the box from WorldPop’s server"></select></label>
    <button class="btn" id="refresh" type="button">Refresh emergencies</button>
  </div>
</header>
<div class="layout">
  <aside class="index" aria-label="Emergencies">
    <div class="index-tools">
      <input id="q" type="search" placeholder="Search country, hazard or title" aria-label="Search emergencies">
      <label class="check"><input type="checkbox" id="onlyFr" checked> Only emergencies with field reports</label>
      <p class="count" id="count">Loading emergencies from GO…</p>
    </div>
    <ol class="event-list" id="events" aria-label="Emergencies, newest first"></ol>
  </aside>
  <main class="detail" id="detail">
    <div class="empty">
      <h2>Pick an emergency</h2>
      <p>Its field reports name the districts affected. You’ll see the people living in those districts by sex and five-year age group, from WorldPop.</p>
    </div>
  </main>
</div>
<div class="sr" aria-live="polite" id="announce"></div>
<script>
(() => {
'use strict';
const $ = (s, r = document) => r.querySelector(s);
const NF = new Intl.NumberFormat('en-US', {maximumFractionDigits: 0});
const NC = new Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1});
const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const MONL = ['January','February','March','April','May','June','July','August','September','October','November','December'];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = v => Number.isFinite(v) ? NF.format(Math.round(v)) : '–';
const pct = v => Number.isFinite(v) ? (v * 100).toFixed(v > 0 && v < 0.01 ? 2 : 1) + '%' : '–';
const sleep = ms => new Promise(r => setTimeout(r, ms));
const plural = (n, one, many) => `${NF.format(n)} ${n === 1 ? one : many}`;
const reduceMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const fmtDate = iso => { if (!iso) return '–'; const [y, m, d] = iso.split('-').map(Number); return `${d} ${MON[m - 1]} ${y}`; };
const monthLabel = ym => { if (!ym) return 'No start date'; const [y, m] = ym.split('-').map(Number); return `${MONL[m - 1]} ${y}`; };
const clock = ms => { const s = Math.max(0, Math.floor(ms / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
const sumRows = rows => rows.reduce((a, r) => a + r.male + r.female, 0);
const GO_EMERGENCY_BASE = 'https://go.ifrc.org/emergencies/';
const goEmergencyUrl = id => `${GO_EMERGENCY_BASE}${encodeURIComponent(id)}/overview`;
function cleanTitle(name) {
  const m = (name || '').match(/^[A-Z]{3}(?:[\s,/]+[A-Z]{3})*\s*:\s*.+?\s+-\s+\d{1,2}-\d{4}\s+-\s+(.+)$/);
  return (m ? m[1] : name || 'Untitled emergency').trim();
}
function announce(msg) { $('#announce').textContent = msg; }

async function api(path) {
  let res;
  try { res = await fetch(path, {headers: {Accept: 'application/json'}}); }
  catch (e) { throw new Error('The local server isn’t answering. Check that go_worldpop_explorer.py is still running.'); }
  let body = null;
  try { body = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok) throw new Error((body && body.error) || `Request failed (HTTP ${res.status})`);
  return body;
}

/* ------------------------------------------------------------------ state */
const S = {
  cfg: null, list: null, q: '', onlyFr: true, months: 6, year: 2026, grid: '1km',
  eventId: null, chain: null, tab: null, mode: 'share', grow: true,
  wp: Object.create(null), nat: Object.create(null), apply: {choice: null, custom: ''},
};
const keyOf = d => `${S.grid}|${S.year}|${d.country_iso3 || '?'}|${d.bounds.map(v => v.toFixed(5)).join(',')}`;
const boxed = () => (S.chain ? S.chain.districts : []).filter(d => Array.isArray(d.bounds));
const recFor = d => (d && d.bounds ? S.wp[keyOf(d)] : null);
const neededKeys = () => new Set(boxed().map(keyOf));
const gridLabel = g => (g === '100m' ? '100 m' : '1 km');
function progressText(p, national = false) {
  if (!p || p.phase === 'queued') return national ? 'Waiting for the district boxes to finish' : 'Waiting for another box to finish';
  if (p.phase === 'download') return `Downloading WorldPop files, ${p.done} of ${p.total}${p.mb ? ` (${NF.format(Math.round(p.mb))} MB)` : ''}`;
  if (p.phase === 'read') return national ? `Adding up ${p.total} files` : `Reading the box from ${p.total} files`;
  return `Reading the box from WorldPop’s server, ${p.done} of ${p.total} files`;
}

/* ------------------------------------------------------------ event index */
async function loadEvents(refresh = false) {
  const list = $('#events');
  list.setAttribute('aria-busy', 'true');
  list.innerHTML = '<li class="skel"></li>'.repeat(6);
  $('#count').textContent = 'Loading emergencies from GO…';
  try {
    S.list = await api(`api/events?months=${S.months}${refresh ? '&refresh=1' : ''}`);
    renderList();
  } catch (e) {
    list.innerHTML = '';
    $('#count').innerHTML = `<span class="err-text">Couldn’t load emergencies. ${esc(e.message)}</span> <button class="link" id="retryEvents" type="button">Try again</button>`;
    $('#retryEvents').onclick = () => loadEvents(true);
  } finally {
    list.removeAttribute('aria-busy');
  }
}

function renderList() {
  if (!S.list) return;
  const q = S.q.trim().toLowerCase();
  const all = S.list.events;
  const shown = all.filter(e => (!S.onlyFr || e.fr_ids.length) && (!q || [e.name, e.dtype, ...e.countries.map(c => `${c.iso3} ${c.name}`)].join(' ').toLowerCase().includes(q)));
  $('#count').textContent = `${NF.format(shown.length)} of ${plural(all.length, 'emergency', 'emergencies')} that started since ${fmtDate(S.list.cutoff)}`;
  if (!shown.length) {
    $('#events').innerHTML = `<li class="none">${all.length ? 'Nothing matches. Clear the search or include emergencies without field reports.' : `GO lists no emergencies that started since ${fmtDate(S.list.cutoff)}. Choose a longer period.`}</li>`;
    return;
  }
  let html = '', month = null;
  for (const e of shown) {
    const ym = (e.start || '').slice(0, 7);
    if (ym !== month) { month = ym; html += `<li class="month"><h2>${monthLabel(ym)}</h2></li>`; }
    const day = e.start ? Number(e.start.slice(8, 10)) : '–';
    const mon = e.start ? MON[Number(e.start.slice(5, 7)) - 1] : '';
    const iso = e.countries.map(c => c.iso3).filter(Boolean).join(' ') || '–';
    const n = e.fr_ids.length;
    html += `<li><button class="ev" type="button" data-id="${e.id}" aria-current="${e.id === S.eventId}" title="${esc(e.name)}">
      <span class="ev-day" aria-hidden="true"><b>${day}</b><small>${mon}</small></span>
      <span class="ev-body">
        <span class="ev-meta"><span class="ev-iso">${esc(iso)}</span><span>${esc(e.dtype || 'Hazard not set')}</span></span>
        <span class="ev-name">${esc(cleanTitle(e.name))}</span>
        <span class="ev-fr">${n ? plural(n, 'field report', 'field reports') : 'No field reports yet'}</span>
      </span></button></li>`;
  }
  $('#events').innerHTML = html;
}

function markSelected() {
  for (const b of document.querySelectorAll('button.ev')) b.setAttribute('aria-current', String(Number(b.dataset.id) === S.eventId));
}

/* ------------------------------------------------------- choose an event */
const EXT = '<svg class="ext" viewBox="0 0 16 16" aria-hidden="true"><path d="M9.5 2.5h4v4M13.5 2.5 7.5 8.5M11.5 9.5v3a1 1 0 0 1-1 1h-7a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1h3" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
function headHTML(e) {
  const url = goEmergencyUrl(e.id);
  const places = e.countries.map(c => c.id != null
    ? `<li><a href="https://go.ifrc.org/countries/${encodeURIComponent(c.id)}" target="_blank" rel="noopener">${esc(c.name || c.iso3)}${EXT}</a></li>`
    : `<li>${esc(c.name || c.iso3)}</li>`).join('');
  return `<header class="page-head">
    <div class="ph-actions"><a class="btn go" href="${url}" target="_blank" rel="noopener" title="${url}">Open the emergency page in GO!</a></div>
    <h2 class="ph-title">${esc(e.name || 'Untitled emergency')}</h2>
    <ul class="ph-desc">${places || '<li>Country not set</li>'}<li>${esc(e.dtype || 'Hazard not set')}</li><li>Started ${fmtDate(e.start)}</li>${e.appeals && e.appeals.length ? `<li>Appeal ${esc(e.appeals.join(', '))}</li>` : ''}</ul>
  </header>`;
}

async function selectEvent(id) {
  S.eventId = id; S.chain = null; S.tab = null; S.grow = true; S.apply = {choice: null, custom: ''};
  history.replaceState(null, '', `#event-${id}`);
  markSelected();
  const fromList = S.list && S.list.events.find(e => e.id === id);
  $('#detail').innerHTML = `<div class="detail-inner">${fromList ? headHTML(fromList) : ''}
    <p class="progress section"><span class="spinner" aria-hidden="true"><i></i><i></i><i></i></span>Reading the field reports and district boxes from GO…</p></div>`;
  if (matchMedia('(max-width: 900px)').matches) $('#detail').scrollIntoView({behavior: reduceMotion() ? 'auto' : 'smooth'});
  try {
    const chain = await api(`api/event/${id}`);
    if (S.eventId !== id) return;
    S.chain = chain;
    renderDetail();
    startWorldPop();
    startNational();
  } catch (e) {
    if (S.eventId !== id) return;
    $('#detail').innerHTML = `<div class="detail-inner">${fromList ? headHTML(fromList) : ''}
      <p class="notice section"><span class="err-text">Couldn’t follow emergency ${id} to its districts. ${esc(e.message)}</span>
      <button class="link" type="button" id="retryChain">Try again</button></p></div>`;
    $('#retryChain').onclick = () => selectEvent(id);
  }
}

/* --------------------------------------------------------- WorldPop jobs */
const queue = [];
let running = 0;
const MAX_JOBS = 3;
function enqueue(job) { queue.push(job); pump(); }
function pump() {
  while (running < MAX_JOBS && queue.length) {
    const job = queue.shift();
    if (!neededKeys().has(job.key)) { const r = S.wp[job.key]; if (r && r.status === 'queued') r.status = 'paused'; continue; }
    running++;
    runJob(job).finally(() => { running--; pump(); });
  }
}
async function runJob({key, bounds, year, grid, iso3, label}) {
  const rec = S.wp[key];
  rec.status = 'running'; rec.started = Date.now(); rec.error = null; rec.progress = null;
  updateLive();
  try {
    let r = await api(`api/worldpop/submit?iso3=${encodeURIComponent(iso3)}&bounds=${bounds.join(',')}&year=${year}&grid=${grid}`);
    const waits = [600, 900, 1200, 1500, 2000];
    let i = 0;
    while (r.status === 'pending') {
      rec.progress = r.progress;
      await sleep(waits[Math.min(i++, waits.length - 1)]);
      if (!neededKeys().has(key)) { rec.status = 'paused'; return; }
      if (Date.now() - rec.started > 45 * 60 * 1000) throw new Error('Still working after 45 minutes. Check the terminal for download errors, then try again.');
      r = await api(`api/worldpop/task/${encodeURIComponent(r.taskid)}`);
    }
    if (r.status === 'finished') {
      Object.assign(rec, {status: 'done', pyramid: r.pyramid, cached: !!r.cached});
      announce(`WorldPop finished ${label}.`);
    } else {
      Object.assign(rec, {status: 'error', error: r.error || 'WorldPop couldn’t compute this box.'});
      announce(`WorldPop couldn’t compute ${label}.`);
    }
  } catch (e) {
    Object.assign(rec, {status: 'error', error: e.message});
  }
  if (neededKeys().has(key)) { renderHero(); renderApplyOut(); }
  updateLive();
}
function jobFor(d) { return {key: keyOf(d), bounds: d.bounds, year: S.year, grid: S.grid, iso3: d.country_iso3, label: d.name}; }
function startWorldPop() {
  for (const d of boxed()) {
    const key = keyOf(d);
    const rec = S.wp[key];
    if (rec && ['done', 'running', 'queued', 'error'].includes(rec.status)) continue;
    if (!d.country_iso3) { S.wp[key] = {status: 'error', error: 'GO doesn’t say which country this district is in, so there’s no WorldPop file to read.'}; continue; }
    S.wp[key] = {status: 'queued'};
    enqueue(jobFor(d));
  }
  updateLive();
}
/* ---------------------------------------------- national pyramid, for the overlay */
const natKey = iso3 => `${S.year}|${iso3}`;
const neededNatKeys = () => new Set(boxed().filter(d => d.country_iso3).map(d => natKey(d.country_iso3)));
function countryName(iso3) {
  const d = (S.chain ? S.chain.districts : []).find(x => x.country_iso3 === iso3 && x.country_name);
  if (d) return d.country_name;
  const c = (S.chain ? S.chain.event.countries : []).find(x => x.iso3 === iso3);
  return c && c.name ? c.name : iso3;
}
const joinNames = names => names.length <= 2 ? names.join(' and ') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
function startNational() {
  for (const iso3 of new Set(boxed().map(d => d.country_iso3).filter(Boolean))) {
    const key = natKey(iso3), rec = S.nat[key];
    if (rec && ['done', 'running', 'error'].includes(rec.status)) continue;
    S.nat[key] = {status: 'running', progress: null};
    runNational(key, iso3, S.year);
  }
}
async function runNational(key, iso3, year) {
  const rec = S.nat[key];
  try {
    let r = await api(`api/worldpop/national?iso3=${encodeURIComponent(iso3)}&year=${year}`);
    const waits = [800, 1200, 1500, 2000];
    let i = 0;
    while (r.status === 'pending') {
      rec.progress = r.progress;
      renderNatStatus();
      await sleep(waits[Math.min(i++, waits.length - 1)]);
      if (!neededNatKeys().has(key)) { rec.status = 'paused'; return; }
      r = await api(`api/worldpop/task/${encodeURIComponent(r.taskid)}`);
    }
    if (r.status === 'finished') Object.assign(rec, {status: 'done', pyramid: r.pyramid});
    else Object.assign(rec, {status: 'error', error: r.error || 'WorldPop couldn’t add up the country.'});
  } catch (e) {
    Object.assign(rec, {status: 'error', error: e.message});
  }
  if (neededNatKeys().has(key)) renderHero();
}
function currentNational(pick) {
  const isos = [...new Set(pick.map(d => d.country_iso3).filter(Boolean))];
  const label = joinNames(isos.map(countryName));
  if (!isos.length) return {state: 'none', label};
  const recs = isos.map(i => S.nat[natKey(i)]);
  const bad = recs.find(r => r && r.status === 'error');
  if (bad) return {state: 'error', label, error: bad.error, isos};
  if (recs.some(r => !r || r.status !== 'done')) {
    const busy = recs.find(r => r && r.progress);
    return {state: 'loading', label, progress: busy ? busy.progress : null, isos};
  }
  if (recs.length === 1) return {state: 'ready', label, rows: recs[0].pyramid, isos};
  const by = new Map();
  for (const r of recs) for (const row of r.pyramid) {
    const k = row.class ?? row.label;
    const acc = by.get(k) || {class: row.class, label: row.label, male: 0, female: 0};
    acc.male += row.male; acc.female += row.female;
    by.set(k, acc);
  }
  return {state: 'ready', label, rows: [...by.values()].sort((a, b) => (a.class ?? 0) - (b.class ?? 0)), isos};
}

let ticker = null;
function updateLive() {
  renderProgress();
  renderStatusCells();
  const active = boxed().some(d => { const r = recFor(d); return r && (r.status === 'running' || r.status === 'queued'); });
  if (active && !ticker) ticker = setInterval(updateLive, 1000);
  if (!active && ticker) { clearInterval(ticker); ticker = null; }
}

/* ------------------------------------------------------------- the data */
function currentPyramid() {
  const ds = boxed();
  const pick = S.tab === 'all' ? ds : ds.filter(d => String(d.id) === S.tab);
  const ready = pick.filter(d => (recFor(d) || {}).status === 'done');
  const out = {pick, ready, rows: null};
  if (ready.length === 1) out.rows = recFor(ready[0]).pyramid;
  if (ready.length > 1) {
    const by = new Map();
    for (const d of ready) for (const r of recFor(d).pyramid) {
      const k = r.class ?? r.label;
      const acc = by.get(k) || {class: r.class, label: r.label, male: 0, female: 0};
      acc.male += r.male; acc.female += r.female;
      by.set(k, acc);
    }
    out.rows = [...by.values()].sort((a, b) => (a.class ?? 0) - (b.class ?? 0));
  }
  return out;
}
const GROUPS = [['u5', 'Under 5'], ['c5', '5–14'], ['a15', '15–64'], ['o65', '65 and over']];
function summarize(rows) {
  const g = {all: [0, 0], u5: [0, 0], c5: [0, 0], a15: [0, 0], o65: [0, 0], wra: 0};
  for (const r of rows) {
    g.all[0] += r.male; g.all[1] += r.female;
    const lo = r.class;
    if (lo == null) continue;
    const b = lo < 5 ? g.u5 : lo < 15 ? g.c5 : lo < 65 ? g.a15 : g.o65;
    b[0] += r.male; b[1] += r.female;
    if (lo >= 15 && lo < 50) g.wra += r.female;
  }
  g.total = g.all[0] + g.all[1];
  return g;
}
function overlapping(ds) {
  for (let i = 0; i < ds.length; i++) for (let j = i + 1; j < ds.length; j++) {
    const a = ds[i].bounds, b = ds[j].bounds;
    if (a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3]) return true;
  }
  return false;
}
function scopeName() {
  if (S.tab === 'all') return 'all the district boxes together';
  const d = boxed().find(x => String(x.id) === S.tab);
  return d ? `the ${d.name} box` : 'this box';
}

/* ---------------------------------------------------------- the detail */
function ledeText() {
  const c = S.chain, ds = boxed();
  if (!c.field_reports.length) return 'This emergency has no field reports yet, so GO doesn’t name any districts for it.';
  if (!c.districts.length) return 'The field reports for this emergency don’t name any districts, so there’s no area to measure.';
  if (!ds.length) return 'GO has no bounding box for the districts named, so WorldPop can’t be asked. The reasons are listed below.';
  return `WorldPop ${S.year} estimates of everyone living inside each district’s bounding box.`;
}
function chainSentence() {
  const c = S.chain, nFr = c.field_reports.length, nD = c.districts.length;
  if (!nFr) return `GO lists no field reports for emergency ${c.event.id}.`;
  let s = `Emergency ${c.event.id} has ${plural(nFr, 'field report', 'field reports')}. `;
  if (!nD) return s + (nFr === 1 ? 'It doesn’t name a district.' : 'None of them names a district.');
  s += nD === 1
    ? `${nFr === 1 ? 'It names' : 'They name'} 1 district, whose code leads to its bounding box in GO. WorldPop measures the people inside that box.`
    : `${nFr === 1 ? 'It names' : 'They name'} ${plural(nD, 'district', 'districts')}, and each district’s code leads to its bounding box in GO. WorldPop measures the people inside each box.`;
  return s;
}

function renderDetail() {
  const c = S.chain, ds = boxed();
  if (!S.tab || (S.tab !== 'all' && !ds.some(d => String(d.id) === S.tab))) S.tab = ds.length > 1 ? 'all' : ds.length ? String(ds[0].id) : null;
  $('#detail').innerHTML = `<div class="detail-inner">
    ${headHTML(c.event)}
    <section class="section" aria-labelledby="sadd-h">
      <h3 id="sadd-h">Sex and age in the district boxes</h3>
      <p class="lede" id="lede"></p>
      <div id="tabs"></div>
      <div class="progress" id="progress"></div>
      <div id="fails"></div>
      <div id="hero"></div>
    </section>
    <section class="section" id="applySec" aria-labelledby="apply-h"></section>
    <section class="section" aria-labelledby="where-h">
      <h3 id="where-h">How the location was found</h3>
      <p class="lede">${esc(chainSentence())}</p>
      <div id="map" role="region" aria-label="Map of the district bounding boxes"></div>
      <div id="chain"></div>
    </section>
    <div class="notes" id="notes"></div>
  </div>`;
  renderTabs(); renderHero(); renderApply(); renderChain(); renderNotes(); renderMap(); updateLive();
}

function renderTabs() {
  const ds = boxed(), el = $('#tabs');
  if (!el) return;
  if (!ds.length) { el.innerHTML = ''; return; }
  const items = ds.length > 1 ? [{id: 'all', label: `All ${ds.length} districts`}] : [];
  for (const d of ds) items.push({id: String(d.id), label: d.name, code: d.code});
  el.innerHTML = `<div class="tabs" role="group" aria-label="District">${items.map(t => `<button class="tab" type="button" data-tab="${t.id}" aria-pressed="${S.tab === t.id}">${esc(t.label)}${t.code ? `<span class="code">${esc(t.code)}</span>` : ''}</button>`).join('')}</div>`;
}

function selectTab(id) {
  if (S.tab === id) return;
  S.tab = id; S.grow = true;
  renderTabs(); renderHero(); renderApplyOut(); highlightMap();
}

function renderHero() {
  const el = $('#hero');
  if (!el) return;
  $('#lede').textContent = ledeText();
  const ds = boxed();
  if (!ds.length) { el.innerHTML = ''; return; }
  const cur = currentPyramid();
  if (!cur.rows) {
    const failed = cur.pick.every(d => (recFor(d) || {}).status === 'error');
    el.innerHTML = failed ? '' : `<div class="card hero waiting"><div class="pyr-wrap"><p class="wait">Waiting for WorldPop. The pyramid appears as soon as the first box is computed. The first box in a country takes longest, because its files are downloaded once.</p>${ghostSVG()}</div></div>`;
    return;
  }
  const g = summarize(cur.rows), T = g.total || 1;
  const nat = currentNational(cur.pick);
  const ng = nat.rows ? summarize(nat.rows) : null, NT = ng ? (ng.total || 1) : 1;
  const natCol = nat.state !== 'none';
  const natCell = v => (ng ? pct(v / NT) : nat.state === 'loading' ? '…' : '–');
  const rows = [...cur.rows].sort((a, b) => (b.class ?? 0) - (a.class ?? 0));
  const grow = S.grow && !reduceMotion();
  S.grow = false;
  const pending = cur.pick.length - cur.ready.length;
  const boxes = cur.ready.length === 1 ? 'the box' : `${cur.ready.length} boxes`;
  const kf = (value, label, sub, title, extra = '') => `<div class="kf card${extra}"><b class="kf-value"${title ? ` title="${title}"` : ''}>${value}</b><span class="kf-label">${label}</span>${sub ? `<span class="kf-sub">${sub}</span>` : ''}</div>`;
  const natSub = v => (!natCol ? '' : ng ? `National ${pct(v / NT)}` : nat.state === 'loading' ? 'National share loading' : '');
  const totalShown = g.total >= 1e4 ? NC.format(g.total) : fmt(g.total);
  el.innerHTML = `<div class="kf-row">
      ${kf(totalShown, `People living inside ${boxes} in ${S.year}`, pending ? `${pending} more ${pending === 1 ? 'box is' : 'boxes are'} still being computed` : fmt(g.total), fmt(g.total), ' total')}
      ${kf(pct(g.all[1] / T), 'Women and girls', natSub(ng ? ng.all[1] : 0))}
      ${kf(pct((g.u5[0] + g.u5[1]) / T), 'Children under 5', natSub(ng ? ng.u5[0] + ng.u5[1] : 0))}
      ${kf(pct((g.o65[0] + g.o65[1]) / T), 'People aged 65 and over', natSub(ng ? ng.o65[0] + ng.o65[1] : 0))}
    </div>
    <div class="card hero">
      <div class="pyr-wrap">
        <div class="pyr-tools">
          <div class="seg" role="group" aria-label="Bar length">
            <button type="button" data-mode="share" aria-pressed="${S.mode === 'share'}">Share of total</button>
            <button type="button" data-mode="count" aria-pressed="${S.mode === 'count'}">People</button>
          </div>
          <button class="btn" type="button" id="csv">Download CSV</button>
        </div>
        <div class="legend" id="natLegend">${natLegendHTML(nat, cur)}</div>
        <div id="pyrBox"></div>
        <p class="readout" id="readout">Point at an age group to read its numbers.</p>
        <details class="more"><summary>Show as a table</summary><div class="tablewrap">${pyramidTable(cur.rows, ng ? nat.rows : null, nat.label)}</div></details>
      </div>
      <div class="side">
        <p class="side-label">By sex</p>
        <div class="split" role="img" aria-label="${pct(g.all[0] / T)} men and boys, ${pct(g.all[1] / T)} women and girls"><i class="m" style="width:${(g.all[0] / T * 100).toFixed(2)}%"></i><i class="f" style="width:${(g.all[1] / T * 100).toFixed(2)}%"></i></div>
        <div class="split-legend"><span><span class="dot m" aria-hidden="true"></span><b>${pct(g.all[0] / T)}</b> men and boys</span><span><span class="dot f" aria-hidden="true"></span><b>${pct(g.all[1] / T)}</b> women and girls</span></div>
        ${ng ? `<p class="nat-split">${esc(nat.label)} as a whole: ${pct(ng.all[0] / NT)} men and boys, ${pct(ng.all[1] / NT)} women and girls</p>` : ''}
        <p class="side-label">By age</p>
        <table class="groups">
          <thead><tr><th scope="col"><span class="sr">Age group</span></th><th scope="col">Here</th>${natCol ? '<th scope="col">National</th>' : ''}<th scope="col">People here</th></tr></thead>
          <tbody>
            ${GROUPS.map(([k, label]) => `<tr><th scope="row">${label}</th><td>${pct((g[k][0] + g[k][1]) / T)}</td>${natCol ? `<td class="nat">${natCell(ng ? ng[k][0] + ng[k][1] : 0)}</td>` : ''}<td>${fmt(g[k][0] + g[k][1])}</td></tr>`).join('')}
            <tr><th scope="row">Women 15–49</th><td>${pct(g.wra / T)}</td>${natCol ? `<td class="nat">${natCell(ng ? ng.wra : 0)}</td>` : ''}<td>${fmt(g.wra)}</td></tr>
          </tbody>
          <tfoot><tr><th scope="row">All ages</th><td>100%</td>${natCol ? '<td class="nat">100%</td>' : ''}<td>${fmt(g.total)}</td></tr></tfoot>
        </table>
        ${S.tab === 'all' && cur.ready.length > 1 && overlapping(cur.ready) ? '<p class="overlap">Some of these boxes overlap, so people in the overlap are counted more than once.</p>' : ''}
      </div>
    </div>`;
  drawPyramid(rows, grow, S.mode === 'share' && nat.rows ? nat.rows : null, nat.label);
}
function natLegendHTML(nat, cur) {
  if (nat.state === 'none') return '';
  const here = cur.ready.length === 1 ? 'Inside the box' : `Inside the ${cur.ready.length} boxes`;
  if (nat.state === 'ready') {
    if (S.mode !== 'share') return `<span>Switch to Share of total to compare with ${esc(nat.label)} as a whole.</span>`;
    return `<span class="lg"><span class="dot box" aria-hidden="true"></span>${here}</span>
      <span class="lg"><span class="dot nat" aria-hidden="true"></span>${esc(nat.label)} as a whole (lighter bars behind)</span>`;
  }
  if (nat.state === 'loading') return `<span class="lg"><span class="spinner" aria-hidden="true"><i></i><i></i><i></i></span>Loading ${esc(nat.label)} as a whole for comparison. ${esc(progressText(nat.progress, true))}.</span>`;
  return `<span class="err-text">Couldn’t load ${esc(nat.label)} as a whole. ${esc(nat.error)}</span> <button class="link" type="button" data-natretry="1">Try again</button>`;
}
function renderNatStatus() {
  const el = $('#natLegend');
  if (!el) return;
  const cur = currentPyramid();
  if (!cur.rows) return;
  const html = natLegendHTML(currentNational(cur.pick), cur);
  if (el._last !== html) { el.innerHTML = html; el._last = html; }
}
function drawPyramid(rows, grow, natRows = null, natLabel = '') {
  const box = $('#pyrBox');
  if (!box) return;
  const W = Math.round(Math.max(300, Math.min(760, box.clientWidth || 720)));
  Object.assign(box, {_w: W, _rows: rows, _nat: natRows, _natLabel: natLabel});
  box.innerHTML = pyramidSVG(rows, S.mode, grow, W, natRows);
  const T = sumRows(rows) || 1, svg = box.querySelector('svg'), out = $('#readout');
  const NT = natRows ? (sumRows(natRows) || 1) : 1;
  const natBy = natRows ? new Map(natRows.map(r => [r.class, r])) : null;
  svg.addEventListener('mouseover', ev => {
    const g = ev.target.closest('.row');
    if (!g) return;
    const r = rows[Number(g.dataset.i)];
    if (natBy) {
      const n = natBy.get(r.class) || {male: 0, female: 0};
      out.innerHTML = `<b>${esc(r.label)} years:</b> ${pct(r.male / T)} men and boys and ${pct(r.female / T)} women and girls here; ${pct(n.male / NT)} and ${pct(n.female / NT)} in ${esc(natLabel)} as a whole`;
    } else {
      out.innerHTML = `<b>${esc(r.label)} years:</b> ${fmt(r.male)} men and boys, ${fmt(r.female)} women and girls, ${pct((r.male + r.female) / T)} of everyone here`;
    }
  });
  svg.addEventListener('mouseleave', () => { out.textContent = 'Point at an age group to read its numbers.'; });
}
let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    const box = $('#pyrBox');
    if (box && box._rows && Math.abs(Math.min(760, box.clientWidth) - box._w) > 24) drawPyramid(box._rows, false, box._nat, box._natLabel);
  }, 150);
});

function niceTicks(max) {
  if (!(max > 0)) return [];
  const raw = max / 3, p = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / p;
  const step = (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * p;
  const out = [];
  for (let t = step; t <= max * 1.0001; t += step) out.push(t);
  return out;
}

const GEOM = {W: 720, spine: 66, top: 34, rh: 18, gap: 5, axis: 30};
function pyramidSVG(rows, mode, grow, W = GEOM.W, natRows = null) {
  const {spine, top, rh, gap, axis} = GEOM;
  const T = sumRows(rows) || 1;
  const showNat = mode === 'share' && natRows && natRows.length > 0;
  const NT = showNat ? (sumRows(natRows) || 1) : 1;
  const natBy = showNat ? new Map(natRows.map(r => [r.class, r])) : null;
  const val = r => mode === 'share' ? [r.male / T, r.female / T] : [r.male, r.female];
  const nval = r => { const n = natBy && natBy.get(r.class); return n ? [n.male / NT, n.female / NT] : [0, 0]; };
  const max = Math.max(1e-12, ...rows.map(r => Math.max(...val(r), ...(showNat ? nval(r) : [0]))));
  const half = (W - spine) / 2, H = top + rows.length * (rh + gap) - gap + axis;
  const sx = v => v / max * (half - 4);
  const tl = v => mode === 'share' ? `${(v * 100).toFixed(v * 100 < 1 ? 1 : 0)}%` : NC.format(v);
  const label = showNat
    ? 'Population pyramid by five-year age group, as shares of the total: men and boys on the left, women and girls on the right. Narrow bars are the district boxes; the lighter bars behind are the country as a whole. The table below has the numbers.'
    : 'Population pyramid by five-year age group: men and boys on the left, women and girls on the right. The table below has the numbers.';
  let s = `<svg class="pyr${grow ? ' grow' : ''}" viewBox="0 0 ${W} ${H}" role="img" aria-label="${label}">`;
  s += `<circle class="hd m" cx="${half - 8}" cy="13" r="4.5"/><text class="head" x="${half - 18}" y="17.5" text-anchor="end">Men and boys</text>`
    + `<circle class="hd f" cx="${half + spine + 8}" cy="13" r="4.5"/><text class="head" x="${half + spine + 18}" y="17.5">Women and girls</text>`;
  const bottom = H - axis + 3;
  for (const t of niceTicks(max)) {
    const d = sx(t);
    for (const x of [half - d, half + spine + d]) {
      s += `<line class="grid" x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${top - 6}" y2="${bottom}"/><text class="tick" x="${x.toFixed(1)}" y="${H - 8}" text-anchor="middle">${tl(t)}</text>`;
    }
  }
  const bh = showNat ? 10 : rh, inset = (rh - bh) / 2, radius = showNat ? 1.5 : 2;
  rows.forEach((r, i) => {
    const y = top + i * (rh + gap), [m, f] = val(r), delay = `--d:${(rows.length - 1 - i) * 26}ms`;
    let behind = '';
    if (showNat) {
      const [nm, nf] = nval(r);
      if (sx(nm) >= 0.5) behind += `<rect class="bar nat m" x="${(half - sx(nm)).toFixed(1)}" y="${y}" width="${sx(nm).toFixed(1)}" height="${rh}" rx="2" style="${delay}"/>`;
      if (sx(nf) >= 0.5) behind += `<rect class="bar nat f" x="${half + spine}" y="${y}" width="${sx(nf).toFixed(1)}" height="${rh}" rx="2" style="${delay}"/>`;
    }
    s += `<g class="row" data-i="${i}"><rect class="hit" x="0" y="${y - gap / 2}" width="${W}" height="${rh + gap}"/>${behind}
      <rect class="bar m" x="${(half - sx(m)).toFixed(1)}" y="${y + inset}" width="${sx(m).toFixed(1)}" height="${bh}" rx="${radius}" style="${delay}"/>
      <rect class="bar f" x="${half + spine}" y="${y + inset}" width="${sx(f).toFixed(1)}" height="${bh}" rx="${radius}" style="${delay}"/>
      <text class="age" x="${half + spine / 2}" y="${y + rh / 2 + 1}" text-anchor="middle" dominant-baseline="middle">${esc(r.label)}</text></g>`;
  });
  return s + '</svg>';
}
function ghostSVG() {
  const {W, spine, top, rh, gap, axis} = GEOM, n = 20, half = (W - spine) / 2;
  const H = top + n * (rh + gap) - gap + axis;
  let s = `<svg class="pyr" viewBox="0 0 ${W} ${H}" aria-hidden="true">`;
  for (let i = 0; i < n; i++) {
    const w = (half - 20) * (0.18 + 0.82 * Math.pow(i / (n - 1), 1.6)), y = top + i * (rh + gap);
    s += `<rect class="bar ghost" x="${half - w}" y="${y}" width="${w}" height="${rh}" rx="2"/><rect class="bar ghost" x="${half + spine}" y="${y}" width="${w}" height="${rh}" rx="2"/>`;
  }
  return s + '</svg>';
}
function pyramidTable(rows, natRows = null, natLabel = '') {
  const T = sumRows(rows) || 1, NT = natRows ? (sumRows(natRows) || 1) : 1;
  const natBy = natRows ? new Map(natRows.map(r => [r.class, r])) : null;
  const natShare = r => { const n = natBy && natBy.get(r.class); return n ? pct((n.male + n.female) / NT) : '–'; };
  const body = rows.map(r => `<tr><th scope="row">${esc(r.label)}</th><td>${fmt(r.male)}</td><td>${fmt(r.female)}</td><td>${fmt(r.male + r.female)}</td><td>${pct((r.male + r.female) / T)}</td>${natBy ? `<td>${natShare(r)}</td>` : ''}</tr>`).join('');
  const m = rows.reduce((a, r) => a + r.male, 0), f = rows.reduce((a, r) => a + r.female, 0);
  return `<table class="data"><thead><tr><th scope="col">Age</th><th scope="col">Men and boys</th><th scope="col">Women and girls</th><th scope="col">Total</th><th scope="col">Share</th>${natBy ? `<th scope="col">Share in ${esc(natLabel)}</th>` : ''}</tr></thead>
    <tbody>${body}</tbody><tfoot><tr><th scope="row">All ages</th><td>${fmt(m)}</td><td>${fmt(f)}</td><td>${fmt(m + f)}</td><td>100%</td>${natBy ? '<td>100%</td>' : ''}</tr></tfoot></table>`;
}

/* ------------------------------------------------ apply to a reported figure */
function figureOptions() {
  const rank = {'affected': 0, 'potentially affected': 1, 'displaced': 2};
  const out = [];
  for (const fr of S.chain.field_reports) for (const f of fr.figures || []) out.push({id: `${fr.id}:${f.field}`, fr, f});
  out.sort((a, b) => (b.fr.report_date || '').localeCompare(a.fr.report_date || '') || rank[a.f.kind] - rank[b.f.kind]);
  return out;
}
function renderApply() {
  const sec = $('#applySec');
  if (!sec) return;
  if (!boxed().length) { sec.innerHTML = ''; return; }
  const opts = figureOptions();
  if (S.apply.choice == null) S.apply.choice = opts.length ? opts[0].id : 'custom';
  sec.innerHTML = `<h3 id="apply-h">Split a reported figure by sex and age</h3>
    <p class="lede">Takes a number from the field reports, or one you type, and divides it in the same proportions as the population in the chosen box. A planning estimate: it assumes the people counted look like everyone living there.</p>
    <div class="apply card">
      <div class="apply-in">
        <label for="figSel">Figure to split</label>
        <select id="figSel">${opts.map(o => `<option value="${o.id}"${o.id === S.apply.choice ? ' selected' : ''}>${fmt(o.f.value)} ${esc(o.f.kind)}, ${esc(o.f.source)} (report ${o.fr.id}, ${fmtDate(o.fr.report_date)})</option>`).join('')}
          <option value="custom"${S.apply.choice === 'custom' ? ' selected' : ''}>Type a number</option></select>
        <input id="figNum" type="text" inputmode="numeric" autocomplete="off" placeholder="Number of people, e.g. 12000" aria-label="Number of people to split" value="${esc(S.apply.custom)}"${S.apply.choice === 'custom' ? '' : ' hidden'}>
        ${opts.length ? '' : '<p>The field reports have no affected or displaced figures, so type one.</p>'}
      </div>
      <div id="applyOut" aria-live="polite"></div>
    </div>`;
  renderApplyOut();
}
function applyValue() {
  if (S.apply.choice === 'custom') { const v = Number(String(S.apply.custom).replace(/[^\d.]/g, '')); return v > 0 ? v : NaN; }
  const o = figureOptions().find(x => x.id === S.apply.choice);
  return o ? o.f.value : NaN;
}
function renderApplyOut() {
  const out = $('#applyOut');
  if (!out) return;
  const cur = currentPyramid(), v = applyValue();
  const sec = $('#applySec'), ds = boxed();
  if (sec) sec.hidden = ds.length > 0 && ds.every(d => (recFor(d) || {}).status === 'error');
  if (!cur.rows) { out.innerHTML = '<p class="wait">The split appears once WorldPop has computed a box.</p>'; return; }
  if (!Number.isFinite(v)) { out.innerHTML = '<p class="wait">Type the number of people to split.</p>'; return; }
  const g = summarize(cur.rows), T = g.total || 1;
  const line = (label, m, f) => `<tr><th scope="row">${label}</th><td>${fmt(v * m / T)}</td><td>${fmt(v * f / T)}</td><td>${fmt(v * (m + f) / T)}</td></tr>`;
  out.innerHTML = `<p class="apply-note">${fmt(v)} people split like the population of ${esc(scopeName())}</p>
    <div class="tablewrap"><table class="data"><caption class="sr">Estimated split of ${fmt(v)} people</caption>
    <thead><tr><th scope="col">Age</th><th scope="col">Men and boys</th><th scope="col">Women and girls</th><th scope="col">Total</th></tr></thead>
    <tbody>${GROUPS.map(([k, label]) => line(label, g[k][0], g[k][1])).join('')}
      <tr><th scope="row">Women 15–49</th><td></td><td>${fmt(v * g.wra / T)}</td><td></td></tr></tbody>
    <tfoot>${line('All ages', g.all[0], g.all[1])}</tfoot></table></div>`;
}

/* ------------------------------------------------------- provenance + map */
function renderChain() {
  const c = S.chain, el = $('#chain');
  if (!el) return;
  const frRows = c.field_reports.map(fr => `<tr>
      <td><a href="https://go.ifrc.org/field-reports/${fr.id}" target="_blank" rel="noopener">${fr.id}</a></td>
      <td>${fmtDate(fr.report_date)}</td>
      <td>${fr.error ? `<span class="err-text">${esc(fr.error)}</span>` : fr.districts.length
        ? `<span class="chips">${fr.districts.map(d => `<span class="chip">${esc(d.name || d.id)}<span class="code">${esc(d.code || '')}</span></span>`).join('')}</span>`
        : '<span class="muted">No districts named</span>'}</td></tr>`).join('');
  const dRows = c.districts.map(d => `<tr>
      <td>${esc(d.code || '–')}</td>
      <td>${esc(d.name || d.id)}${d.matched_by === 'code' ? ' <span class="muted">(found by code)</span>' : ''}</td>
      <td>${esc(d.country_iso3 || '')}</td>
      <td class="num">${d.bounds ? d.bounds.map(v => v.toFixed(2)).join(', ') : '–'}</td>
      <td class="num">${d.area_km2 ? `${fmt(d.area_km2)} km²` : '–'}</td>
      <td class="status" data-status="${d.id}">${d.error ? `<span class="err-text">${esc(d.error)}</span>` : ''}</td></tr>`).join('');
  el.innerHTML = `${frRows ? `<h4>Field reports</h4><div class="tablewrap"><table class="data left">
      <thead><tr><th scope="col">Report</th><th scope="col">Date</th><th scope="col">Districts named</th></tr></thead><tbody>${frRows}</tbody></table></div>` : ''}
    ${dRows ? `<h4>District boxes sent to WorldPop</h4><div class="tablewrap"><table class="data left">
      <thead><tr><th scope="col">Code</th><th scope="col">District</th><th scope="col">Country</th><th scope="col">Box (W, S, E, N)</th><th scope="col">Box size</th><th scope="col">WorldPop ${S.year}, ${gridLabel(S.grid)}</th></tr></thead><tbody>${dRows}</tbody></table></div>` : ''}`;
  renderStatusCells();
}
function renderStatusCells() {
  for (const d of boxed()) {
    const cell = document.querySelector(`[data-status="${d.id}"]`);
    if (!cell) continue;
    const r = recFor(d);
    let html = '<span class="muted">Waiting</span>';
    if (r && r.status === 'running') html = `<span class="run">${esc(progressText(r.progress))}, ${clock(Date.now() - r.started)}</span>`;
    else if (r && (r.status === 'queued' || r.status === 'paused')) html = '<span class="muted">In the queue</span>';
    else if (r && r.status === 'done') html = `${fmt(sumRows(r.pyramid))} people`;
    else if (r && r.status === 'error') html = `<span class="err-text">${esc(r.error)}</span> <button class="link" type="button" data-retry="${d.id}">Try again</button>`;
    if (cell._last !== html) { cell.innerHTML = html; cell._last = html; }
  }
}
function renderProgress() {
  const el = $('#progress');
  if (!el) return;
  const ds = boxed(), recs = ds.map(recFor);
  const busy = recs.filter(r => r && (r.status === 'running' || r.status === 'queued'));
  const failed = recs.filter(r => r && r.status === 'error').length;
  let html = '';
  if (busy.length) {
    const starts = busy.filter(r => r.started).map(r => r.started);
    const t = starts.length ? ` (${clock(Date.now() - Math.min(...starts))})` : '';
    const first = busy.find(r => r.status === 'running' && r.progress);
    const what = first ? ` ${progressText(first.progress)}.` : '';
    html = `<span class="spinner" aria-hidden="true"><i></i><i></i><i></i></span><span>Working on ${busy.length} of ${plural(ds.length, 'box', 'boxes')}${t}.${what}</span>`;
  }
  if (el._last !== html) { el.innerHTML = html; el._last = html; }
  renderFails(ds);
}
function renderFails(ds) {
  const el = $('#fails');
  if (!el) return;
  const failed = ds.filter(d => (recFor(d) || {}).status === 'error');
  let html = '';
  if (failed.length) {
    const needLibs = failed.some(d => /rasterio/i.test(recFor(d).error || ''));
    const hint = needLibs ? '<p class="hint">Run <code>pip install rasterio numpy</code> in the same Python, restart the app, then try again.</p>' : '';
    const head = ds.length === 1 ? 'No figures for this box.' : `No figures for ${failed.length} of ${plural(ds.length, 'box', 'boxes')}.`;
    html = `<div class="fails card" role="status"><p><b>${head}</b></p><ul>${failed.map(d => `<li>${esc(d.name)} <span class="code">${esc(d.code || '')}</span>: ${esc(recFor(d).error)} <button class="link" type="button" data-retry="${d.id}">Try again</button></li>`).join('')}</ul>${hint}</div>`;
  }
  if (el._last !== html) { el.innerHTML = html; el._last = html; }
}
function renderNotes() {
  const el = $('#notes');
  if (!el || !boxed().length) { if (el) el.innerHTML = ''; return; }
  const one = boxed().length === 1;
  const natAll = currentNational(boxed());
  el.innerHTML = `<p>Figures are WorldPop ${esc(S.cfg.release || 'R2025A')} estimates for ${S.year}: people by sex and five-year age group on a ${gridLabel(S.grid)} grid${S.grid === '1km' ? ', adjusted to UN national totals' : ''}, summed inside ${one ? 'the district’s bounding box' : 'each district’s bounding box'} from GO. The data are constrained, meaning people are placed only where buildings are mapped. The release covers 2015 to 2030, so recent and future years are modelled projections, not counts.</p>
    ${natAll.state !== 'none' ? `<p>The lighter bars behind the pyramid are ${esc(natAll.label)} as a whole: the same release and year, added up over the whole country from the 1 km files and shown as shares of its population, so its shape can be compared with the box. They only appear in the Share of total view.</p>` : ''}
    <p>WorldPop’s files are per country, so people across a border are left out even when the box crosses it. Inside the country, a bounding box still takes in parts of neighbouring districts, so read the totals as the population around the event; the shares by sex and age are the more reliable part.${S.grid === '1km' ? ' The 100 m grid isn’t UN-adjusted, so its totals differ a little from these.' : ''}</p>`;
}

let map = null, rects = new Map();
function whenLeaflet(ok, fail) {
  if (window.L) return ok();
  if (document.readyState === 'complete') return fail();
  window.addEventListener('load', () => (window.L ? ok() : fail()), {once: true});
}
function renderMap() {
  const el = $('#map');
  if (!el) return;
  const ds = boxed();
  if (map) { map.remove(); map = null; }
  rects = new Map();
  if (!ds.length) { el.hidden = true; return; }
  whenLeaflet(() => {
    if (!document.body.contains(el)) return;
    map = L.map(el, {scrollWheelZoom: false, zoomSnap: 0.25});
    map.attributionControl.setPrefix('<a href="https://leafletjs.com" target="_blank" rel="noopener">Leaflet</a>');
    addBasemap(map);
    const red = getComputedStyle(document.documentElement).getPropertyValue('--red').trim() || '#D3242E';
    const group = L.featureGroup().addTo(map);
    for (const d of ds) {
      const [w, s, e, n] = d.bounds;
      const r = L.rectangle([[s, w], [n, e]], {color: red, weight: 1.5, fillColor: red, fillOpacity: 0.06});
      r.bindTooltip(`${d.name} (${d.code || 'no code'})`, {sticky: true});
      r.on('click', () => selectTab(String(d.id)));
      r.addTo(group);
      rects.set(String(d.id), r);
    }
    map.fitBounds(group.getBounds(), {padding: [24, 24], maxZoom: 9});
    highlightMap();
  }, () => {
    el.innerHTML = '<p class="map-off">The map couldn’t load (no access to cdnjs.cloudflare.com). The boxes are listed below.</p>';
    el.style.height = 'auto';
  });
}
function addBasemap(target) {
  const main = S.cfg.tiles, spare = S.cfg.fallback_tiles;
  const opts = t => ({maxZoom: t.maxZoom || 19, attribution: t.attribution || '', referrerPolicy: 'strict-origin-when-cross-origin'});
  const layer = L.tileLayer(main.url, opts(main));
  let loaded = 0, failed = 0;
  layer.on('tileload', () => { loaded++; });
  layer.on('tileerror', () => {
    failed++;
    if (spare && !loaded && failed === 4 && target.hasLayer(layer)) {
      target.removeLayer(layer);
      L.tileLayer(spare.url, opts(spare)).addTo(target);
    }
  });
  layer.addTo(target);
}
function highlightMap() {
  for (const [id, r] of rects) {
    const on = S.tab === 'all' || S.tab === id;
    r.setStyle({weight: on ? 2.5 : 1, opacity: on ? 1 : 0.45, fillOpacity: on ? 0.12 : 0.02});
    if (S.tab === id) r.bringToFront();
  }
}

/* ------------------------------------------------------------------ CSV */
function downloadCSV() {
  const c = S.chain;
  const head = ['event_id', 'event_name', 'field_report_ids', 'district_id', 'district_code', 'district_name', 'country_iso3',
    'bbox_west', 'bbox_south', 'bbox_east', 'bbox_north', 'worldpop_release', 'worldpop_grid', 'worldpop_year', 'age_group', 'age_from', 'male', 'female', 'total', 'emergency_url',
    'national_share_male_pct', 'national_share_female_pct'];
  const lines = [head];
  for (const d of boxed()) {
    const r = recFor(d);
    if (!r || r.status !== 'done') continue;
    const natRec = d.country_iso3 ? S.nat[natKey(d.country_iso3)] : null;
    const natRows = natRec && natRec.status === 'done' ? natRec.pyramid : null;
    const NT = natRows ? sumRows(natRows) || 1 : 1;
    const natBy = natRows ? new Map(natRows.map(x => [x.class, x])) : null;
    const share = (row, sex) => { const n = natBy && natBy.get(row.class); return n ? (n[sex] / NT * 100).toFixed(4) : ''; };
    for (const row of r.pyramid) lines.push([c.event.id, c.event.name, d.fr_ids.join(' '), d.id, d.code, d.name, d.country_iso3,
      ...d.bounds, S.cfg.release || 'R2025A', S.grid, S.year, row.label, row.class, row.male.toFixed(2), row.female.toFixed(2), (row.male + row.female).toFixed(2), goEmergencyUrl(c.event.id), share(row, 'male'), share(row, 'female')]);
  }
  const cell = v => { const s = String(v ?? ''); return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
  const blob = new Blob(['\ufeff' + lines.map(l => l.map(cell).join(',')).join('\r\n')], {type: 'text/csv;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `go-emergency-${c.event.id}-worldpop-${S.year}-${S.grid}.csv`;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
}

/* --------------------------------------------------------------- wiring */
function idFromHash() { const m = location.hash.match(/^#event-(\d+)$/); return m ? Number(m[1]) : null; }

$('#events').addEventListener('click', ev => { const b = ev.target.closest('button.ev'); if (b) selectEvent(Number(b.dataset.id)); });
$('#q').addEventListener('input', ev => { S.q = ev.target.value; renderList(); });
$('#onlyFr').addEventListener('change', ev => { S.onlyFr = ev.target.checked; renderList(); });
$('#months').addEventListener('change', ev => { S.months = Number(ev.target.value); loadEvents(); });
$('#year').addEventListener('change', ev => {
  S.year = Number(ev.target.value);
  if (S.chain) { S.grow = true; renderDetail(); startWorldPop(); startNational(); }
});
$('#grid').addEventListener('change', ev => {
  S.grid = ev.target.value;
  if (S.chain) { S.grow = true; renderDetail(); startWorldPop(); startNational(); }
});
$('#refresh').addEventListener('click', () => loadEvents(true));
window.addEventListener('hashchange', () => { const id = idFromHash(); if (id && id !== S.eventId) selectEvent(id); });

const detail = $('#detail');
detail.addEventListener('click', ev => {
  const t = ev.target.closest('[data-tab],[data-mode],[data-retry],[data-natretry],#csv');
  if (!t) return;
  if (t.dataset.natretry) {
    for (const d of boxed()) if (d.country_iso3 && (S.nat[natKey(d.country_iso3)] || {}).status === 'error') delete S.nat[natKey(d.country_iso3)];
    startNational(); renderNatStatus();
  } else if (t.dataset.tab) selectTab(t.dataset.tab);
  else if (t.dataset.mode) { S.mode = t.dataset.mode; renderHero(); }
  else if (t.dataset.retry) {
    const d = boxed().find(x => String(x.id) === t.dataset.retry);
    if (!d || !d.country_iso3) return;
    S.wp[keyOf(d)] = {status: 'queued'};
    enqueue(jobFor(d));
    updateLive();
  } else if (t.id === 'csv') downloadCSV();
});
detail.addEventListener('change', ev => {
  if (ev.target.id !== 'figSel') return;
  S.apply.choice = ev.target.value;
  const input = $('#figNum');
  input.hidden = S.apply.choice !== 'custom';
  if (!input.hidden) input.focus();
  renderApplyOut();
});
detail.addEventListener('input', ev => {
  if (ev.target.id !== 'figNum') return;
  S.apply.custom = ev.target.value;
  renderApplyOut();
});

async function init() {
  try { S.cfg = await api('api/config'); }
  catch (e) {
    S.cfg = {months: 6, year: 2026, years: Array.from({length: 16}, (_, i) => 2030 - i), grid: '1km', grids: ['1km', '100m'], release: 'R2025A',
      tiles: {url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png', maxZoom: 19, attribution: '&copy; OpenStreetMap contributors'}, fallback_tiles: null};
  }
  S.months = S.cfg.months; S.year = S.cfg.year; S.grid = S.cfg.grid;
  const months = [...new Set([3, 6, 12, 24, S.months])].sort((a, b) => a - b);
  $('#months').innerHTML = months.map(m => `<option value="${m}"${m === S.months ? ' selected' : ''}>Last ${m} months</option>`).join('');
  $('#year').innerHTML = S.cfg.years.map(y => `<option value="${y}"${y === S.year ? ' selected' : ''}>${y}</option>`).join('');
  $('#grid').innerHTML = S.cfg.grids.map(g => `<option value="${g}"${g === S.grid ? ' selected' : ''}>${gridLabel(g)}</option>`).join('');
  await loadEvents();
  const id = idFromHash();
  if (id) {
    await selectEvent(id);
    const b = document.querySelector(`button.ev[data-id="${id}"]`);
    if (b) b.scrollIntoView({block: 'nearest'});
  }
}
init();
})();
</script>
</body>
</html>
"""


OSM_TILES = {"url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png", "maxZoom": 19,
             "attribution": '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}
FALLBACK_TILES = {"url": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
                  "maxZoom": 16, "attribution": "Tiles &copy; Esri &mdash; Esri, DeLorme, NAVTEQ"}


def config_payload():
    tiles = dict(OSM_TILES)
    if CONFIG["tiles"]:
        tiles = {"url": CONFIG["tiles"], "maxZoom": 19, "attribution": CONFIG["tiles_attribution"] or ""}
    try:
        raster_libs()
        rasters_ok = True
    except RuntimeError:
        rasters_ok = False
    return {"months": CONFIG["months"], "year": CONFIG["year"], "years": WORLDPOP_YEARS,
            "grid": CONFIG["grid"], "grids": list(GRIDS), "release": WORLDPOP_RELEASE,
            "rasters_ok": rasters_ok, "tiles": tiles, "fallback_tiles": None if CONFIG["tiles"] else FALLBACK_TILES,
            "cached_results": len(WP_STORE), "version": VERSION}


class Handler(BaseHTTPRequestHandler):
    server_version = f"GOxWorldPop/{VERSION}"

    def log_message(self, *args):
        pass   # upstream calls are logged instead

    def _send(self, status, body, content_type):
        data = body.encode("utf-8") if isinstance(body, str) else body
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload, status=200):
        self._send(status, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)

        def arg(name, default=None):
            return (query.get(name) or [default])[0]

        try:
            if url.path in ("/", "/index.html"):
                return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
            if url.path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if url.path == "/api/config":
                return self._json(config_payload())
            if url.path == "/api/events":
                months = int(arg("months", CONFIG["months"]))
                if not 1 <= months <= 36:
                    raise ValueError("months must be between 1 and 36")
                return self._json(fetch_events(months, refresh=arg("refresh") == "1"))
            match = re.fullmatch(r"/api/event/(\d+)", url.path)
            if match:
                return self._json(build_event_chain(int(match.group(1)), refresh=arg("refresh") == "1"))
            if url.path == "/api/worldpop/submit":
                bounds = parse_bounds(arg("bounds", ""))
                year = int(arg("year", CONFIG["year"]))
                if year not in WORLDPOP_YEARS:
                    raise ValueError("WorldPop R2025A covers 2015-2030")
                grid = arg("grid", CONFIG["grid"])
                if grid not in GRIDS:
                    raise ValueError("grid must be 1km or 100m")
                iso3 = (arg("iso3") or "").upper()
                if not re.fullmatch(r"[A-Z]{3}", iso3):
                    raise ValueError("The district's country isn't known, so there's no WorldPop file to read")
                return self._json(worldpop_submit(iso3, bounds, year, grid))
            if url.path == "/api/worldpop/national":
                year = int(arg("year", CONFIG["year"]))
                if year not in WORLDPOP_YEARS:
                    raise ValueError("WorldPop R2025A covers 2015-2030")
                iso3 = (arg("iso3") or "").upper()
                if not re.fullmatch(r"[A-Z]{3}", iso3):
                    raise ValueError("iso3 must be a three-letter country code")
                return self._json(worldpop_national(iso3, year))
            match = re.fullmatch(r"/api/worldpop/task/([^/]+)", url.path)
            if match:
                return self._json(worldpop_task(match.group(1)))
            return self._json({"error": "Not found"}, 404)
        except ValueError as error:
            return self._json({"error": str(error)}, 400)
        except UpstreamError as error:
            return self._json({"error": str(error)}, 502)
        except Exception as error:   # keep serving; show the reason in the page
            log("error", repr(error))
            return self._json({"error": f"Unexpected error: {error}"}, 500)


def run_check():
    ok = True
    try:
        page = http_get_json(f"{CONFIG['go_api']}/event/?limit=1")
        print(f"GO API: ok, {page.get('count')} emergencies")
    except UpstreamError as error:
        ok = False
        print(f"GO API: failed. {error}")
    try:
        np, rasterio, _, _ = raster_libs()
        print(f"rasterio {rasterio.__version__} (GDAL {rasterio.__gdal_version__}) and numpy {np.__version__}: ok")
    except RuntimeError as error:
        ok = False
        print(f"rasterio/numpy: missing. {error}")
    probe = raster_url("AGO", "f", 0, 2015, "1km")
    request = urllib.request.Request(probe, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-1023"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            ranged = response.status == 206
        print("WorldPop data server: ok" + ("" if ranged else " (no partial downloads, so the 100 m grid may be slow)"))
    except urllib.error.HTTPError as error:
        print(f"WorldPop data server: reachable, but it answered HTTP {error.code} for the test file {probe.rsplit('/', 1)[-1]}")
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError) as error:
        ok = False
        print(f"WorldPop data server: failed. {getattr(error, 'reason', error)}")
    return 0 if ok else 1


def default_cache_path():
    here = Path(__file__).resolve().parent
    if os.access(here, os.W_OK):
        return here / "go_worldpop_cache.json"
    return Path(tempfile.gettempdir()) / "go_worldpop_cache.json"


def default_data_dir():
    here = Path(__file__).resolve().parent
    if os.access(here, os.W_OK):
        return here / "worldpop_rasters"
    return Path(tempfile.gettempdir()) / "worldpop_rasters"


def main(argv=None):
    global WP_STORE
    this_year = min(max(dt.date.today().year, WORLDPOP_YEARS[-1]), WORLDPOP_YEARS[0])
    parser = argparse.ArgumentParser(
        description="Sex and age (WorldPop) for the districts named in IFRC GO field reports.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1",
                        help="interface to bind (default 127.0.0.1; use 0.0.0.0 to allow other machines, "
                             "e.g. in Docker, to connect)")
    parser.add_argument("--months", type=int, default=6, help="period shown when the page opens (default 6)")
    parser.add_argument("--year", type=int, default=this_year, choices=WORLDPOP_YEARS, metavar="YEAR",
                        help=f"WorldPop year, 2015-2030 (default {this_year})")
    parser.add_argument("--grid", default="1km", choices=GRIDS, help="default WorldPop grid (default 1km)")
    parser.add_argument("--data-dir", default=None, help="where downloaded WorldPop rasters are kept")
    parser.add_argument("--cache", default=None, help="file for computed box results")
    parser.add_argument("--tiles", default=None, help="basemap tile URL template with {z}/{x}/{y}")
    parser.add_argument("--tiles-attribution", default=None, help="attribution text for --tiles")
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    parser.add_argument("--check", action="store_true", help="test GO, WorldPop and rasterio, then exit")
    parser.add_argument("--go-api", default=CONFIG["go_api"], help=argparse.SUPPRESS)
    parser.add_argument("--worldpop-base", default=CONFIG["worldpop_base"], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    CONFIG.update(go_api=args.go_api.rstrip("/"), worldpop_base=args.worldpop_base.rstrip("/"),
                  months=max(1, min(36, args.months)), year=args.year, grid=args.grid,
                  data_dir=str(Path(args.data_dir) if args.data_dir else default_data_dir()),
                  tiles=args.tiles, tiles_attribution=args.tiles_attribution)
    if args.check:
        return run_check()

    cache_path = Path(args.cache) if args.cache else default_cache_path()
    WP_STORE = JsonStore(cache_path)

    server = None
    for port in range(args.port, args.port + 10):
        try:
            server = ThreadingHTTPServer((args.host, port), Handler)
            break
        except OSError:
            continue
    if server is None:
        print(f"Ports {args.port}-{args.port + 9} are all busy. Try --port 9000.")
        return 1
    server.daemon_threads = True
    # 0.0.0.0/:: aren't addresses a browser can open; show/open 127.0.0.1 instead.
    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{display_host}:{server.server_address[1]}/"
    print(f"\nGO x WorldPop is running at {url}")
    print(f"WorldPop rasters are saved in {CONFIG['data_dir']}")
    print(f"Box results are cached in {cache_path} ({len(WP_STORE)} so far)")
    try:
        raster_libs()
    except RuntimeError as error:
        print(f"\nNote: {error}")
    print("Press Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(0.8, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
