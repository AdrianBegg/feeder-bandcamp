# Bandcamp Feeder

Bandcamp Feeder is a self-hosted, single-user Bandcamp discovery service. It watches
your Bandcamp collection, wishlist, and followed artists, turns changes into
append-only JSON event feeds, builds a recommendation mixtape, and exposes it
through a native REST API and an OpenSubsonic facade.

- **Append-only feeds** for artist updates, releases, pre-orders, performances,
  and mixtape suggestions.
- **Deterministic discovery** with catalog deep-dives, followed-only artists,
  and fan-overlap collaborative filtering.
- **OpenSubsonic facade** so existing clients can play the mixtape, wishlist,
  follow, and evict artists by rating them down.
- **Embedded management console** with no build step.
- **Container-first deployment**: rootless Podman/Docker, UID 1000, one `/data`
  volume, SQLite in WAL mode.
- **Guided installer** with preflight, cached non-secret answers, redacted logs,
  and post-install verification.

See `INITAL-INTENT.md` for the specification and `PLAN.md` for the implementation
plan.

## Requirements

- Podman **or** Docker for the default container install.
- For local/development installs: Linux, Python 3.14+, and
  [`uv`](https://docs.astral.sh/uv/).
- A Bandcamp account if you want real data. The offline demo dataset needs no
  account and no network access.

## Architecture and flows

### System architecture

```mermaid
flowchart LR
    subgraph Host["Host (rootless Podman or Docker)"]
        Installer["./install.sh"]
        Volume[("/data<br/>config.toml<br/>feeder.db<br/>bandcamp-feeder.log")]
        Client["Browser / OpenSubsonic client"]
    end

    subgraph Runtime["Bandcamp Feeder container (UID 1000)"]
        API["FastAPI<br/>/api/v1 · /rest · console"]
        Scheduler["Scheduler"]
        Service["FeederService"]
        DB[("SQLite WAL")]
        Gateway["Upstream gateways<br/>requests + httpx"]
        Log["Rotating log handler"]
    end

    Installer -->|builds and starts| API
    Client -->|HTTP :8000| API
    API --> Service
    Scheduler --> Service
    Service --> DB
    Service --> Gateway
    API --> Log
    Service --> Log
    Gateway -->|HTTPS, IPv4-only container network| Bandcamp["Bandcamp mobile/fan API"]
    Gateway --> Songkick["Songkick JSON search API"]
    Volume --- DB
    Volume --- Log
```

### Sync pipeline

`POST /api/v1/sync/{job}` and the scheduler use the same service methods and
per-job locks. `all` runs the jobs in the order shown.

```mermaid
flowchart TD
    Trigger["Manual POST /api/v1/sync/{job}<br/>or scheduler timer"] --> Job{"Which job?"}
    Job -->|library| Lists["Fetch collection, wishlist, following"]
    Job -->|fan_feed| Fan["Fetch fan-feed stories"]
    Job -->|preorders| Pre["Scan preordered tracks"]
    Job -->|songkick| Gigs["Resolve Songkick URLs and fetch events"]
    Job -->|mixtape| Mixtape["Generate mixtape"]
    Job -->|all| All["Run library, fan_feed,<br/>preorders, songkick, mixtape"]

    Lists --> PerItem["For each collection/wishlist item"]
    PerItem --> Details["GET tralbum_details"]
    Details --> Owner["Read nested band:<br/>band_id + name"]
    Owner --> Credit{"tralbum_artist differs<br/>from page owner?"}
    Credit -->|no| Store["Upsert album, tracks, artist"]
    Credit -->|yes| Resolve["Resolve performer name once<br/>(label or featured credit)"]
    Resolve --> Store
    Store --> State["Set collected/wishlisted<br/>and preorder flag"]
    State --> Stale["Remove stale library states"]
    Stale --> Seed["Refresh seed artists"]
    Seed --> Discog["Scan artist discography"]
    Discog --> Events["Append feed events"]

    Fan --> Events
    Pre --> Events
    Gigs --> Events
    All --> Events
    Events --> Mixtape
    Mixtape --> MixEvents["Append mixtape.track_suggested"]
```

### Scheduler and manual sync

```mermaid
sequenceDiagram
    participant UI as Console
    participant API as Native API
    participant S as Scheduler
    participant Service as FeederService
    participant Up as Bandcamp / Songkick
    participant DB as SQLite

    UI->>API: POST /api/v1/sync/library
    API->>S: run_job("library")
    S->>Service: sync_library()
    Service->>Up: collection, wishlist, following
    loop each release
        Service->>Up: tralbum_details
        Up-->>Service: JSON
        Service->>DB: upsert entity + library state
    end
    Service-->>S: result
    S-->>API: result
    API-->>UI: 200 or 4xx/5xx detail
    Note over S,Service: Scheduled runs use the same lock and code path
```

### Feed event lifecycle

```mermaid
flowchart LR
    Artist["Artist profile changed"] --> EventArtist["artist.updated"]
    Release["New release or fan-feed story"] --> EventRelease["music.released"]
    Preorder["Preorder gains a stream"] --> EventPre["music.preorder_updated"]
    Tour["Songkick event matches city/country"] --> EventTour["performance.announced"]
    Rank["Mixtape candidate passes filters"] --> EventMix["mixtape.track_suggested"]

    EventArtist --> DB[("feed_events<br/>append-only")]
    EventRelease --> DB
    EventPre --> DB
    EventTour --> DB
    EventMix --> DB

    DB --> REST["GET /api/v1/feeds/{name}?after_seq"]
    DB --> Playlist["OpenSubsonic playlist projection"]
```

Events are never updated or deleted. Deduplication uses entity/event checks,
the artist SHA-256 hash, and the mixtape cooldown window. Generated events
include a `payload.source` value where applicable: `collected`, `wishlisted`,
`following`, `seed_artists`, `discography`, `fan_feed`, `preorders`,
`songkick`, or `mixtape`. The console shows the source in each event header.

### Identity resolution

```mermaid
flowchart TD
    Album["tralbum_details response"] --> Band["Nested band object"]
    Band --> Owner["Page owner band_id + name"]
    Album --> Credit["tralbum_artist credit"]
    Credit --> Same{"credit equals owner?"}
    Same -->|yes| Compilation{"Various Artists or more than 3 performers?"}
    Compilation -->|yes| Exclude["Exclude from seed artists"]
    Compilation -->|no| UseOwner["Use owner band_id<br/>no name search"]
    Same -->|no| Lookup["Search by name once<br/>(label/featured credit)"]
    Lookup --> Found{"match?"}
    Found -->|yes| UsePerformer["Use performer band_id"]
    Found -->|no| Fallback["Keep owner + unresolved credit"]
```

For ordinary releases the page owner is the performer, so `band_id` is used
directly. Track-level `band_id` is also the page owner, not a separate
performer ID; label and featured credits therefore still need one name lookup.

### OpenSubsonic playback and writes

```mermaid
sequenceDiagram
    participant C as OpenSubsonic client
    participant R as /rest facade
    participant DB as SQLite
    participant BC as Bandcamp

    C->>R: getPlaylist(id=mixtape-feed)
    R->>DB: recent mixtape.track_suggested events
    R->>DB: live blocklist
    R-->>C: playlist filtered by blocklist
    C->>R: stream(id=bc_track_...)
    R->>DB: track metadata + block check
    alt proxy_audio=true
        R->>BC: fetch audio with range
        BC-->>R: audio bytes
        R-->>C: 206/200 audio
    else proxy_audio=false
        R-->>C: 302 Bandcamp CDN URL
    end
    C->>R: star(artistId, albumId, or id)
    R->>BC: follow_band or wishlist_item
    R->>DB: update library state
    C->>R: setRating(id, rating=1)
    R->>DB: block artist
    Note over R,DB: Playlist projection evicts blocked artists immediately
```

### Logs and controls

```mermaid
sequenceDiagram
    participant UI as Console
    participant API as Ops API
    participant App as Bandcamp Feeder process
    participant Log as /data/bandcamp-feeder.log

    App->>Log: redacted rotating records
    loop every 2s while Logs tab is active
        UI->>API: GET /api/v1/logs?after=cursor
        API->>Log: read new lines
        API-->>UI: lines + next cursor
    end
    UI->>API: POST /control/scheduler/restart
    API->>App: stop and restart scheduler loops
    UI->>API: POST /control/restart
    API->>App: re-exec python -m feeder
    UI->>API: GET /healthz until online
```

The restart endpoint returns `501` if Bandcamp Feeder was not started with
`python -m feeder` (the container and installer use that entry point).

## Guided installer

```bash
./install.sh
```

The installer is interactive on a terminal and safe to re-run. It:

1. Shows a banner and numbered stages.
2. Runs a preflight (runtime/Python, `curl`, disk space, port availability).
3. Asks for the mode, data directory, bind address, port, tour-matching
   locations, Subsonic username, and secrets.
4. Caches non-secret answers in
   `${XDG_CONFIG_HOME:-~/.config}/bandcamp-feeder/installer.env` (mode 600).
5. Writes `config.toml` atomically with mode 600, backing up any previous file.
6. Builds and starts the container (default), or sets up a local `uv` environment
   with a systemd user service or background process.
7. Verifies `/healthz`, the console, and an OpenSubsonic `ping`.
8. Prints a summary with the URLs and the Subsonic credentials. Secrets are
   redacted from `logs/install-*.log`; the generated password is written only to
   the terminal (or left in the mode-600 config when no terminal is attached).

**Mode selection:** container is the default when `podman` or `docker` is
available. `uv` is only installed/used in local mode; container mode needs no
Python or `uv` on the host. The Dockerfile uses `uv` inside its builder stage.

Common non-interactive invocations:

```bash
# Container (default when a runtime exists)
./install.sh --container --fake-upstream \
  --data-dir "$HOME/feeder-data" --port 8000 \
  --city Berlin --country Germany \
  --subsonic-password 'choose-a-password'

# Local development install with a systemd user service
./install.sh --local --systemd --fake-upstream --data-dir "$PWD/data"

# Re-ask every non-secret question
./install.sh --reconfigure
```

Run `./install.sh --help` for all flags. Secrets may also be supplied through
`BANDCAMP_IDENTITY_TOKEN` and `SUBSONIC_PASSWORD`. Existing values in the
generated config are reused on re-runs, so the installer does not ask for them
again unless you pass a flag or environment variable.

### What the installer creates

| Path | Purpose |
| --- | --- |
| `$DATA_DIR/config.toml` | Validated configuration (mode 600). |
| `$DATA_DIR/feeder.db` | SQLite database (WAL mode). |
| `$DATA_DIR/bandcamp-feeder.env` | `FEEDER_CONFIG` for launchers (mode 600). |
| `$DATA_DIR/run-bandcamp-feeder.sh` | Local-mode launcher. |
| `$DATA_DIR/bandcamp-feeder.log` | Rotating service log shown in the console (mode 600). |
| `$DATA_DIR/bandcamp-feeder.out` / `.pid` | Local background process stdout and PID. |
| `~/.config/systemd/user/bandcamp-feeder.service` | Local systemd user unit (optional). |
| `logs/install-*.log` | Redacted installer transcript. |

In container mode the data directory is mounted at `/data`; the config always
uses `/data/feeder.db` and the app listens on container port 8000, while
`--port` controls the published host port.

The SQLite filename (`feeder.db`), Python package (`feeder`), command
`python -m feeder`, and `FEEDER_*` environment variables are retained as
compatibility identifiers. The public project name, image, container, service,
console, and documentation use **Bandcamp Feeder** / `bandcamp-feeder`.

## Container usage without the installer

```bash
podman build -t bandcamp-feeder:local .
mkdir -p data
cp config.example.toml data/config.toml   # edit it
podman run -d --name bandcamp-feeder \
  --restart unless-stopped \
  --security-opt no-new-privileges \
  -p 8000:8000 \
  -v "$PWD/data:/data:Z" \
  --userns=keep-id \
  --network pasta:--ipv4-only \
  bandcamp-feeder:local
```

With Docker, replace `--userns=keep-id` with `--user "$(id -u):$(id -g)"`
and omit `--network pasta:--ipv4-only`. The image runs as UID/GID 1000 and
declares `/data` as its only volume. The pasta flag keeps rootless Podman off
Bandcamp's challenged IPv6 edge; published ports and `localhost` still work.
Bandcamp Feeder binds both IPv4 and IPv6 when `server.host` is `0.0.0.0`, so
`localhost` works whether the client resolves it to `127.0.0.1` or `::1`.

`compose.yaml` is provided for Compose-compatible runtimes:

```bash
docker compose up -d --build
# or: podman-compose up -d --build
```

Put secrets in the environment instead of the config when possible:

```yaml
environment:
  BANDCAMP_IDENTITY_TOKEN: "..."
  SUBSONIC_PASSWORD: "..."
```

## Manual local development

```bash
uv sync --extra dev
cp config.example.toml data/config.toml
# edit data/config.toml: set database.path and, optionally, secrets
FEEDER_CONFIG=data/config.toml uv run uvicorn feeder.main:app --reload
```

Open <http://localhost:8000> for the console and
<http://localhost:8000/docs> for the generated API reference.

The distribution installs a `bandcamp-feeder` console script; `feeder` remains
as a compatibility alias. Container and compatibility commands use
`python -m feeder`.

For a fully offline demo:

```bash
FEEDER_FAKE_UPSTREAM=1 FEEDER_CONFIG=data/config.toml \
  uv run uvicorn feeder.main:app
```

Then choose **Sync → Everything** in the console. The demo dataset includes
three artists, releases, a pre-order, Songkick events, and fan-overlap data.

## Configuration

The canonical example is `config.example.toml`. Every key is validated by
Pydantic; invalid tiers, intervals, weights, or unknown keys fail fast.
Saving a new `bandcamp.identity_token` applies immediately. Changes to
`fake_upstream` or `database.path` take effect after a restart (use the Control
tab).

### Core

| Key | Default | Notes |
| --- | --- | --- |
| `server.host` | `0.0.0.0` | Bind address. |
| `server.port` | `8000` | Inside the container this must stay `8000`. |
| `server.base_url` | `http://localhost:8000` | Advertised public URL (informational). |
| `database.path` | `/data/feeder.db` | Use `/data/feeder.db` in containers. |
| `fake_upstream` | `false` | Use the deterministic demo dataset. |

### Bandcamp

| Key | Default | Notes |
| --- | --- | --- |
| `bandcamp.identity_token` | `""` | Value of the `identity` cookie from a logged-in Bandcamp session. |
| `bandcamp.user_agent` | `BandcampFeeder/0.1 (...)` | Sent to Bandcamp and Songkick. |
| `bandcamp.proxy_audio` | `false` | `false` redirects `stream.view` to the CDN; `true` proxies bytes. |
| `bandcamp.streaming_url_ttl_seconds` | `3600` | Refresh cached stream URLs after this age. |

### Subsonic

| Key | Default |
| --- | --- |
| `subsonic.username` | `feeder` |
| `subsonic.password` | `change-me` |

### Sync schedule

| Key | Default |
| --- | --- |
| `sync.scheduler_enabled` | `true` |
| `sync.run_on_startup` | `false` |
| `sync.fan_feed_interval` | `3600` (60 min) |
| `sync.library_interval` | `86400` (24 h) |
| `sync.preorder_interval` | `21600` (6 h) |
| `sync.songkick_interval` | `86400` (24 h) |
| `sync.songkick_jitter` | `0.1` (0–1) |

### Mixtape

| Key | Default | Notes |
| --- | --- | --- |
| `mixtape.batch_size` | `25` | Tracks appended per generation. |
| `mixtape.cooldown_days` | `90` | Hard exclusion window. |
| `mixtape.recent_albums` | `20` | Collected albums inspected for fan overlap. |
| `mixtape.min_shared_albums` | `2` | Minimum shared albums for a fan. |
| `mixtape.fan_overlap_boost` | `0.25` | Additive score boost per shared item. |
| `mixtape.catalog_candidate_limit` | `200` | Releases inspected per artist. Lower this for large libraries; the catalog deep-dive makes one release-detail call per candidate. |

### Rate limiting

| Key | Default |
| --- | --- |
| `rate_limit.bandcamp_rps` | `2.0` |
| `rate_limit.bandcamp_burst` | `3` |
| `rate_limit.songkick_rps` | `2.0` |
| `rate_limit.songkick_burst` | `3` |
| `rate_limit.backoff_base` | `5.0` |
| `rate_limit.backoff_factor` | `2.0` |
| `rate_limit.backoff_max` | `300.0` |
| `rate_limit.max_retries` | `5` |

### Geographic matching and tags

```toml
[[target_locations]]
tier = "local_city"
city = "Berlin"

[[target_locations]]
tier = "national"
country = "Germany"

[tag_weights]
ambient = 2.0
dub = 1.5
```

`local_city` matches `addressLocality`; `national` matches `addressCountry`
only when no local city matches. Duplicate locations are rejected.

### Environment overrides

| Variable | Overrides |
| --- | --- |
| `FEEDER_CONFIG` | Config file path. |
| `BANDCAMP_IDENTITY_TOKEN` | `bandcamp.identity_token` |
| `SUBSONIC_USERNAME` | `subsonic.username` |
| `SUBSONIC_PASSWORD` | `subsonic.password` |
| `FEEDER_DATABASE_PATH` | `database.path` |
| `FEEDER_FAKE_UPSTREAM` | `fake_upstream` |

Secrets are always masked as `********` by `GET /api/v1/config`. Sending the
masked value back on `PUT` keeps the stored secret.

## Getting a Bandcamp identity token

1. Log in to Bandcamp in a browser.
2. Open developer tools → **Application/Storage** → **Cookies** →
   `https://bandcamp.com`.
3. Copy the value of the `identity` cookie.
4. Put it in `bandcamp.identity_token`, pass `--identity-token` to the
   installer, or export `BANDCAMP_IDENTITY_TOKEN`.

Without a token, public reads (discographies, Songkick, streaming previews) can
still work, but collection/wishlist/following sync and write actions cannot.

## Bandcamp upstream calls

Bandcamp Feeder talks to Bandcamp through `feeder.bandcamp.BandcampHTTPGateway`. There is
no official public API; these are the mobile/fan endpoints used by Bandcamp's
own clients. Every call goes through one rate-limited session, and the
container's upstream network is IPv4-only.

### Authentication and session state

- The `identity` cookie from a logged-in browser session is stored in
  `bandcamp.identity_token` and attached as a cookie for `.bandcamp.com`.
- The numeric `fan_id` is discovered from `collection_summary` and cached in
  memory.
- Authenticated writes need a CSRF `crumb` extracted from the Bandcamp home
  page and cached in memory.
- Missing credentials fail with a clear `400` before any collection request.

### Read calls

| Purpose | Call | Request / response |
| --- | --- | --- |
| Discover fan id | `GET https://bandcamp.com/api/fan/2/collection_summary` | Requires the identity cookie; returns `fan_id`. |
| Collection | `POST https://bandcamp.com/api/fancollection/1/collection_items` | JSON `{fan_id, older_than_token, count: 50}`; returns `items`, `more_available`, `last_token`. |
| Wishlist | `POST https://bandcamp.com/api/fancollection/1/wishlist_items` | Same shape as collection. |
| Following | `POST https://bandcamp.com/api/fancollection/1/following_bands` | JSON `{fan_id, older_than_token, count: 50}`; returns `followeers` (Bandcamp's spelling) and pagination fields. |
| Fan feed | `POST https://bandcamp.com/fan_dash_feed_updates` | Form fields `fan_id`, `older_than`; returns `stories`, including new releases and fan activity. |
| Release details | `GET https://bandcamp.com/api/mobile/24/tralbum_details` | Params `tralbum_id`, `tralbum_type=a\|t`, optional `band_id`; returns nested `band` (page owner), `tralbum_artist`, `tracks`. |
| Artist profile | `POST https://bandcamp.com/api/mobile/24/band_details` | JSON `{band_id}`; returns `band` and `discography`. |
| Artist links | `GET https://<artist>.bandcamp.com` | HTML profile; external links and Songkick URL are extracted from anchors/scripts. |
| Performer lookup | `GET https://bandcamp.com/api/fuzzysearch/1/app_autocomplete` | Params `q`, `param_with_locations=true`; exact name matches only. Used only for explicit label/featured credits. |
| Supporters | `GET https://bandcamp.com/api/tralbumcollectors/2/thumbs` | Params `tralbum_id`, `tralbum_type=a`, `count=20`, optional `older_than_token`; at most 50 supporters. |
| Stream refresh | `POST https://bandcamp.com/api/stream/1/refresh` | JSON `{track_id}`; returns a fresh streaming URL. Falls back to `tralbum_details`. |

### Authenticated writes

| Purpose | Call | Request |
| --- | --- | --- |
| Wishlist album/track | `POST https://bandcamp.com/api/fancollection/1/wishlist_item` | JSON `{item_id, item_type: "a"\|"t", crumb, optional band_id}`. |
| Follow artist | `POST https://bandcamp.com/api/fan/2/follow_band` | JSON `{band_id, action: "follow", crumb}`. |

### Songkick calls

Songkick has its own rate-limit lane and uses the site's JSON search API rather
than HTML pages. The official Songkick partner API requires a paid key, so
Bandcamp Feeder uses the keyless search endpoint used by the Songkick site:

| Purpose | Call | Request / response |
| --- | --- | --- |
| Find artist | `GET https://www.songkick.com/api/universal_search?query=<name>` | JSON; artist documents provide the Songkick artist ID. |
| Fetch events | `GET https://www.songkick.com/api/universal_search?query=<artist> <city/country>` | JSON event documents; filtered by the resolved artist ID's `artist_ids`, then deduplicated. |
| Ticket details | Songkick event page schema.org `offers` + ticket redirect | Adds `price`, `price_amount`, `price_currency`, `ticket_url`, and `ticket_vendor` to matching performance events. |

The keyless search API does not carry offers, so matched events are enriched
from the event's structured JSON-LD offers and Songkick's ticket-vendor
redirect. Both requests use the Songkick rate-limit lane.

### Pagination and guardrails

- Collection, wishlist, and following paginate until `more_available` is false
  or no token is returned, capped at 200 pages per list.
- The first page uses a timestamp token (`<epoch>:0:a::`); later pages use the
  last item's `token` (or `last_token`).
- Bandcamp calls share a token bucket at 2 requests/second with burst 3.
  `429` responses honor `Retry-After` and use exponential backoff; `5xx`
  responses use the same backoff; transport failures retry.
- A release page can be missing or broken; isolated failures are logged. Three
  consecutive release failures abort the job so a systemic block does not
  hammer Bandcamp or flood the log.
- An HTML anti-bot challenge is reported as a readable `BandcampError`, not as
  a JSON parse failure.

### Sync workflow

1. **Library:** fetch collection, wishlist, and following. For each
   collection/wishlist item, fetch `tralbum_details`, parse the page owner from
   the nested `band` object, resolve explicit performers, upsert the album,
   tracks, and performers, then set `collected`/`wishlisted` and the preorder
   flag. Remove library states that disappeared upstream.
2. **Seed artists:** compute `(collection ∪ wishlist ∪ following) − blocked`,
   fetch each artist's `band_details`, then read the artist profile HTML for
   external links and a Songkick URL.
3. **Discography:** fetch each seed artist's `discography` from `band_details`
   and fetch every listed release. New releases emit `music.released`.
4. **Fan feed:** fetch `fan_dash_feed_updates`, ignore stories from artists
   outside the seed set, fetch the release, and emit `music.released`.
5. **Pre-orders:** re-fetch preordered albums/tracks, compare streaming URLs,
   and emit `music.preorder_updated` when a stream first appears.
6. **Songkick:** reuse a resolved artist ID for 14 days, otherwise resolve it
   through Songkick's JSON search API. Query that API once per configured city
   and country, filter event documents by the artist ID, deduplicate by event
   ID, and emit `performance.announced` only for matching locations. Followed
   artists are part of the seed set, just like collected and wishlisted artists.
7. **Mixtape:** combine catalog deep-dives, followed-only artists, and
   fan-overlap candidates; exclude owned tracks/albums, blocked artists,
   streams that are unavailable, and tracks suggested in the cooldown window;
   then rank and append `mixtape.track_suggested` events.
8. **Consumers:** the native feed API reads append-only events by `seq_id`; the
   OpenSubsonic facade projects recent mixtape events into a playlist and
   filters blocked artists at read time.

### Why not use a Bandcamp Python library?

Bandcamp has no official public API. Libraries such as `bandcamp-async-api`
wrap the same unofficial mobile/fan endpoints Bandcamp Feeder uses. Bandcamp Feeder keeps its own
gateway because it also needs authenticated wishlist/follow writes for the
Subsonic `star` action, shared rate limiting/backoff, and a stable internal
model. A library would still need that adapter; several use aiohttp/httpx,
whose client fingerprint Bandcamp currently challenges in containers, while
Bandcamp Feeder's gateway uses `requests`/urllib3. The `feeder.bandcamp` gateway is the
only place that talks to Bandcamp, so a library can still be adopted behind it
later without changing the service, API, or console.

## Native REST API

Base path: `/api/v1`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/feeds/{feed_name}?after_seq=&limit=` | Paginated events, ascending `seq_id`. |
| `GET` | `/events?after_seq=&limit=` | Unified event stream across feeds. |
| `GET` | `/config` | Masked configuration. |
| `PUT` | `/config` | Partial update; masked secrets are preserved. |
| `GET` | `/status` | Entity/library/event counts, cursors, scheduler state. |
| `POST` | `/sync/{job}` | Run `library`, `fan_feed`, `preorders`, `songkick`, `mixtape`, or `all`. |
| `GET` | `/logs?tail=&after=` | Tail the service log, or read lines after a byte cursor. |
| `POST` | `/control/restart` | Restart Bandcamp Feeder in place. |
| `POST` | `/control/scheduler/restart` | Restart the background scheduler loops. |
| `GET` | `/blocklist` | Blocked artists and fans. |
| `POST`/`DELETE` | `/blocklist/artists/{artist_id}` | Block or unblock an artist (`bc_artist_123` or `123`). |
| `POST`/`DELETE` | `/blocklist/fans/{fan_id}` | Block or unblock a fan. |

Feed names:

- `artist.updated`
- `music.released`
- `music.preorder_updated`
- `performance.announced`
- `mixtape.track_suggested`

Examples:

```bash
curl -X POST http://localhost:8000/api/v1/sync/all
curl 'http://localhost:8000/api/v1/feeds/music.released?after_seq=0&limit=25'
curl -X POST http://localhost:8000/api/v1/blocklist/artists/123
curl -X DELETE http://localhost:8000/api/v1/blocklist/artists/123
curl 'http://localhost:8000/api/v1/logs?tail=100'
```

Upstream failures are reported as HTTP errors with a readable `detail`:
missing credentials return `400`, and Bandcamp/Songkick transport failures
return `502`. If `library` or `all` returns `BANDCAMP_IDENTITY_TOKEN is
required`, add the cookie in the Config tab (or set
`bandcamp.identity_token` / `BANDCAMP_IDENTITY_TOKEN`) and retry. The demo
dataset (`fake_upstream = true`) needs no token.

Every event uses the same envelope:

```json
{
  "seq_id": 1042,
  "feed_name": "music.released",
  "event_type": "track_published",
  "entity_id": "bc_track_987654",
  "timestamp": "2026-11-28T17:00:00Z",
  "payload": {
    "service": "bandcamp-feeder",
    "source": "discography"
  }
}
```

`payload.service` identifies the producing service, so upstream consumers can
distinguish Bandcamp Feeder events from services such as Social-Feeder.

`next_after_seq` and `has_more` support incremental polling. Events are never
updated or deleted.

## OpenSubsonic facade

Base path: `/rest`. Supported methods:

- `ping.view`, `getLicense.view`, `getScanStatus.view`, `getUser.view`
- `getMusicFolders.view`, `getGenres.view`
- `getArtists.view`, `getIndexes.view`, `getArtist.view`
- `getAlbumList2.view`, `getAlbumList.view`, `getAlbum.view`,
  `getMusicDirectory.view`, `getSong.view`
- `getStarred2.view`, `getStarred.view`
- `search3.view`, `search2.view`, `getRandomSongs.view`
- `getCoverArt.view`
- `getPlaylists.view`, `getPlaylist.view` (`id=mixtape-feed`)
- `stream.view` (`id=bc_track_…`)
- `star.view` (`artistId`, `albumId`, or track `id`)
- `setRating.view` (`id=bc_track_…&rating=1`)

The library view is built from collected and wishlisted albums/tracks plus
followed artists; blocked artists are excluded. This is enough for clients such
as substreamer to complete their initial library sync.

Authentication uses the standard parameters (`u` + `p`, or `u` + `t` + `s`).
Both `f=json` and `f=xml` are supported, and responses include
`openSubsonic="true"`.

Client settings:

- URL: `http://<host>:<port>/rest`
- Username/password: `subsonic.username` / `subsonic.password`
- Playlist: **Bandcamp Feeder Discovery Mixtape** (`mixtape-feed`), the 50 most recent
  mixtape suggestions.

Behaviour:

- `stream.view` returns a `302` to Bandcamp's CDN, refreshing an expired
  `streaming_url` first. With `proxy_audio=true` it proxies the bytes and
  forwards range requests.
- `star.view` writes through to Bandcamp (`wishlist_item` or `follow_band`) and
  updates the local library state.
- `setRating.view` with `rating=1` blocks the track's artist. The playlist
  projection filters blocked artists immediately, without deleting history.
  `rating=0` unblocks.
- A blocked artist's tracks also fail `stream.view` with Subsonic error 50.

Quick check:

```bash
curl 'http://localhost:8000/rest/ping.view?u=feeder&p=change-me&f=json'
```

## Management console

The console at `/` provides:

- dashboard counts, feed activity, scheduler state, and recent events;
- feed browser with incremental pagination;
- masked config editor with validation;
- artist/fan blocklist management, showing artist IDs with display names;
- a **Block artist** action on feed events that identify an artist;
- buttons for every sync job and mixtape generation;
- a live log viewer with auto-refresh, backed by the rotating
  `$DATA_DIR/bandcamp-feeder.log` (and `/data/bandcamp-feeder.log` in the container);
- controls to restart the scheduler or restart Bandcamp Feeder in place.

It is plain HTML/CSS/JS served by the app; no Node toolchain is required.

## Data model and feed rules

- **Seed Artists** are `(Collection ∪ Wishlist ∪ Following) \ Blocked`.
- **Performer resolution** prefers `tralbum_artist`, falls back to the page
  owner, and excludes `Various Artists` or releases with more than three
  distinct performers.
- **Page-owner identity** comes from the nested `band` object in
  `tralbum_details` (`band_id`, name, location), so no name search is needed
  for ordinary albums. A fuzzy search is only used for a distinct explicit
  performer credit that the response does not identify by ID.
- **`artist.updated`** emits on first index and on changes to `name`, `bio`,
  `location`, `external_links`, or `songkick_url`.
- **`music.released`** emits for fan-feed stories and for discography releases
  newer than the artist's first index.
- **`music.preorder_updated`** emits when a pre-ordered track gains a streaming
  URL.
- **`performance.announced`** emits only for deduplicated Songkick events that
  match a configured city or country. When available, matched events include
  `price`, `price_amount`, `price_currency`, `ticket_url`, and
  `ticket_vendor`; ticket metadata is also stored separately and merged into
  existing events, keeping `feed_events` append-only. The console renders the
  price and a vendor link on the event card.
- **`mixtape.track_suggested`** excludes owned tracks/albums, blocked artists,
  tracks without a stream, and anything suggested in the last 90 days.

SQLite runs in WAL mode with foreign keys enabled. `entities.first_seen_at` and
feed indexes are documented extensions in `PLAN.md`.

## Testing

```bash
uv sync --extra dev
uv run pytest
```

The suite covers config masking/round-trips, SQLite ordering and pagination,
identity resolution, rate limiting and backoff, parsers, every sync job, the
mixtape exclusions and cooldown, native API pagination, and the Subsonic facade
including auth, JSON/XML, streaming, writes, and blocklist eviction.

## Security and limitations

- Single-user by design. Do not expose the console or API to untrusted users.
- The Subsonic password is stored in `config.toml`; prefer environment
  overrides or a mode-600 file.
- No audio is archived or transcoded. Only publicly streamable previews are
  used; paywalls are never bypassed.
- Bandcamp has no official public API. Endpoints are isolated behind gateway
  protocols and can change upstream.
- Respect Bandcamp's terms and keep the default 2 req/s rate limits.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Container starts then exits | `podman logs bandcamp-feeder` / `docker logs bandcamp-feeder`; usually a config error. |
| `http://localhost:<port>` does not respond but `127.0.0.1` does | Check that the container is running and `podman port bandcamp-feeder`. Bandcamp Feeder binds IPv4 and IPv6 for `server.host = "0.0.0.0"`; an old image may need a rebuild. |
| Sync logs `non-JSON response` or `Client Challenge` | Bandcamp challenged the container's IPv6 edge or HTTP-client fingerprint. Rebuild the current image; rootless Podman runs the container with `--network pasta:--ipv4-only`, and the Bandcamp gateway uses `requests`/urllib3. |
| `stream.view` returns 302 but playback fails | The CDN URL may have expired; retry so Bandcamp Feeder refreshes it. |
| No collection data | The identity token is missing/expired, or `fake_upstream=true`. |
| Installer says port is in use | Choose `--port`, or stop the conflicting service. |
| Local service does not start | `journalctl --user -u bandcamp-feeder -n 50`, `$DATA_DIR/bandcamp-feeder.out`, or the Logs tab. |
| Need to change a secret | Pass `--subsonic-password`/`--identity-token`, set the env vars, or edit the config. |

Re-running `./install.sh` is safe: it backs up the config, reuses non-secret
answers, and only replaces the container/service it manages.
