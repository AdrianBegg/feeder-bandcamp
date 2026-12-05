# AGENTS.md

## Project layout

| Path | Purpose |
| --- | --- |
| `src/feeder/config.py` | Typed TOML config, env overrides, masking, atomic writes. |
| `src/feeder/db.py` | SQLite schema, WAL, event store, library state, cursors. |
| `src/feeder/models.py` | Domain dataclasses and entity IDs. |
| `src/feeder/identity.py` | Performer vs label resolution and compilation rules. |
| `src/feeder/bandcamp.py` | Real Bandcamp + Songkick gateways and parsers. |
| `src/feeder/fakes.py` | Deterministic offline upstreams. |
| `src/feeder/service.py` | Sync jobs, delta rules, mixtape ranking. |
| `src/feeder/scheduler.py` | Staggered background jobs and status. |
| `src/feeder/api/native.py` | `/api/v1/*` routes. |
| `src/feeder/api/ops.py` | Log tailing and restart controls. |
| `src/feeder/api/subsonic.py` | OpenSubsonic facade and playlist projection. |
| `src/feeder/http_client.py` | Async `requests` adapter for Bandcamp. |
| `src/feeder/logging_setup.py` | Rotating file log, redaction, access filtering. |
| `src/feeder/main.py` | App factory, lifespan, gateway wiring. |
| `src/feeder/static/` | Embedded console (no build step). |
| `install.sh`, `lib/` | Guided installer (container-first). |
| `tests/` | Offline unit/integration/API tests. |

## Commands

```bash
uv sync --extra dev                 # install runtime + test deps
uv run pytest                       # 61 tests, no network
uv run python -m compileall -q src  # import/compile check
bash -n install.sh lib/*.sh         # installer syntax check
./install.sh --help                 # installer options

# Offline demo
FEEDER_FAKE_UPSTREAM=1 FEEDER_CONFIG=data/config.toml \
  uv run uvicorn feeder.main:app --reload
```

`uv` may live at `~/.local/bin/uv` if it is not on `PATH`.

## Conventions

- **Gateways are ports.** All upstream access goes through
  `BandcampGateway`/`SongkickGateway`; tests use `fakes.py`. Never call
  Bandcamp/Songkick directly from the service or API layers.
- **Events are append-only.** Do not update or delete `feed_events` rows.
  Playlist eviction is a projection filtered by the live blocklist.
- **Secrets are masked.** Any new secret must be added to `SECRET_PATHS` and
  masked on read; a masked value on write means "keep the stored value".
- **Entity IDs** are `bc_artist_<id>`, `bc_album_<id>`, `bc_track_<id>`.
  Use `models.entity_id` rather than string formatting.
- **Clock injection.** `FeederService(..., clock=...)` is used by tests; keep
  time-dependent logic on `self.clock()` / the injected `now`.
- **No network in tests.** Add fixtures to `tests/conftest.py`; use
  `FakeBandcampGateway`/`FakeSongkickGateway`.
- **Console** stays vanilla HTML/CSS/JS; all actions call `/api/v1`.
- **Container contract:** the image listens on 8000, runs as UID 1000, and
  uses `/data` for config, DB, and logs. Host port mapping is installer-owned.
  With `server.host = "0.0.0.0"`, `python -m feeder` binds IPv4 and IPv6
  listeners so `localhost` works with either address family. Rootless Podman
  uses `--network pasta:--ipv4-only`; Bandcamp's IPv6 edge challenges some
  clients with HTML.
- **Bandcamp HTTP client:** the gateway uses a small async `requests` adapter
  (`http_client.py`). Bandcamp challenges httpx/httpcore's client fingerprint
  even over IPv4; `requests`/urllib3 is accepted. Keep upstream access behind
  the gateway.

## Verification checklist

Before finishing a change:

1. `uv run pytest` passes.
2. `uv run python -m compileall -q src` passes.
3. `bash -n install.sh lib/*.sh` passes if the installer changed.
4. Start the app with `FEEDER_FAKE_UPSTREAM=1` and check `/healthz`, `/`,
   `/api/v1/status`, and `/rest/ping.view`.
5. For container changes, build and run with Podman/Docker and confirm UID
   1000, `/data/feeder.db`, health, and Subsonic ping.
6. Keep `README.md` and `PLAN.md` in sync with behaviour.

## Notes

- Public name is **Bandcamp Feeder** / `bandcamp-feeder`. The Python package
  (`feeder`), launcher (`python -m feeder`), database filename (`feeder.db`),
  and `FEEDER_*` environment variables remain compatibility identifiers.
- Every emitted event includes `payload.service = "bandcamp-feeder"` 
- Python 3.14 is required. Tests use `pytest-asyncio` in auto mode.
- The Starlette `TestClient` deprecation warning is expected; it is ignored in
  `pyproject.toml`.
- Installer runtime output belongs in `logs/` (gitignored). Never commit
  `config.toml`, databases, or logs.
