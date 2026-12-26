# BoxMedia

Self-hosted automation that surfaces **currently trending, commercially
successful films** for your home library. It scrapes the Box Office Mojo weekly
chart and matches it against your Radarr library, then gives you a one‑click
review page to add the missing hits at the quality you choose — nothing is ever
sent to Radarr without you. It complements request-based tools (Overseerr and
friends): mainstream box-office hits are surfaced for review, while niche requests
still go through the normal workflow.

Single admin, dark or light UI, runs behind a reverse proxy on a NAS or small
home server. It never downloads anything itself — it tells Radarr what to fetch.

**What it does beyond that:**

- **Follows the source's rhythm.** Mojo posts an estimate and settles it over the
  following days, so the unattended check runs four times a week (Sun · Mon · Wed ·
  Fri) and keeps only what actually changed. A week already recorded is not
  re-saved. A fixed interval is still selectable. Weeks that came and went while
  the container was down are fetched on their own after the next healthy check,
  so a headless install keeps an unbroken history with nobody opening it.
- **Knows the film, not just the title.** When Radarr cannot recognise a chart
  title, BoxMedia reads the IMDb id off Mojo's own release page and matches on
  that. What it still cannot identify says **"Best guess — verify"** and offers a
  one-click fix, which then applies to every week that title charted.
