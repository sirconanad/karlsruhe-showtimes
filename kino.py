#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kino.py
====================

Pull the cinema program for Karlsruhe from kino.de's program API and build /
update an RSS 2.0 feed ("which movies are currently screened in Karlsruhe").

The HTML page https://www.kino.de/kinoprogramm/stadt/karlsruhe/ is a JavaScript
single-page app. The showtimes are loaded *client-side* from an internal JSON
API (reverse-engineered from kino.de's own JS bundles):

    GET https://kntkapi.apps.stroeermb.de/api/city/<CITY_ID>/      -> movies + cinemas_by_movie
    GET https://kntkapi.apps.stroeermb.de/api/cinema/<SPC_ID>/     -> per-cinema showtimes

Karlsruhe's CITY_ID is 5360. Times in the API are UTC (suffix "Z"); kino.de
renders them in the visitor's local timezone, so we convert to Europe/Berlin.

Feed behaviour (configurable):
  * one RSS <item> per movie
  * covers the full published week
  * append-only: once seen, an item stays in the feed. While a film keeps
    playing, its description is refreshed run-by-run; when it leaves the
    program it is archived (frozen) instead of being removed.

Pure Python 3.9+ standard library – no pip dependencies.

Usage:
    python3 kino.py [--output kinoprogramm.xml]
                                 [--state feed_state.json] [--city-id 5360]
                                 [--ttl 30] [--verbose]

Cron (update every 30 minutes; adjust */30 or */10 / 0 for 60 min).
Run from the repository checkout directory:
    */30 * * * * cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino.py >> kino-rss.log 2>&1
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from email.utils import format_datetime
from xml.sax.saxutils import escape, quoteattr

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except ImportError:  # pragma: no cover - very old Python
    ZoneInfo = None

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CITY_ID = 5360                    # Karlsruhe (from data-city-id on the page)
API_BASE = "https://kntkapi.apps.stroeermb.de/api"
CITY_PAGE = "https://www.kino.de/kinoprogramm/stadt/karlsruhe/"
USER_AGENT = ("Mozilla/5.0 (compatible; kino-rss-feed/1.0; "
              "+https://github.com/sirconanad/karlsruhe-showtimes)")

# Version enrichment source.
# The kntkapi showtime endpoint does **not** expose every screening's language
# version: for Filmpalast am ZKM (and some others) it omits OV/OmU/OmeU showings
# entirely or leaves their `version` empty. That data *is* published publicly:
# kino.de's partner site cinema.de lists versioned screenings as separate film
# entries whose title carries a suffix ("Wie verhext (OF)", "... (Imax) (OF)",
# "... 3D"). We consult cinema.de as a secondary, best-effort source and
# re-label the matching (cinema, day, time) showtimes. Its robots.txt does
# *not* disallow the /kino/kinoprogramm path.
CINEMA_DE_URL = "https://www.cinema.de/kino/kinoprogramm"
CINEMA_DE_CITY_ID = 3519         # Karlsruhe (cinema.de id, differs from kino.de's)
CINEMA_DE_REFRESH_HOURS = 12.0   # how often to re-check cinema.de (cached in state)

# Showtime timestamps from the API are UTC; kino.de renders them in the
# visitor's local zone. For German cinemas this is Europe/Berlin.
LOCAL_TZ = "Europe/Berlin"

REQUEST_TIMEOUT = 20      # seconds per HTTP request
MAX_RETRIES = 3           # transient retries before giving up on a request
RETRY_BACKOFF = 2.0       # seconds between retries

WEEKDAY_SHORT = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")

# Human readable labels for the version codes used by the platform/kino.de.
VERSION_LABELS = {
    "OV": "OV",
    "OF": "OV",
    "OMU": "OmU",
    "OMEU": "OmeU",
    "OmdU": "OmdU",
    "3D": "3D",
    "IMAX": "IMAX",
    "DV": "DV",
    "ATMOS": "ATMOS",
    "4K": "4K",
}

VERSION_LEGEND = (
    "OV = Originalfassung (ohne Untertitel) · OmU = Original mit Untertiteln · "
    "OmeU = Original mit englischen Untertiteln · ohne Kennzeichnung = "
    "deutsche Fassung"
)


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------

def _request(url: str, timeout: int = REQUEST_TIMEOUT):
    """GET url with a browser-ish User-Agent. Returns raw bytes."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    })
    last_exc = None
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:  # pragma: no cover
            last_exc = exc
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_BACKOFF * (attempt + 1))
    raise last_exc


def fetch_json(url: str):
    """GET url and decode as JSON."""
    data = _request(url)
    return json.loads(data.decode("utf-8"))


# ---------------------------------------------------------------------------
# Data fetching (kntkapi.apps.stroeermb.de)
# ---------------------------------------------------------------------------

def fetch_city_program(city_id: int) -> dict:
    """City endpoint: movies currently screened + which cinemas play them."""
    return fetch_json(f"{API_BASE}/city/{city_id}/")


def fetch_cinema(cinema_id: int) -> dict:
    """Cinema endpoint: details, movies and full showtime list."""
    return fetch_json(f"{API_BASE}/cinema/{cinema_id}/")


ENTITY_URL = "https://www.kino.de/api/cinema-program/entity"


def discover_cinema_ids(city_id: int, city_data: dict, state: dict,
                        now: dt.datetime, refresh_hours: float) -> list:
    """Return the ids of all cinemas belonging to `city_id`.

    Two sources are unioned:
      * kntkapi's own city response (cinemas_by_movie) – always consulted,
        lives on a domain with no robots.txt;
      * kino.de's /api/cinema-program/entity list – the only *complete* source
        (kino.de's own mapping can miss cinemas; e.g. Kino im Blauen Salon).
        Because kino.de robots.txt disallows that path, we fetch it at most
        once every `refresh_hours` and cache the ids in the state file.
    """
    by_movie_ids = set()
    for entry in city_data.get("cinemas_by_movie", []):
        for cinema in entry.get("cinemas", []):
            by_movie_ids.add(int(cinema["id"]))

    cached = state.get("cinemas") or []
    cached_at = state.get("cinemas_fetched_at")  # epoch seconds
    stale = (cached_at is None
             or now.timestamp() - cached_at > refresh_hours * 3600
             or any(i not in cached for i in by_movie_ids))
    if stale:
        try:
            entity = fetch_json(ENTITY_URL)
            cached = [c["spcId"] for c in entity.get("cinemas", [])
                      if c.get("spcCityId") == city_id]
            state["cinemas"] = cached
            state["cinemas_fetched_at"] = now.timestamp()
        except Exception as exc:
            print(f"    ! could not refresh cinema list from kino.de API "
                  f"({exc}) – using cached/ kntkapi ids.", file=sys.stderr)
        # note: even on failure we keep `cached` (possibly empty) → by_movie_ids
        # still guarantees a baseline via the union below.

    ids = sorted(set(cached) | by_movie_ids)
    return ids, by_movie_ids


def fetch_movies_with_showtimes(city_data: dict, cinema_ids: list,
                                now: dt.datetime) -> dict:
    """Fetch each cinema and attach its future showtimes to the city movies.

    Returns {movie_id: {...}} with guaranteed upcoming showtimes, only for
    films that appear in the city's own movie list.
    """
    base = {str(m["id"]): dict(m) for m in city_data.get("movies", [])}

    showtimes_for: dict[str, list] = {}
    ok = 0
    for cinema_id in cinema_ids:
        try:
            cinema = fetch_cinema(cinema_id)
        except Exception as exc:  # keep going if one cinema is flaky
            print(f"    ! cinema {cinema_id}: could not fetch showtimes ({exc})",
                  file=sys.stderr)
            continue
        ok += 1
        name = cinema.get("name", f"Kino {cinema_id}")
        for st in cinema.get("showtimes", []):
            movie_id = str(st.get("movie", {}).get("id"))
            if movie_id not in base:
                continue  # showtime for a film not in the city list / not current
            local = to_local(ZoneInfo(LOCAL_TZ), st["showtime"])
            if local < now:
                continue  # drop already-started screenings
            showtimes_for.setdefault(movie_id, []).append({
                "when": local,
                "cinema": name,
                "cinema_id": cinema_id,
                "versions": st.get("version") or [],
                "ticket": st.get("ticket_purchase_url") or "",
            })

    result = {}
    for movie_id, raw in base.items():
        sts = sorted(showtimes_for.get(movie_id, []), key=lambda s: s["when"])
        if not sts:
            continue  # no upcoming screenings → not currently watchable
        result[movie_id] = {
            "id": movie_id,
            "title": raw.get("title", "").strip() or f"Film {movie_id}",
            "link": f"{CITY_PAGE}#{movie_id}",
            "poster": raw.get("media", {}).get("poster_url") or "",
            "genres": list(raw.get("genres", {}).get("names", [])),
            "fsk": raw.get("fsk"),
            "duration": raw.get("duration"),
            "countries": list(raw.get("production_countries", {}).get("names", [])),
            "release_date": raw.get("release_date"),
            "distributor": raw.get("distributor"),
            "summary": (raw.get("summary") or "").strip(),
            "showtimes": sts,
        }
    return result, ok


# ---------------------------------------------------------------------------
# Time handling
# ---------------------------------------------------------------------------

def to_local(tz: ZoneInfo, stamp: str) -> dt.datetime:
    """Parse '2026-12-01T13:30:00Z' (UTC) and return tz-aware datetime."""
    utc = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return utc.astimezone(tz)


def format_day(d: dt.datetime) -> str:
    return f"{WEEKDAY_SHORT[d.weekday()]} {d.day:02d}.{d.month:02d}."


def format_time(d: dt.datetime) -> str:
    return f"{d.hour:02d}:{d.minute:02d}"


# ---------------------------------------------------------------------------
# Program assembly
# ---------------------------------------------------------------------------

def version_label(versions) -> str:
    parts = [VERSION_LABELS.get(v, v) for v in (versions or [])]
    return " · ".join(parts) if parts else ""


# ---------------------------------------------------------------------------
# Version enrichment (secondary source: cinema.de)
# ---------------------------------------------------------------------------
#
# kntkapi (the primary API) does not reliably carry language-version info for
# every cinema (notably Filmpalast am ZKM). cinema.de publishes the same program
# with the language version appended to the film title ("Wie verhext (OF)",
# "... (Imax) (OF)", "... 3D"). We parse its per-day pages and re-label the
# matching (cinema, date, time) showtimes. Best-effort: a failure here only
# means we keep the (sparse) kntkapi version info.

def _norm_cinema_name(name: str) -> str:
    """Lower-case alnum key used to compare cinema names across sources."""
    return "".join(c.lower() for c in (name or "") if c.isalnum())


def _cinema_token_set(name: str):
    return set(re.findall(r"[a-z0-9]+", name.lower()))


def cinema_names_match(a: str, b: str) -> bool:
    """Tolerant cinema-name match (kntkapi name vs cinema.de name)."""
    ta, tb = _cinema_token_set(a), _cinema_token_set(b)
    if not ta or not tb:
        return False
    shared = ta & tb
    if not shared:
        return False
    return len(shared) / len(ta | tb) >= 0.5


def _token_version_codes(token: str):
    """Map one parenthesised title-suffix token (e.g. 'OF', 'Imax') to
    normalized version codes."""
    t = re.sub(r"[\s\-/]", "", token).lower()
    codes = []
    if "imax" in t:
        codes.append("IMAX")
    if "3d" in t:
        codes.append("3D")
    if "omeu" in t:
        codes.append("OMEU")
    if "omu" in t:
        codes.append("OMU")
    if "omdu" in t:
        codes.append("OmdU")
    if t in ("of", "ov", "originalfassung"):
        codes.append("OV")
    if "atmos" in t:
        codes.append("ATMOS")
    if "4k" in t:
        codes.append("4K")
    if t in ("dv", "dolbyvision"):
        codes.append("DV")
    return codes


def versions_from_title(title: str):
    """Strip version markers from a cinema.de film title, return their codes.

      "Wie verhext"             -> []
      "Wie verhext 3D"          -> ["3D"]
      "Wie verhext (OF)"        -> ["OV"]
      "Die Tribute ... (Imax) (OF)" -> ["IMAX", "OV"]
    Unknown parentheticals (e.g. "(Ukrainische Sprachfassung)") are ignored.
    """
    codes = []
    rest = title
    while True:
        m = re.search(r"\(([^)]*)\)\s*$", rest)
        if not m:
            break
        codes.extend(_token_version_codes(m.group(1)))
        rest = rest[:m.start()].rstrip()
    if re.search(r"\b3D\s*$", rest):
        codes.append("3D")
    seen, out = set(), []
    for c in reversed(codes):
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def parse_cinema_de_day(html: str) -> dict:
    """Parse one cinema.de per-day kinoprogramm page.

    Returns {cinema_name_key: {HH:MM: [version codes]}}. A mapped time with an
    empty list means a German-language screening (no version). A time absent
    from a cinema's map was not listed on cinema.de that day.
    """
    result = {}
    headers = list(re.finditer(r'heading-he"[^>]*>\s*([^<]+?)\s*</a>', html))
    for i, m in enumerate(headers):
        section = html[m.end(): headers[i + 1].start() if i + 1 < len(headers) else len(html)]
        cinema_key = _norm_cinema_name(m.group(1))
        day = result.setdefault(cinema_key, {})
        # blocks[0] is the column header row; the rest are films.
        for block in re.split(r'<div class="screenings-by-theater">', section)[1:]:
            mm = re.search(r'<div class="movie">\s*(.*?)\s*</div>', block, re.S)
            if not mm:
                continue
            title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", mm.group(1))).strip()
            versions = versions_from_title(title)
            times = re.findall(r'class="cinde-tag"[^>]*>\s*([0-9]{2}:[0-9]{2})\s*</span>', block)
            for t in times:
                if versions:
                    day[t] = versions
                elif t not in day or not day[t]:
                    day[t] = []  # German default (unless a versioned entry claimed it)
    return result


def fetch_cinema_de_day(day_iso: str, city_id: int) -> dict:
    """Fetch + parse the cinema.de kinoprogramm page for one day (all cinemas)."""
    url = f"{CINEMA_DE_URL}?city={city_id}&day={day_iso}"
    html = _request(url).decode("utf-8")
    return parse_cinema_de_day(html)


def enrich_showtime_versions(movies: dict, state: dict, now: dt.datetime,
                             city_id: int, refresh_hours: float) -> int:
    """Re-label showtimes' language versions using cinema.de.

    Mutates `movies` in place and returns the number of labels applied. Results
    are cached per day in the state file and re-fetched roughly every
    `refresh_hours` (plus any day not seen before). Best-effort / fail-safe.
    """
    days = sorted({s["when"].date().isoformat()
                   for m in movies.values() for s in m["showtimes"]})
    if not days:
        return 0

    cache = state.setdefault("version_enrich", {})
    by_date = cache.setdefault("by_date", {})
    fetched_at = cache.get("fetched_at")

    keep_from = (now - dt.timedelta(days=20)).date().isoformat()
    for d in [d for d in by_date if d < keep_from]:
        del by_date[d]

    stale = (fetched_at is None
             or now.timestamp() - fetched_at > refresh_hours * 3600)
    to_fetch = [d for d in days if d not in by_date or stale]

    for d in to_fetch:
        try:
            by_date[d] = fetch_cinema_de_day(d, city_id)
        except Exception as exc:
            print(f"    ! version enrichment: cinema.de day {d} failed "
                  f"({exc}) – keeping kntkapi versions.", file=sys.stderr)
    if to_fetch:
        cache["fetched_at"] = now.timestamp()

    applied = 0
    for m in movies.values():
        for s in m["showtimes"]:
            day_map = by_date.get(s["when"].date().isoformat()) or {}
            t = s["when"].strftime("%H:%M")
            key = _norm_cinema_name(s["cinema"])
            found = None
            for cine_key, times in day_map.items():
                if cinema_names_match(key, cine_key) and t in times:
                    found = times[t]
                    break
            if not found:
                continue  # no cinema.de data for this slot -> keep kntkapi
            if found and found != s["versions"]:
                s["versions"] = list(found)
                applied += 1
            # found == [] (German) is deliberately not applied so we never clear
            # a version that the primary API did report for other cinemas.
    return applied


# ---------------------------------------------------------------------------
# RSS description
# ---------------------------------------------------------------------------

def render_description(m: dict) -> str:
    parts = []

    if m["poster"]:
        parts.append(f'<img src="{escape(m["poster"])}" alt="Poster" width="120" '
                     f'style="float:left;margin:0 10px 10px 0"/>')

    if m["summary"]:
        parts.append(escape(m["summary"]))

    meta = []
    if m["genres"]:
        meta.append("Genres: " + escape(", ".join(m["genres"])))
    if m["fsk"] is not None:
        meta.append(f"FSK {m['fsk']}")
    if m["duration"]:
        meta.append(f"Dauer {m['duration']} Min.")
    if m["countries"]:
        meta.append(escape(", ".join(m["countries"])))
    if m["release_date"]:
        try:
            rd = to_local(ZoneInfo(LOCAL_TZ), m["release_date"])
            meta.append(f"Kinostart {format_day(rd)}")
        except Exception:
            pass
    if meta:
        parts.append(" · ".join(meta))

    # showtimes, one line per screening, each linked to ticket booking
    st_lines = []
    any_versioned = False
    for s in m["showtimes"]:
        label = f"{format_day(s['when'])} · {format_time(s['when'])} · {escape(s['cinema'])}"
        if s["versions"]:
            any_versioned = True
            label += f" · ({escape(version_label(s['versions']))})"
        if s["ticket"]:
            st_lines.append(f"<a href=\"{escape(s['ticket'])}\" rel=\"nofollow\">{label}</a>")
        else:
            st_lines.append(label)
    if st_lines:
        parts.append("<strong>Spielzeiten (kinoprogramm karlsruhe):</strong>")
        parts.append("<ul>" + "".join(f"<li>{line}</li>" for line in st_lines) + "</ul>")
        if any_versioned:
            parts.append(VERSION_LEGEND)
    else:
        parts.append("Derzeit keine (bevorstehenden) Vorstellungen gelistet.")

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Persistent state (append-only archive)
# ---------------------------------------------------------------------------

STATE_SCHEMA = 1


def load_state(path: str) -> dict:
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                state = json.load(fh)
            if isinstance(state, dict) and "items" in state:
                return state
        except Exception:
            pass
    return {"schema": STATE_SCHEMA, "items": {}}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def merge_state(current: dict, state: dict, now: dt.datetime) -> list:
    """Merge the freshly fetched program into the append-only archive.

    Returns a list of item dicts ready for RSS rendering, ordered with
    currently-playing movies first (newest arrivals on top), then archived
    (frozen) movies.
    """
    now_ts = now.timestamp()
    now_rfc = format_datetime(now)
    items = state.setdefault("items", {})

    stats = {"new": 0, "updated": 0, "archived": 0}

    for movie_id, m in current.items():
        desc = render_description(m)
        if movie_id not in items:
            items[movie_id] = {
                "guid": movie_id,
                "title": m["title"],
                "link": m["link"],
                "poster": m["poster"],
                "genres": m["genres"],
                "pub_date": now_rfc,
                "first_seen": now_ts,
                "last_seen": now_ts,
                "archived": False,
                "description": desc,
                "showtimes": [s["when"].isoformat() for s in m["showtimes"]],
            }
            stats["new"] += 1
        else:
            it = items[movie_id]
            it["title"] = m["title"]
            it["link"] = m["link"]
            it["poster"] = m["poster"]
            it["genres"] = m["genres"]
            it["archived"] = False
            it["last_seen"] = now_ts
            it["description"] = desc
            it["showtimes"] = [s["when"].isoformat() for s in m["showtimes"]]
            stats["updated"] += 1

    # Archive (freeze) movies that are no longer in the program.
    for movie_id, it in items.items():
        if movie_id not in current and not it.get("archived"):
            it["archived"] = True
            it["archived_at"] = now_rfc
            stats["archived"] += 1

    def sort_key(it):
        return (it["archived"], -it["first_seen"])

    ordered = sorted(items.values(), key=sort_key)
    return ordered, stats


# ---------------------------------------------------------------------------
# RSS rendering
# ---------------------------------------------------------------------------

def render_rss(feed_meta: dict, items: list, channel_desc: str, ttl: int,
               last_build: dt.datetime) -> str:
    out = []
    out.append('<?xml version="1.0" encoding="UTF-8"?>')
    out.append('<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">')
    out.append("  <channel>")
    out.append(f"    <title>{escape(feed_meta['title'])}</title>")
    out.append(f"    <link>{escape(feed_meta['link'])}</link>")
    out.append(f"    <description>{escape(channel_desc)}</description>")
    out.append("    <language>de-de</language>")
    out.append(f"    <lastBuildDate>{format_datetime(last_build)}</lastBuildDate>")
    out.append(f"    <ttl>{int(ttl)}</ttl>")
    if feed_meta.get("self"):
        out.append(f'    <atom:link href={quoteattr(feed_meta["self"])} '
                   f'rel="self" type="application/rss+xml"/>')
    out.append(f"    <image><url>{escape(feed_meta['image'])}</url>"
               f"<title>{escape(feed_meta['title'])}</title>"
               f"<link>{escape(feed_meta['link'])}</link>"
               f"<width>32</width><height>32</height></image>")
    for it in items:
        out.append("    <item>")
        out.append(f"      <title>{escape(it['title'])}</title>")
        out.append(f"      <link>{escape(it['link'])}</link>")
        out.append(f"      <description><![CDATA[{it['description']}]]></description>")
        out.append(f'      <guid isPermaLink="false">kino-de-{CITY_PAGE.split("/")[2]}-'
                   f'{it["guid"]}</guid>')
        out.append(f"      <pubDate>{it['pub_date']}</pubDate>")
        if it["genres"]:
            for g in it["genres"]:
                out.append(f"      <category>{escape(g)}</category>")
        out.append("    </item>")
    out.append("  </channel>")
    out.append("</rss>")
    return "\n".join(out) + "\n"


def write_feed(path: str, xml_text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(xml_text)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    argp = argparse.ArgumentParser(description="Build/update a Karlsruhe cinema RSS feed from kino.de.")
    argp.add_argument("--output", default="kinoprogramm.xml",
                      help="RSS file to write (default: %(default)s)")
    argp.add_argument("--state", default="feed_state.json",
                      help="Persistent state/archive file (default: %(default)s)")
    argp.add_argument("--city-id", type=int, default=DEFAULT_CITY_ID,
                      help=f"kino.de city id (default: {DEFAULT_CITY_ID})")
    argp.add_argument("--cinema-list-refresh-hours", type=float, default=12.0,
                      help="How often to re-fetch kino.de's cinema list for the "
                           "city (kept low because kino.de robots.txt disallows "
                           "its /api/ path; default: %(default)s hours)")
    argp.add_argument("--ttl", type=int, default=30,
                      help="RSS <ttl> in minutes (default: %(default)s)")
    argp.add_argument("--feed-title", default="Kinoprogramm Karlsruhe (kino.de)",
                      help="RSS channel title (default: %(default)s)")
    argp.add_argument("--self-url", default=None,
                      help="Public URL of the feed for the atom self-link (optional)")
    argp.add_argument("--cinema-de-city-id", type=int, default=CINEMA_DE_CITY_ID,
                      help="cinema.de city id for version enrichment "
                           "(default: %(default)s = Karlsruhe)")
    argp.add_argument("--version-enrich-refresh-hours", type=float,
                      default=CINEMA_DE_REFRESH_HOURS,
                      help="How often to re-check cinema.de for version labels "
                           "(cached in the state file; default: %(default)s hours)")
    argp.add_argument("--no-version-enrichment", action="store_true",
                      help="Disable enriching language versions from cinema.de")
    argp.add_argument("--verbose", action="store_true", help="Verbose output")
    args = argp.parse_args(argv)

    now = dt.datetime.now(ZoneInfo(LOCAL_TZ))

    # 1) city-level movie list
    print(f"[{now:%Y-%m-%d %H:%M:%S}] Fetching city {args.city_id} …")
    try:
        city_data = fetch_city_program(args.city_id)
    except Exception as exc:
        print(f"ERROR: could not fetch city {args.city_id}: {exc}", file=sys.stderr)
        print("Feed not updated (kept last good version).", file=sys.stderr)
        return 1

    # 2) load archive state (also holds the cached cinema list)
    state = load_state(args.state)

    # 3) discover the city's cinemas (kntkapi ids + periodically kino.de's list)
    cinema_ids, by_movie_ids = discover_cinema_ids(
        args.city_id, city_data, state, now, args.cinema_list_refresh_hours)
    print(f"    {len(city_data.get('movies', []))} movies, "
          f"{len(cinema_ids)} cinemas found "
          f"({len(by_movie_ids)} from kntkapi response).")

    # 4) assemble movies with upcoming showtimes
    movies, cinemas_ok = fetch_movies_with_showtimes(
        city_data, cinema_ids, now)

    # 4b) enrich language versions from the secondary source (cinema.de). The
    # kntkapi API omits OV/OmU/OmeU for some cinemas (e.g. Filmpalast am ZKM).
    n_enriched = 0
    if not args.no_version_enrichment:
        n_enriched = enrich_showtime_versions(
            movies, state, now, args.cinema_de_city_id,
            args.version_enrich_refresh_hours)

    total_showtimes = sum(len(m["showtimes"]) for m in movies.values())
    if args.verbose:
        for m in movies.values():
            n = len(m["showtimes"])
            when = min((s["when"] for s in m["showtimes"]), default=None)
            print(f"    {m['title'][:70]:<72} {n:>2} shows"
                  + (f"  (ab {when:%d.%m %H:%M})" if when else ""))

    # 5) merge with archive state (reuses the state object from step 2)
    items, stats = merge_state(movies, state, now)
    save_state(args.state, state)

    # 6) render + write feed atomically
    feed_meta = {
        "title": args.feed_title,
        "link": CITY_PAGE,
        "image": "https://www.kino.de/favicon.ico",
        "self": args.self_url,
    }
    channel_desc = (
        "Kinoprogramm Karlsruhe: Filme, die gerade in Karlsruhe laufen, "
        "inkl. Spielzeiten nach Kino (Datenquelle: kino.de). "
        "Zeiten in MEZ/MESZ."
    )
    xml_text = render_rss(feed_meta, items, channel_desc, args.ttl, now)
    write_feed(args.output, xml_text)

    print(f"[{dt.datetime.now(ZoneInfo(LOCAL_TZ)):%Y-%m-%d %H:%M:%S}] "
          f"Wrote {args.output}: {len(items)} items "
          f"(new={stats['new']}, updated={stats['updated']}, "
          f"archived={stats['archived']}), {total_showtimes} upcoming showtimes, "
          f"{len(cinema_ids)} cinemas "
          f"({cinemas_ok} answered; discarded {len(cinema_ids) - cinemas_ok} failed)"
          + (f"; {n_enriched} version labels enriched from cinema.de" if n_enriched else "")
          + ".")
    return 0


if __name__ == "__main__":
    sys.exit(main())
