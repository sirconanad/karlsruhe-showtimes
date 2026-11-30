# karlsruhe-showtimes — Kinoprogramm-Feed für Karlsruhe (kino.de)

Pulled kino.de's Karlsruhe cinema program into an RSS 2.0 feed, updated
automatically from a cronjob. **One RSS item per film** that is currently
screened in Karlsruhe, with all upcoming showtimes (day/time/cinema/version),
genre, FSK, duration, poster and a direct ticket link.

The generated feed lives at your own domain, e.g.:

```
https://example.com/kinoprogramm.xml
```

## Files

| File | Purpose |
|---|---|
| `kino_de_karlsruhe.py` | The crawler / feed builder (pure Python 3.9+, **no pip deps**) |
| `kinoprogramm.xml` | The generated RSS feed (served at your domain, e.g. `example.com`) |
| `feed_state.json` | Persisted state: archive of items + cached cinema list *(not in git — runtime data)* |

`.ssh/` (your GitHub deploy key), logs and `feed_state.json` are gitignored —
never commit an SSH private key.

## Quick start

Run the script from the repository checkout directory:

```bash
python3 kino_de_karlsruhe.py            # one run → writes kinoprogramm.xml
python3 kino_de_karlsruhe.py --verbose  # show every movie + showtime count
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
   python3 kino_de_karlsruhe.py --self-url https://example.com/kinoprogramm.xml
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
*/10 * * * *  cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino_de_karlsruhe.py --self-url https://example.com/kinoprogramm.xml >> kino-rss.log 2>&1
```

**Every 30 minutes** (a good default for cinemas):

```
*/30 * * * *  cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino_de_karlsruhe.py --self-url https://example.com/kinoprogramm.xml >> kino-rss.log 2>&1
```

**Every 60 minutes:**

```
0 * * * *  cd $HOME/karlsruhe-showtimes && /usr/bin/python3 kino_de_karlsruhe.py --self-url https://example.com/kinoprogramm.xml >> kino-rss.log 2>&1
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
--verbose
```

## How the feed behaves

* One `<item>` per movie; `<guid>` = stable kino.de movie id.
* Covers the **full published week**; screenings already started/passed are
  dropped each run (only *upcoming* showtimes are advertised).
* Films that stop being listed (left town, weekday-only program, etc.) are not
  deleted — they are **archived**: kept in the feed with their last known
  data. New arrivals go to the top.
* `<pubDate>` is set once when a movie first appears; descriptions are
  refreshed while the film is running.
* Times are shown in German format (`Fr 04.12. · 20:00 · Schauburg`) in
  **Europe/Berlin**. The source API provides timestamps in UTC, which the
  script converts — this matches how kino.de itself displays the program.

## Other cities

Find the city id on the city's kino.de page source
(`view-source:…/kinoprogramm/stadt/<stadt>/` → `data-city-id="5360"`), then:

```bash
python3 kino_de_karlsruhe.py --city-id 12345 --feed-title "Kinoprogramm Berlin (kino.de)"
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
