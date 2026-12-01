# karlsruhe-showtimes — Kinoprogramm-Feed für Karlsruhe (kino.de)

Pulled kino.de's Karlsruhe cinema program into an RSS 2.0 feed, updated
automatically from a cronjob. **One RSS item per film** that is currently
screened in Karlsruhe, with a table of all upcoming showtimes — one row per
screening with **Cinema · Date · Time · Version**. Language versions are
marked per screening — `(OV)`, `(OmU)`, `(OmeU)`, `(IMAX)`, `(3D)` — an
empty version cell is the German-language default.

The generated feed lives at your own domain, e.g.:

```
https://example.com/kinoprogramm.xml
```

## Files

| File | Purpose |
|---|---|
| `kino.py` | The crawler / feed builder (pure Python 3.9+, **no pip deps**) |
| `kinoprogramm.xml` | The generated RSS feed (served at your domain, e.g. `example.com`) |
| `feed_state.json` | Persisted state: archive of items + cached cinema list *(not in git — runtime data)* |

`.ssh/` (your GitHub deploy key), logs and `feed_state.json` are gitignored —
never commit an SSH private key.

## Quick start

Run the script from the repository checkout directory:

```bash
python3 kino.py            # one run → writes kinoprogramm.xml
python3 kino.py --verbose  # show every movie + showtime count
```

To read/test the feed locally:

```bash
python3 -c "import xml.etree.ElementTree as E; e=E.parse('kinoprogramm.xml');
for i in e.getroot().find('channel').findall('item'): print(i.findtext('title'))"
```

## Serve the feed (own domain)

1. Copy `kinoprogramm.xml` to the document root of your domain
   (`https://example.com/kinoprogramm.xml`).
2. Tell the feed about its public URL so aggregators get the correct self-link:

   ```
   python3 kino.py --self-url https://example.com/kinoprogramm.xml
   ```

3. The `<link>` inside channel points at the kino.de Karlsruhe page (the site
   the feed describes), not at your domain — no change needed.

## Cron (10 / 30 / 60 minutes)

Add a line to your crontab (`crontab -e` or `/etc/cron.d/kino-rss`). Use
absolute paths — cron does not share your working directory or shell env.
Replace `$HOME`/`karlsruhe-showtimes` with the real checkout location on your
server, and `example.com` with your own domain.

**Every 10 minutes:**

```
*/10 * * * *  cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino.py --self-url https://example.com/kinoprogramm.xml >> kino-rss.log 2>&1
```

**Every 30 minutes** (a good default for cinemas):

```
*/30 * * * *  cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino.py --self-url https://example.com/kinoprogramm.xml >> kino-rss.log 2>&1
```

**Every 60 minutes:**

```
0 * * * *  cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino.py --self-url https://example.com/kinoprogramm.xml >> kino-rss.log 2>&1
```

If your web root is the checkout itself, you can point `--output` at the
document root instead of copying each run (or let the cronjob copy the file to
the web root afterwards).

## Options

```
--output FILE                     RSS output file   (default: kinoprogramm.xml)
--state FILE                      state/archive file (default: feed_state.json)
--city-id N                       kino.de city id   (default: 5360 = Karlsruhe)
--cinema-list-refresh-hours H     cinema list refresh (default: 12)
--ttl MINUTES                     RSS <ttl>         (default: 30)
--feed-title "Kinoprogramm Karlsruhe (kino.de)"
--self-url URL                    atom self-link with the feed's public URL
--cinema-de-city-id N             cinema.de city id used for version enrichment
                                  (default: 3519 = Karlsruhe)
--version-enrich-refresh-hours H  how often to re-check cinema.de (default: 12)
--no-version-enrichment           disable the cinema.de version enrichment
--verbose
```

## Language versions (OV / OmU / OmeU)

