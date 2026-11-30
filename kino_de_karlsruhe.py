#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kino_de_karlsruhe.py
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
    python3 kino_de_karlsruhe.py [--output kinoprogramm.xml]
                                 [--state feed_state.json] [--city-id 5360]
                                 [--ttl 30] [--verbose]

Cron (update every 30 minutes; adjust */30 or */10 / 0 for 60 min).
Run from the repository checkout directory:
    */30 * * * * cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino_de_karlsruhe.py >> kino-rss.log 2>&1
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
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

# Showtime timestamps from the API are UTC; kino.de renders them in the
# visitor's local zone. For German cinemas this is Europe/Berlin.
LOCAL_TZ = "Europe/Berlin"

REQUEST_TIMEOUT = 20      # seconds per HTTP request
MAX_RETRIES = 3           # transient retries before giving up on a request
RETRY_BACKOFF = 2.0       # seconds between retries

WEEKDAY_SHORT = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")

# Human readable labels for the version codes used by the platform.
VERSION_LABELS = {
    "OV": "OV",
    "OMU": "OmU",
    "OMEU": "OmE",
    "3D": "3D",
    "IMAX": "IMAX",
}

VERSION_LEGEND = (
    "OV = Originalfassung · OmU = Original mit Untertiteln · "
    "OmE = Original mit englischen Untertiteln"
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
          f"({cinemas_ok} answered; discarded {len(cinema_ids) - cinemas_ok} failed).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