- **Television, on the same terms.** Connect Sonarr and BoxMedia does for series
  what it does for films: what is trending, what you already hold, what airs this
  week. See [Television](#television) — including the short list of things it
  never does.
- **Tells you what you already have.** Connect **Plex or Jellyfin** (read-only)
  and a title already on your media server says so before you add a second copy —
  films and series alike.
- **Several Radarrs, honestly.** Add to whichever instance you choose, see which
  one holds each film, upgrade a copy in place, and watch real download progress
  on every page it appears. If a server stops answering, the last figure stays until it
  answers again; a download only disappears once its server has said so.
- **Thirteen regions.** Domestic plus twelve regional charts, with grosses shown
  in whatever currency the source actually prints — never converted, never mixed. A total or a trend covers one region's chart at a
  time, and regional charts are weekend figures where Domestic is weekly.
- **Encrypted backups** you can verify, restore, or hand to your own 3‑2‑1.

## What it looks like

*All screenshots use fictional sample data — invented titles, an invented person,
addresses from the documentation-only range, and cover art this repo draws rather
than reproduces. Regenerate them with
[`scripts/screenshots.py`](scripts/screenshots.py).*

| | |
|---|---|
| ![Library — films and series in one grid, with All / Movies / TV chips](docs/screenshots/library.png) | ![Calendar — episodes and releases on one week](docs/screenshots/calendar.png) |
| ![Weekly report — the chart matched against your library](docs/screenshots/weekly-report.png) | ![Weekly reports and the month's leaderboard](docs/screenshots/reports.png) |

![Discover — the box office and what is trending on television, matched against what you hold](docs/screenshots/discover.png)

| | |
|---|---|
| ![Settings — a Sonarr connection and what it adds series as](docs/screenshots/settings-sonarr.png) | ![Settings — your own TMDB key and Trakt client ID, masked once saved](docs/screenshots/settings-discovery.png) |

![Media Server — connect Plex or Jellyfin, read-only](docs/screenshots/media-server.png)

## Television

Add a **Sonarr** connection under Settings and three pages start answering for
series what the film half already answers for films. It is the same app, not a
second one bolted on: the same cards, the same two colour registers, the same
"nothing leaves this machine until you press Add".

- **Library** holds both. Films from Radarr and series from Sonarr in one grid,
  with **All / Movies / TV** chips and one search across both. A series card says
  which Sonarr holds it and how much of it is on disk — *Complete — 34 episodes*
  or *Missing 8 episodes* — as a band along the connection chip.
- **Discover** shows what is doing well this week. Films are ranked by what they
  took at the box office; series by how many people are watching them on Trakt
  right now. The page says so, because there is no television box office and
  pretending otherwise would be a made-up ranking. An optional **Upcoming Films**
  shelf, off until you turn it on in Settings, lists what TMDB has scheduled in a
  territory you choose. It asks TMDB only when you press its Refresh, its dates are
  provisional, and it makes no claim about box office.
- **Calendar** is one week, both media. Episodes from Sonarr and release dates
  from Radarr in the same day column, today's column marked, and a fortnight's
  look-ahead underneath where a long episode title has room to be read.

### What it never does

- **No Trakt account.** No sign-in, no OAuth, no device pairing, nothing stored
  on your behalf. Trending is the public global list; your client ID travels as a
  request header, never in a URL where a proxy log would keep it.
- **Read-only, still.** The media-server integration gained series and gained no
  write: it reads, and that is the whole of it.
- **Nothing is sent anywhere until you press Add.** Every one of the three pages
  renders from a local cache. Opening one costs no third-party request — Discover
  fetches only when you press **Refresh**, and the Calendar only when its cache is
  more than fifteen minutes old. If one of your servers does not answer, what it last
  sent stays on the page with a warning naming it and when it was last read, until it
  answers again. The Calendar's "Last fetch" is when it last asked; that warning is how
  old the answer is.
- **No unattended traffic to Trakt or TMDB.** The morning job at **06:00 UTC**
  re-reads *your own* Sonarr and Radarr and nothing else. Discover has no job at
  all, deliberately: its six-hour cache and its Refresh button are enough.

### Your own keys

This product uses TMDB and the TMDB APIs but is not endorsed, certified, or otherwise approved
by TMDB.

Television needs two credentials, and **BoxMedia ships neither** — not in the
code, not in `.env.example`, not in the image. Both are free, take a minute, and
are yours to edit or delete at any time under **Settings → Discovery**:

1. **TMDB API key** — sign up at [themoviedb.org](https://www.themoviedb.org/),
   then Settings → API → request an API key (v3 auth). This provides artwork,
   overviews and the TVDB id Sonarr identifies a series by.
2. **Trakt client ID** — create an application at
   [trakt.tv/oauth/applications](https://trakt.tv/oauth/applications). Only the
   **client ID** is used; the secret is never asked for, because nothing here
   signs in.

Both are encrypted at rest with the same AES‑256‑GCM key as every other stored
credential, masked once saved, and **Test** each one before saving. Without them
the television pages render honestly empty and say which key is missing; the film
half is unaffected either way.

> **The "Requirements & resource use" figures below still describe the film-only
> release.** They are re-measured before this is merged, the same way the current
> ones were — no estimates in the meantime.

## Requirements & resource use

You need Docker with Compose and a reachable Radarr instance. A media server —
**Plex or Jellyfin** — is optional and read-only; connect one and the cards tell
you when a title is already on it. The image is published for **64-bit x86
(amd64) only** — see [Supported platforms](#supported-platforms).

### Image

| | |
|---|---|
| Image | `ghcr.io/aiulian25/boxmedia` |
| On disk after pull | **177 MB** |
| Transferred over the network (compressed layers) | about **40 MB** |
| Base | `gcr.io/distroless/python3-debian13:nonroot` (Python 3.13) |

The bulk is the Python runtime and dependencies (58 MB of site‑packages, plus the
interpreter); the application itself is 1.1 MB and the stylesheet 35 KB.

### Runtime

Measured on a running container with two Radarr connections and 20 stored weeks.
`docker compose` already caps the container at **1.0 CPU / 256 MB**.

| | measured | limit in compose |
|---|---|---|
| Memory, idle | **55–90 MiB** | 256 MiB |
| Memory, peak | **~122 MiB** (at startup) | 256 MiB |
| CPU, idle | **&lt;0.1%** of one core | 1.0 core |
| Startup to serving | **1.6 s** | — |
| Processes | 6 | — |

Memory is dominated by the Python interpreter and imports, not by the workload:
building a backup archive in memory did not move the peak at all. The spread
above is a fresh install versus one holding twenty weeks and a warm poster cache.

Network use is negligible and mostly LAN. Per week: four chart checks on the
default cadence. A check is not one request: it reads Box Office Mojo's week index
and then the newest chart, so two requests when that chart is whole, plus one for
each week it has to step back over (three at most). A check that finds nothing new
writes nothing. Beyond that: a poster or
headshot on first sight of a title, and a Radarr library read at most once a
minute while you browse. A connected media server is read at most once every 15
minutes, and only while someone is looking at a page.

Pages do not wait on any of it. A stale media-server snapshot answers at once and
is refreshed behind the page; posters a page has not shown before are fetched
after it and appear on the next view; and a server that does not answer is given
up on within a second and a half, then left alone for five minutes.

### Disk

`/data` after 20 weekly runs with a chart depth of 10 and two Radarr connections:

| area | size | grows by |
|---|---|---|
| `config/` | < 1 MB | fixed — a few small YAML/JSON files |
| `history/` | 0.3 MB | ~15 KB per weekly report, capped by your retention setting |
| `logs/` | 20 KB | audit trail plus any saved scrape snapshots |
| `cache/` | 13.4 MB | ~36 KB per poster/headshot, only for titles you have seen |
| `backups/` | 75 MB | one archive ≈ everything above (25 MB here) × how many you keep |

Backups dominate long‑term disk, and their retention setting bounds them. Reports
prune themselves to your retained count at the end of every run, so `history/`
plateaus on its own. A connected media server adds one more cache file — the
library snapshot, a few hundred KB for a large library, refreshed rather than
accumulated.

The poster cache is the one area with no automatic ceiling. Individual downloads
are capped at 5 MB, but the directory grows with every distinct title and cast
headshot you look at, and is only reclaimed when you press **Prune posters** under
Settings → Maintenance, which drops everything no retained report still shows. At
~14 KB a file that is slow growth, not a risk — but it is the number to watch on a
small disk, and it is why backups are worth their size: they carry the cache, so a
restore does not re-fetch hundreds of images.

### Recommended machine

| | CPU | RAM | Disk |
|---|---|---|---|
| Minimum | 1 core | 512 MB | 1 GB |
| Comfortable | 1–2 cores | 1 GB | 5 GB |

"Comfortable" leaves room for the OS, Docker itself, and a year of backups
without pruning. The app idles at well under 1% of one core, so it sits happily
on a box already running Radarr and a media server rather than needing its own.

### Supported platforms

| Platform | Covers |
|---|---|
| `linux/amd64` | PCs, mini‑PCs, servers, most NAS units (Synology/QNAP x86) |

That is the only platform published: releases after 1.6.1 have no image for any
other processor type, so the newest image such a machine can pull is 1.6.1.
Needs Docker Engine 20.10+ (any currently supported version) with Compose v2.

## Quick start (Docker Compose)

Grab [`docker-compose.yml`](docker-compose.yml) and [`.env.example`](.env.example)
into an empty folder, then:

```bash
# 1. Create your .env from the template and set BM_SESSION_SECRET.
cp .env.example .env
#    Generate a session secret:
docker run --rm --entrypoint /usr/bin/python3 ghcr.io/aiulian25/boxmedia:1.6.1 \
  -c "import secrets; print(secrets.token_urlsafe(48))"
#    Paste it into BM_SESSION_SECRET in .env.

# 2. Bring it up (pulls ghcr.io/aiulian25/boxmedia — no build step, ever).
docker compose up -d
```

The first `up` runs a one-shot `init` container that creates `./data` and
`./secrets`, hands them to the app's user, and generates your encryption key.
**Back that key up** — `./secrets/boxmedia.key` decrypts your stored Radarr API
keys and every backup archive, and nothing can recover them without it. See
[The encryption key](#the-encryption-key--read-this).

To keep the data somewhere else, set `BM_DATA_PATH` and `BM_SECRETS_PATH` in
`.env` — both services read them. Editing the volume lines in the compose file
instead means editing them twice, and `init` preparing one directory while the
app mounts another fails exactly like an unprepared install.

**Upgrading from 1.0.0 or 1.0.1?** Take the new `docker-compose.yml` rather than
amending your old one — the `init` service is what makes the rest of this work.
Your `.env`, data and key are unaffected.

Then point a reverse proxy (nginx/Traefik/Caddy/Pangolin/Cloudflare) at
`127.0.0.1:${BM_HOST_PORT}` (default `58546`) and terminate TLS there.

Leave `BM_FORWARDED_ALLOW_IPS` commented out while the port stays on loopback: the
compose file then trusts `X-Forwarded-For` from Docker's bridge range (`172.16.0.0/12`),
where your proxy's connection arrives from, which is what makes login lockout and the
audit log record real client addresses instead of the proxy's. Set it to your proxy's
address only if the proxy sits on a Docker network outside that range, or if you change
the bind to `0.0.0.0`. Never set it to `*`: uvicorn then believes the leftmost address in
the header, which the client writes itself — a fresh rate-limit bucket per guess.

If BoxMedia shares a Docker network with other containers (a common proxy network, say),
set `BM_FORWARDED_ALLOW_IPS` to the proxy's own address instead of a whole range. Every
container inside a trusted range can write `X-Forwarded-For`, so one that is compromised
could give itself a fresh lockout bucket per guess and a false address in the audit log.

## First run

1. Read the one-time admin password from the logs:
   ```bash
   docker compose logs boxmedia | grep -A2 "temporary password"
   ```
2. Log in as `admin` and set a new password (required before anything else).
3. You'll land on **Settings** — add your Radarr connection (address + API key),
   press **Test Connection** to check it before saving, then choose what that
   connection adds as (a quality profile and a root folder). Add as many Radarrs
   as you run; one is the **primary** the weekly check reads.
4. Optionally add a **Sonarr** connection the same way, and your own **TMDB key**
   and **Trakt client ID** under Discovery — that is what turns on Library's TV
   chip, Discover and the Calendar. See [Television](#television).
5. Optionally connect a **media server** under Media Server — pick Plex or
   Jellyfin, paste the address and its token/API key, and Test it. BoxMedia only
   ever reads it.
6. The weekly check runs on its own to build a review report; hit **Run current
   week** to build one immediately. Titles are added to Radarr — or series to
   Sonarr — only when you click **Add**.

Settings has one **Save Changes** bar for the whole page — edit any cards, then
save them together (or discard).

Configuration lives entirely in [`.env.example`](.env.example) (app-level
secrets/infra). Radarr, Sonarr, media-server and discovery credentials are all
managed in the UI and encrypted at rest — they never go in `.env`.

## Backups & disaster recovery

A backup is a **complete, encrypted snapshot of BoxMedia's state**: the admin
account, settings, encrypted Radarr, Sonarr and discovery credentials, filters,
the full weekly report/chart history, audit logs, and the poster cache. A restore is
indistinguishable from the app never having been lost — you log in with your
previous password and find every report and setting exactly as before.

Media files are **never** in a backup. BoxMedia doesn't store them; your movie
library belongs to Radarr and its own storage. A typical archive is a few MB —
the poster cache is the part that grows. Backups stream to disk, so their size is
limited by your disk and not by the container's memory.

**Verify** runs every check a restore runs, without changing anything. It decrypts the
archive, checks its manifest, file list and checksums, then loads the account, settings,
connections, corrections and every weekly report the way the app would, so a backup of an
account nobody could log in to fails here rather than after a restore. It does not contact
your servers or test saved credentials, and a saved credential the key cannot read is not
treated as a failure. Caches and logs are not validated, because the app rebuilds or
tolerates them. An archive is refused above 20,000 files, 64 MiB for one file, 1 MiB for
one settings file or report, or 2 GiB unpacked. A restore needs free disk space for about
twice the archive's size, and an older BoxMedia cannot read an archive this version writes.

Create, download, restore, or import backups under **Settings → Backups**, or let
one happen automatically before every restore (a safety net). Archives live in
`/data/backups/` as `boxmedia-<timestamp>-<id>.backup`; BoxMedia keeps the newest
10 and prunes the rest.

### 3‑2‑1 without extra software

The archives are AES‑256‑GCM encrypted, so they are safe to copy anywhere. Because
`/data/backups` sits on your host volume, whatever off-box sync you already run
picks them up for free — no cloud-upload feature to configure.

- **3 copies:** the live app data, the local backups in `/data/backups`, and one
  off-box copy.
- **2 media:** the NAS/Pi disk plus wherever you sync to.
- **1 offsite:** the synced copy.

**Syncthing** — share the `data/backups` folder to another machine or your VPS.

**rsync (cron)** — mirror the encrypted archives nightly:

```bash
# On the host, e.g. /etc/cron.daily/boxmedia-backup-sync
rsync -a --delete /srv/boxmedia/data/backups/ backup-host:/backups/boxmedia/
```

Because the archives are encrypted, the destination does not need to be trusted
storage.

### The encryption key — read this

Backups are encrypted with the key at `BM_ENCRYPTION_KEY_FILE`, which lives
**outside** `/data` by design — so a backup of the data directory can never
contain the key that decrypts it. The consequence:

- **To restore on a new machine you need BOTH the backup archive AND the key.**
- If you lose the key, your backups are unrecoverable. There is no recovery path.

So your 3‑2‑1 must include the key too — but stored **separately from the
archives**, or the whole point of keeping the key out of the backup is defeated:

- Keep the key in a password manager / secrets vault, **not** in the same folder
  or sync target as `/data/backups`.
- Back it up once when you create it; it rarely changes, so a single secure copy
  is enough.

### Rotating the encryption key

If the key is ever exposed, rotate it. This re-encrypts **every** credential the key
protects under the new one — the Radarr and Sonarr API keys, the media-server
token/API key, and your TMDB key and Trakt client ID. **Stop BoxMedia first:** a running
instance holds the old key in memory and would write old-key ciphertext back over the
rotated files.

```bash
# 1. Stop the app.
docker compose down

# 2. Generate a new key next to the old one, then rotate the stored connections.
docker run --rm -v "$PWD/secrets:/secrets" --entrypoint /usr/bin/python3 \
  ghcr.io/aiulian25/boxmedia:1.6.1 -m app.core.crypto genkey /secrets/boxmedia-new.key
docker run --rm -v "$PWD/secrets:/secrets" -v "$PWD/data:/data" \
  --entrypoint /usr/bin/python3 ghcr.io/aiulian25/boxmedia:1.6.1 \
  -m app.core.crypto rotate /secrets/boxmedia.key /secrets/boxmedia-new.key /data

# 3. Point BM_ENCRYPTION_KEY_FILE (or the compose mount) at the new key, then start.
docker compose up -d
```

The `init` service hands `secrets/` to the app's uid (65532), which is what lets step 2
create the new key there; that needs one earlier start with this version's compose file.

If a credential opens with neither key, nothing is written. If the rotation is interrupted
after that (a full disk, a crash, a power cut), some credentials may be under each key.
Keep both key files and **run the same `rotate` command again**: it finishes from where it
stopped, and needs nothing re-entered. To go back to the old key instead, run it with the
two keys swapped. Do not start BoxMedia in between: the credentials still under the other
key would read as unavailable until you finish.

**Keep the old key until every backup made with it is deleted** —
existing `.backup` archives can only be decrypted with the key they were created under.
Afterwards, verify with Settings → **Test Connection**.

If the app is ever pointed at the wrong key file, it says so rather than failing: the
connection cards read **Unreachable**, the Test buttons say the saved credential can't be
read, and the pages still render. Restore the key file (or finish the rotation) and they
come back on the next load.

### Restoring

- **From a stored backup:** Settings → Backups → **Restore** on the row.
- **From a file** (moving to a new host, or from your off-box copy): Settings →
  Backups → **Import a backup file**. The new host must have the **same encryption
  key** in place first. Corrupt, tampered, or wrong-key files are rejected safely;
  a validation failure never touches your live data.

A restore replaces everything or nothing. BoxMedia validates the archive, briefly answers
other requests with "restoring", stops any backfill, and waits up to 45 seconds for work
already running; if that does not finish, nothing changes and you can try again. It then
takes a safety backup and swaps the data in. **Afterwards everybody is signed out**, and you
sign in with the password from the backup.

If the swap fails, the previous data is put back. If the container dies part-way, the next
start does the same before anything else. If putting it back fails too (a full or read-only
disk), BoxMedia refuses to serve and says so, rather than running on half-restored data: fix
the disk and restart, which retries. To recover by hand with BoxMedia stopped, rename each
`/data/.<name>.retired-*` back to `<name>`, replacing what is there, then delete
`/data/.restore-journal.json`.

## Security posture

- Argon2id password hashing; forced first-run password change; login
  rate-limiting with lockout.
- Radarr API keys and the media-server token/API key AES‑256‑GCM encrypted at
  rest; backups encrypted with the key stored apart from the data.
- Strict CSP (`default-src 'self'`, no inline scripts/styles), HSTS behind TLS,
  same-origin enforcement + SameSite=Strict cookies, structured audit logging.
- Distroless runtime image: non-root (UID 65532), read-only root filesystem, all
  capabilities dropped, `no-new-privileges`, no shell or package manager, base
  images pinned by digest, dependencies hash-pinned.
- TLS certificate validation on all outbound calls; point `BM_TLS_CA_FILE` at a
  CA bundle for a self-signed home Radarr, Sonarr or media server rather than
  disabling verification. That escape hatch is for **your own servers** — the
  public endpoints below are always verified, against the CA bundle pinned in the
  image, and neither `BM_TLS_CA_FILE` nor `BM_OUTBOUND_TLS_VERIFY` can change that.
  (If your network intercepts TLS wholesale, set the container's `SSL_CERT_FILE` to
  a bundle holding both your CA **and** the public roots; that keeps verification
  on rather than turning it off for a public API carrying your TMDB key. That bundle
  is then yours to keep current: BoxMedia updates no longer reach it.)
- **Every host BoxMedia can contact**, and nothing else: `boxofficemojo.com`
  (the weekly chart), `api.themoviedb.org` and `image.tmdb.org` (artwork and
  metadata, only once you add a TMDB key), `api.trakt.tv` (trending series, only
  once you add a client ID), plus the Radarr, Sonarr and media-server addresses
  you configure yourself.
- **The one rule deviation, stated rather than buried.** A TMDB v3 key travels as
  a query parameter because that is TMDB's API contract, not a choice. Request
  URLs are never logged, and every error message or captured failure that could
  carry one is redacted before it is stored — with a test that drives real
  failures and then greps the entire data directory for both key shapes.
- The media server integration is **read-only**: GET endpoints and no others, and
  its credential travels as a header, never in a URL where proxy logs would keep
  it. The same is true of the Trakt client ID.

## If the container was down, or a fetch failed

Weeks that were missed while BoxMedia was off are fetched on their own after the next healthy
check, up to twelve at a time and at least fifteen seconds apart. A week that **failed** is
retried the same way, with growing gaps that survive a restart. If Radarr or the network was
down, it gets eight attempts, spread further apart each time. If Box Office Mojo has no chart for that
week, or a malformed one, it gets three and then stops, and the Weekly page says which weeks
those are; **Re-run** on the week's card always tries again. A week Mojo has not published yet
is not a failure and costs no attempt. BoxMedia never invents an empty chart for a week.

## What "Last check" means

**Last check** on the Weekly page is when the schedule last went to Box Office Mojo, with what
it came to beside it: *chart updated*, *no changes* or *failed*. Most checks of a settled week
find no changes and write nothing, and that still counts as a check. A manual fetch is not a
scheduled check and does not move this. After a restart the schedule resumes from this time.

## How series are identified

Sonarr identifies a series by its TVDB id, so only that id says a show is **In Sonarr**. Two
known ids that differ are two shows, however alike their names, and the show you were looking
at can still be added. Where one side has no id, a series of the same name and year reads
**Best guess — verify**, names the Sonarr it is on, and leaves Add available. With several
Sonarr connections, a show already on one by id is not added to another.

## How films are identified

A chart gives a title, and a title is not a film: two films called *Nosferatu* can chart
years apart. When Radarr returns exactly one film with that title, that is the match. When it
returns several, or none, or a different film from the one Box Office Mojo's own release
page names, BoxMedia asks that page for the film's IMDb id and uses the film carrying it.
If that does not settle it, the card says **Best guess — verify**, even when the film it
picked is one you own, because that ownership may be its namesake's.

**Wrong match?** applies to that release's other weeks and to its future weeks, and the page
lists them first. A different release with the same title is left alone. Weeks stored before
this was recorded have no source, so they are listed separately and you can leave them out.
Corrections made by earlier versions stay in force for their title, unless the source shows
a row is a different film.

## When a chart looks wrong

A weekly chart is only stored if it is whole: every title within your chosen depth has a
gross, ranks run from 1 with no gaps, and a week already stored has not come back shorter.
Where Box Office Mojo itself prints a dash for a film's weeks, the card simply omits them. A page that fails this is recorded as a **failed** fetch, its HTML is
kept for Settings → Maintenance, and **the week you already had stays as it was**. A gross
of zero is a figure; a missing one is a failure, never a zero.

## Running more than one

BoxMedia runs as **exactly one process per data directory**. Its files, sessions and
scheduler assume a single owner, so do not add uvicorn workers or replicas. A second process
pointed at the same directory stops at startup and says so rather than overwriting the
first. (With extra uvicorn workers, one serves and the rest fail and restart repeatedly, so
the log fills with that message.) On a filesystem without file locking (some network mounts) that check cannot run, so
the rule is yours to keep.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest                 # unit + integration tests
.venv/bin/ruff check app tests   # lint
# tests/e2e runs the real app.js and stylesheet in headless Chrome, and skips without Chrome
# or the Tailwind binary. On its own: pytest --noconftest tests/e2e/test_settings_ui.py
# Recompile CSS after editing templates (Tailwind tree-shakes unused classes):
./tools/tailwindcss -c tailwind.config.js -i styles/tailwind.css -o app/static/css/app.css --minify
.venv/bin/uvicorn --factory app.main:create_app   # run locally
```

Pre-deploy gate: [`scripts/check.sh`](scripts/check.sh) runs ruff, pytest,
`pip-audit`, and a Trivy image scan.

To run a local image beside a production install, use the dev stack. It has its own
configuration, data, encryption key and port (`58547`), and reads nothing from `.env`:

```bash
cp .env.dev.example .env.dev     # then set BM_SESSION_SECRET
docker compose -f docker-compose.dev.yml --env-file .env.dev up -d --build
```

**Upgrading a dev install that used `.env`, `./data` and `./secrets`:** nothing is moved
for you, and `up` stops until `.env.dev` exists. To keep that install, stop it, copy its
`.env` to `.env.dev`, and add `BM_DEV_DATA_PATH=./data` and `BM_DEV_SECRETS_PATH=./secrets`.
Only do this if those directories are not also in use by a production stack: two
running copies on one data directory overwrite each other's files.

## License

[MIT](LICENSE) — © 2026 aiulian25.