Each screening is tagged with its language version when one is known; a plain
showtime (no tag) is the German dub. The primary API (`kntkapi`/kino.de) returns
the version for most cinemas (e.g. Schauburg), but for a few — most notably
**Filmpalast am ZKM** — it omits OV/OmU/OmeU showings entirely or leaves them
untagged (the version is only published there as a separate, suffixed film
entry such as "Wie verhext (OF)").

To fix that, the script optionally cross-checks **cinema.de** (kino.de's own
partner; same underlying program, versions spelled out in the film titles) and
re-labels the matching `(cinema, day, time)` showtimes. It's:

* **best-effort & fail-safe** — if cinema.de is unreachable/unchanged, the feed
  silently falls back to the (sparse) primary API data;
* **cached** — per-day results are stored in `feed_state.json` and re-fetched at
  most every `--version-enrich-refresh-hours` (default 12 h), so polling stays
  modest;
* **non-destructive** — it only adds a version it found on cinema.de; it never
  clears a version the primary API did report.

Toggle with `--no-version-enrichment` if you prefer not to query cinema.de.

## How the feed behaves

* One `<item>` per movie; `<guid>` = stable kino.de movie id.
* Each item's description is a **table of its upcoming showtimes** — one row
  per screening with columns **Kino | Datum | Zeit | Version** (no poster,
  synopsis, or ticket links).
* Covers the **full published week**; screenings already started/passed are
  dropped each run (only *upcoming* showtimes are advertised).
* Films that stop being listed (left town, weekday-only program, etc.) are not
  deleted — they are **archived**: kept in the feed with their last known
  data. New arrivals go to the top.
* `<pubDate>` is set once when a movie first appears; descriptions are
  refreshed while the film is running.
* Dates/times are shown in German format (`Di 01.12.` · `19:30`) in
  **Europe/Berlin**. The source API provides timestamps in UTC, which the
  script converts — this matches how kino.de itself displays the program.

## Other cities

Find the city id on the city's kino.de page source
(`view-source:…/kinoprogramm/stadt/<stadt>/` → `data-city-id="5360"`), then:

```bash
python3 kino.py --city-id 12345 --feed-title "Kinoprogramm Berlin (kino.de)"
```

## Fair use & legal note

Please read this — it matters.

* `kntkapi.apps.stroeermb.de/api/…` (the showtime API this script uses) has **no
  robots.txt** and no auth, but it is an *internal/undocumented* endpoint. It
  can change or disappear at any time — treat this as a personal tool, not a
  public service.
* kino.de's `robots.txt` **disallows `/api/`** for generic crawlers. The script
  therefore only contacts kino.de's own `/api/cinema-program/entity` every
  `--cinema-list-refresh-hours` (default: once per 12 h, cached in
  `feed_state.json`), and uses the robots-clean kntkapi endpoints for everything
  else.
* cinema.de (Burda — kino.de's partner, whose program data kino.de itself
  shows) is the version-enrichment source. Its `robots.txt` does **not** disallow
  the `/kino/kinoprogramm` paths, and the script checks it at most once per
  `--version-enrich-refresh-hours` (default 12 h, cached). Disable it with
  `--no-version-enrichment` if you don't need it.
* kino.de expressly reserves the right to its content for commercial text and
  data mining (§ 44 b UrhG). **Use for personal, non-commercial purposes only**
  and keep the polling cadence modest (10–60 min is far below the level that
  could bother anyone — the script makes 1 + ~6 small JSON requests per run).

## Troubleshooting

* **Feed not updated**: the script refuses to overwrite a good feed if the
  first (city) request fails — check `kino-rss.log`.
* **0 movies**: the city id is wrong, or ströer changed the API. Re-check the
  city page source for `data-city-id` and hit
  `https://kntkapi.apps.stroeermb.de/api/city/<id>/` in a browser.
* **Wrong times**: the API returns UTC; the script converts with
  `zoneinfo.ZoneInfo("Europe/Berlin")`. If the upstream changes their time
  convention, adjust `LOCAL_TZ`/`to_local()` in the script.
* **Python version**: uses `zoneinfo` (3.9+) and `datetime.UTC`-style parsing.
  No third-party packages are needed.
