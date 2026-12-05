#!/usr/bin/env bash
# Bandcamp Feeder installer stages. Sourced by install.sh after common.sh/redact.sh.

ROOT_DIR="${ROOT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd)}"
MODE="${MODE:-}"
MODE_SET="${MODE_SET:-0}"
DATA_DIR="${DATA_DIR:-}"
HOST="${HOST:-}"
PORT="${PORT:-}"
CITY="${CITY:-}"
COUNTRY="${COUNTRY:-}"
CITY_SET="${CITY_SET:-0}"
COUNTRY_SET="${COUNTRY_SET:-0}"
SUBSONIC_USER="${SUBSONIC_USER:-}"
FAKE_UPSTREAM="${FAKE_UPSTREAM:-}"
FAKE_SET="${FAKE_SET:-0}"
INSTALL_SYSTEMD="${INSTALL_SYSTEMD:-}"
RECONFIGURE="${RECONFIGURE:-0}"
STARTED=0
VERIFY_FAILED=0
RUNTIME=""

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options]

Modes (container is the default when podman or docker is available):
  --mode local|container  Install with uv + systemd/background, or as a container
  --local                 Alias for --mode local
  --container             Alias for --mode container

Answers (cached between runs; secrets are never cached):
  --data-dir PATH         Persistent data directory (default: /data or ~/.local/share/bandcamp-feeder)
  --host HOST             Bind address (default: 0.0.0.0)
  --port PORT             HTTP port (default: 8000)
  --city CITY             Local tour-matching city (blank = none)
  --country COUNTRY       National tour-matching country (blank = none)
  --subsonic-user USER    Subsonic username (default: feeder)
  --subsonic-password PW  Subsonic password (prompted/generated if omitted)
  --identity-token TOKEN  Bandcamp identity cookie (prompted if omitted)
  --fake-upstream         Use the offline demo dataset
  --no-fake-upstream      Use the real Bandcamp/Songkick gateways (default)
  --systemd               Install a systemd user service (local mode)
  --no-systemd            Do not install a service; offer to start in the background
  --reconfigure           Ignore cached non-secret answers

Other:
  -h, --help              Show this help

Secrets can also be supplied through BANDCAMP_IDENTITY_TOKEN and
SUBSONIC_PASSWORD. Existing values in the generated config are reused on
re-runs, so the installer only prompts when a secret is genuinely missing.
USAGE
}

parse_args() {
  while (($#)); do
    case $1 in
      --mode) [[ $# -ge 2 ]] || die "--mode needs a value"; MODE=$2; MODE_SET=1; shift 2 ;;
      --local) MODE=local; MODE_SET=1; shift ;;
      --container) MODE=container; MODE_SET=1; shift ;;
      --data-dir) [[ $# -ge 2 ]] || die "--data-dir needs a value"; DATA_DIR=$2; shift 2 ;;
      --host) [[ $# -ge 2 ]] || die "--host needs a value"; HOST=$2; shift 2 ;;
      --port) [[ $# -ge 2 ]] || die "--port needs a value"; PORT=$2; shift 2 ;;
      --city) [[ $# -ge 2 ]] || die "--city needs a value"; CITY=$2; CITY_SET=1; shift 2 ;;
      --country) [[ $# -ge 2 ]] || die "--country needs a value"; COUNTRY=$2; COUNTRY_SET=1; shift 2 ;;
      --subsonic-user) [[ $# -ge 2 ]] || die "--subsonic-user needs a value"; SUBSONIC_USER=$2; shift 2 ;;
      --subsonic-password) [[ $# -ge 2 ]] || die "--subsonic-password needs a value"; SUBSONIC_PASSWORD=$2; shift 2 ;;
      --identity-token) [[ $# -ge 2 ]] || die "--identity-token needs a value"; IDENTITY_TOKEN=$2; shift 2 ;;
      --fake-upstream) FAKE_UPSTREAM=yes; FAKE_SET=1; shift ;;
      --no-fake-upstream) FAKE_UPSTREAM=no; FAKE_SET=1; shift ;;
      --systemd) INSTALL_SYSTEMD=yes; shift ;;
      --no-systemd) INSTALL_SYSTEMD=no; shift ;;
      --reconfigure) RECONFIGURE=1; shift ;;
      -h | --help) usage; exit 0 ;;
      *) die "Unknown argument: $1 (try --help)" ;;
    esac
  done
}

# Read a dotted key from an existing TOML config. Used to reuse secrets without
# asking for them again. Falls back to sed when tomllib is unavailable.
config_value() {
  local file=$1 key=$2
  [[ -f $file ]] || return 1
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$file" "$key" <<'PY'
import sys
try:
    import tomllib
    with open(sys.argv[1], "rb") as handle:
        data = tomllib.load(handle)
except Exception:
    raise SystemExit(1)
value = data
for part in sys.argv[2].split("."):
    if not isinstance(value, dict):
        raise SystemExit(1)
    value = value.get(part)
if not isinstance(value, str) or not value:
    raise SystemExit(1)
sys.stdout.write(value)
PY
    return
  fi
  local leaf=${key##*.} value
  value=$(sed -n "s/^[[:space:]]*${leaf}[[:space:]]*=[[:space:]]*\"\\(.*\\)\"[[:space:]]*$/\\1/p" "$file" |
    head -n 1) || true
  [[ -n $value ]] || return 1
  printf '%s' "$value"
}

detect_runtime() {
  if command -v podman >/dev/null 2>&1; then
    printf 'podman'
  elif command -v docker >/dev/null 2>&1; then
    printf 'docker'
  fi
}

default_mode() {
  if [[ -n $(detect_runtime) ]]; then
    printf 'container'
  else
    printf 'local'
  fi
}

collect_inputs() {
  local interactive=0 suggested
  if ((RECONFIGURE)); then
    interactive=1
  elif [[ ! -f $STATE_FILE && -t 0 ]]; then
    interactive=1
  fi

  # Values from flags, the environment, or an old state file can carry a CR
  # from a CRLF paste. Normalize before validation so the same clean value is
  # used for config.toml, verification, and the summary.
  MODE=${MODE//$'\r'/}
  DATA_DIR=${DATA_DIR//$'\r'/}
  HOST=${HOST//$'\r'/}
  PORT=${PORT//$'\r'/}
  CITY=${CITY//$'\r'/}
  COUNTRY=${COUNTRY//$'\r'/}
  SUBSONIC_USER=${SUBSONIC_USER//$'\r'/}
  INSTALL_SYSTEMD=${INSTALL_SYSTEMD//$'\r'/}
  FAKE_UPSTREAM=${FAKE_UPSTREAM//$'\r'/}

  suggested=$(default_mode)
  if ((interactive && !MODE_SET)); then
    prompt MODE "Install mode (local/container)" "$suggested"
  fi
  MODE=${MODE:-$suggested}
  case $MODE in
    local | container) ;;
    *) die "Mode must be local or container, got: $MODE" ;;
  esac

  if [[ -z $DATA_DIR ]]; then
    if ((interactive)); then
      prompt DATA_DIR "Persistent data directory" "$DEFAULT_DATA_DIR"
    else
      DATA_DIR=$DEFAULT_DATA_DIR
    fi
  fi
  validate_abs_path "$DATA_DIR" || die "Data directory must be an absolute path without spaces: $DATA_DIR"

  if [[ -z $HOST ]]; then
    if ((interactive)); then
      prompt HOST "Bind address" "0.0.0.0"
    else
      HOST=0.0.0.0
    fi
  fi
  validate_host "$HOST" || die "Invalid bind address: $HOST"

  if [[ -z $PORT ]]; then
    if ((interactive)); then
      prompt PORT "HTTP port" "8000"
    else
      PORT=8000
    fi
  fi
  validate_port "$PORT" || die "Invalid port: $PORT"

  if ((interactive)); then
    if ((!CITY_SET)); then
      prompt CITY "Local tour-matching city (blank = none)" ""
      CITY_SET=1
    fi
    if ((!COUNTRY_SET)); then
      prompt COUNTRY "National tour-matching country (blank = none)" ""
      COUNTRY_SET=1
    fi
  fi

  if [[ -z $SUBSONIC_USER ]]; then
    if ((interactive)); then
      prompt SUBSONIC_USER "Subsonic username" "feeder"
    else
      SUBSONIC_USER=feeder
    fi
  fi

  CONFIG_PATH="${CONFIG_PATH:-$DATA_DIR/config.toml}"

  # Prefer an explicit flag/env, then the existing config, then a prompt.
  if [[ -z ${SUBSONIC_PASSWORD:-} && -n ${SUBSONIC_PASSWORD_ENV:-} ]]; then
    SUBSONIC_PASSWORD=$SUBSONIC_PASSWORD_ENV
  fi
  if [[ -z ${SUBSONIC_PASSWORD:-} ]]; then
    if existing=$(config_value "$CONFIG_PATH" subsonic.password); then
      SUBSONIC_PASSWORD=$existing
      info "Reusing the existing Subsonic password from $CONFIG_PATH"
    elif ((interactive)); then
      prompt_secret SUBSONIC_PASSWORD "Subsonic password (blank = generate one)"
    fi
  fi
  if [[ -z ${SUBSONIC_PASSWORD:-} ]]; then
    SUBSONIC_PASSWORD=$(random_password)
    GENERATED_PASSWORD=1
    ok "Generated a Subsonic password (shown in the summary)."
  fi

  if [[ -z ${IDENTITY_TOKEN:-} && -n ${BANDCAMP_IDENTITY_TOKEN_ENV:-} ]]; then
    IDENTITY_TOKEN=$BANDCAMP_IDENTITY_TOKEN_ENV
  fi
  if [[ -z ${IDENTITY_TOKEN:-} ]]; then
    if existing=$(config_value "$CONFIG_PATH" bandcamp.identity_token); then
      IDENTITY_TOKEN=$existing
      info "Reusing the existing Bandcamp identity token."
    elif ((interactive)); then
      prompt_secret IDENTITY_TOKEN "Bandcamp identity cookie (blank = add later)"
    else
      IDENTITY_TOKEN=""
    fi
  fi

  # Secrets from flags or the environment may also contain CRLF artefacts.
  # Strip them once so the config, health checks, and auth use the same value.
  SUBSONIC_PASSWORD=${SUBSONIC_PASSWORD//$'\r'/}
  IDENTITY_TOKEN=${IDENTITY_TOKEN//$'\r'/}

  if ((interactive && !FAKE_SET)); then
    if confirm "Use the offline demo dataset instead of Bandcamp?"; then
      FAKE_UPSTREAM=yes
    else
      FAKE_UPSTREAM=no
    fi
    FAKE_SET=1
  fi
  FAKE_UPSTREAM=${FAKE_UPSTREAM:-no}
  case ${FAKE_UPSTREAM,,} in
    yes | no) FAKE_UPSTREAM=${FAKE_UPSTREAM,,} ;;
    *) die "FAKE_UPSTREAM must be yes or no" ;;
  esac

  if [[ $MODE == local ]]; then
    if [[ -z $INSTALL_SYSTEMD ]]; then
      if ((interactive)) && systemctl --user show-environment >/dev/null 2>&1; then
        prompt INSTALL_SYSTEMD "Install a systemd user service? (yes/no)" "yes"
      else
        INSTALL_SYSTEMD=no
      fi
    fi
    case ${INSTALL_SYSTEMD,,} in
      yes | no) INSTALL_SYSTEMD=${INSTALL_SYSTEMD,,} ;;
      *) die "INSTALL_SYSTEMD must be yes or no" ;;
    esac
  else
    INSTALL_SYSTEMD=no
  fi

  if port_in_use "$PORT"; then
    warn "Port $PORT already appears to be in use."
    if ((interactive)); then
      confirm "Continue anyway?" || die "Choose a different --port."
    fi
  fi
}

stage_preflight() {
  step "Preflight"

  [[ -f $ROOT_DIR/pyproject.toml ]] || die "pyproject.toml not found in $ROOT_DIR"
  [[ -f $ROOT_DIR/config.example.toml ]] || die "config.example.toml not found in $ROOT_DIR"
  command -v curl >/dev/null 2>&1 || die "curl is required. Install it and re-run."

  if [[ $MODE == container ]]; then
    if command -v podman >/dev/null 2>&1; then
      RUNTIME=podman
    elif command -v docker >/dev/null 2>&1; then
      RUNTIME=docker
    else
      die "Container mode needs podman or docker."
    fi
    [[ -f $ROOT_DIR/Dockerfile ]] || die "Dockerfile not found in $ROOT_DIR"
    if ! "$RUNTIME" info >/dev/null 2>&1; then
      die "$RUNTIME is installed but not usable (is the daemon or user socket running?)"
    fi
    ok "Container runtime: $RUNTIME"
  else
    command -v python3 >/dev/null 2>&1 || die "python3 is required. Install Python 3.14+ and re-run."
    local version major minor
    version=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    major=${version%%.*}
    minor=${version#*.}
    if ((major < 3 || (major == 3 && minor < 14))); then
      die "Bandcamp Feeder requires Python 3.14+, found $version at $(command -v python3)."
    fi
    ok "Python $version"
  fi

  if [[ ${INSTALL_SYSTEMD:-no} == yes ]] && ! systemctl --user show-environment >/dev/null 2>&1; then
    warn "systemd --user is not available; falling back to a background process."
    INSTALL_SYSTEMD=no
  fi

  local free_mb
  free_mb=$(df -Pm "$ROOT_DIR" | awk 'NR==2{print $4}')
  if [[ ${free_mb:-0} -lt 500 ]]; then
    warn "Less than 500 MB free in $ROOT_DIR."
  fi
  ok "Preflight complete"
}

stage_uv() {
  step "Python environment (uv)"

  if ! command -v uv >/dev/null 2>&1; then
    if [[ -x "$HOME/.local/bin/uv" ]]; then
      export PATH="$HOME/.local/bin:$PATH"
    else
      warn "uv is not installed."
      if [[ -t 0 ]]; then
        confirm "Install uv with the official installer?" || die "Install uv and re-run."
        curl -LsSf https://astral.sh/uv/install.sh | sh
        export PATH="$HOME/.local/bin:$PATH"
      else
        die "Install uv (https://docs.astral.sh/uv/) and re-run."
      fi
    fi
  fi
  command -v uv >/dev/null 2>&1 || die "uv installation did not put uv on PATH."
  ok "uv $(uv --version | awk '{print $2}')"

  info "Installing project dependencies (this may take a minute)…"
  (cd "$ROOT_DIR" && uv sync)
  (cd "$ROOT_DIR" && uv run python -c 'import feeder; print("bandcamp-feeder", feeder.__version__)')
  ok "Dependencies installed"
}

stage_config() {
  step "Configuration"

  mkdir -p "$DATA_DIR"
  chmod 750 "$DATA_DIR" 2>/dev/null || true
  CONFIG_PATH="${CONFIG_PATH:-$DATA_DIR/config.toml}"

  local db_path app_port fake_bool old_umask backup
  if [[ $MODE == container ]]; then
    # The image always listens on 8000; $PORT is the published host port.
    db_path="/data/feeder.db"
    app_port=8000
  else
    db_path="$DATA_DIR/feeder.db"
    app_port=$PORT
  fi
  fake_bool=false
  [[ $FAKE_UPSTREAM == yes ]] && fake_bool=true

  if [[ -f $CONFIG_PATH ]]; then
    backup="$CONFIG_PATH.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$CONFIG_PATH" "$backup"
    chmod 600 "$backup" 2>/dev/null || true
    info "Backed up existing config to $backup"
  fi

  info "Writing $CONFIG_PATH"
  old_umask=$(umask)
  umask 077
  {
    printf '# Generated by ./install.sh on %s\n' "$(date -Iseconds 2>/dev/null || date)"
    printf 'fake_upstream = %s\n\n' "$fake_bool"

    printf '[server]\n'
    printf 'host = "%s"\n' "$(toml_escape "$HOST")"
    printf 'port = %s\n' "$app_port"
    printf 'base_url = "http://localhost:%s"\n\n' "$PORT"

    printf '[database]\n'
    printf 'path = "%s"\n\n' "$(toml_escape "$db_path")"

    printf '[bandcamp]\n'
    printf 'identity_token = "%s"\n\n' "$(toml_escape "$IDENTITY_TOKEN")"

    printf '[subsonic]\n'
    printf 'username = "%s"\n' "$(toml_escape "$SUBSONIC_USER")"
    printf 'password = "%s"\n\n' "$(toml_escape "$SUBSONIC_PASSWORD")"

    printf '[sync]\n'
    printf 'scheduler_enabled = true\n'
    printf 'run_on_startup = false\n'
    printf 'fan_feed_interval = 3600\n'
    printf 'library_interval = 86400\n'
    printf 'preorder_interval = 21600\n'
    printf 'songkick_interval = 86400\n'
    printf 'songkick_jitter = 0.1\n\n'

    if [[ -n $CITY ]]; then
      printf '[[target_locations]]\n'
      printf 'tier = "local_city"\n'
      printf 'city = "%s"\n\n' "$(toml_escape "$CITY")"
    fi
    if [[ -n $COUNTRY ]]; then
      printf '[[target_locations]]\n'
      printf 'tier = "national"\n'
      printf 'country = "%s"\n\n' "$(toml_escape "$COUNTRY")"
    fi

    printf '[tag_weights]\n'
    printf 'ambient = 2.0\n'
    printf 'dub = 1.5\n'
  } >"$CONFIG_PATH"
  umask "$old_umask"
  chmod 600 "$CONFIG_PATH"

  if [[ $MODE == local ]]; then
    if ! (cd "$ROOT_DIR" && uv run python - "$CONFIG_PATH" <<'PY'
import sys
from feeder.config import load_config

config = load_config(sys.argv[1])
print(
    "Validated config:",
    f"{len(config.target_locations)} target location(s),",
    f"fake_upstream={config.fake_upstream}",
)
PY
    ); then
      die "Generated config failed validation: $CONFIG_PATH"
    fi
  fi

  cat >"$DATA_DIR/bandcamp-feeder.env" <<EOF
# Sourced by the launcher. Kept out of the installer log.
FEEDER_CONFIG=$CONFIG_PATH
EOF
  chmod 600 "$DATA_DIR/bandcamp-feeder.env"
  ok "Config ready (mode 600)"
}

stage_local() {
  step "Local service"

  local launcher="$DATA_DIR/run-bandcamp-feeder.sh"
  cat >"$launcher" <<EOF
#!/usr/bin/env bash
set -Eeuo pipefail
cd "$ROOT_DIR"
export FEEDER_CONFIG="$CONFIG_PATH"
exec "$ROOT_DIR/.venv/bin/python" -m feeder
EOF
  chmod 750 "$launcher"

  if [[ ${INSTALL_SYSTEMD:-no} == yes ]]; then
    local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$unit_dir"
    cat >"$unit_dir/bandcamp-feeder.service" <<EOF
[Unit]
Description=Bandcamp Feeder discovery service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$ROOT_DIR
Environment=FEEDER_CONFIG=$CONFIG_PATH
ExecStart=$ROOT_DIR/.venv/bin/python -m feeder
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
EOF
    chmod 644 "$unit_dir/bandcamp-feeder.service"
    systemctl --user daemon-reload
    systemctl --user enable --now bandcamp-feeder.service
    STARTED=1
    ok "systemd user service enabled and started"
    info "For boot without login, run: loginctl enable-linger $USER"
  elif [[ -t 0 ]]; then
    if confirm "Start Bandcamp Feeder now in the background?"; then
      # The app writes its own rotating bandcamp-feeder.log for the console; keep the
      # process' stdout/stderr separate so the two writers do not collide.
      nohup "$launcher" >"$DATA_DIR/bandcamp-feeder.out" 2>&1 &
      echo $! >"$DATA_DIR/bandcamp-feeder.pid"
      STARTED=1
      ok "Started in the background (PID $(cat "$DATA_DIR/bandcamp-feeder.pid"))"
      info "Logs: $DATA_DIR/bandcamp-feeder.log (console) or $DATA_DIR/bandcamp-feeder.out"
    else
      info "Start later with: $launcher"
    fi
  else
    info "Start later with: $launcher"
  fi
}

stage_container() {
  step "Container image"
  [[ -n $RUNTIME ]] || die "No container runtime selected"

  info "Building bandcamp-feeder:local (this may take a few minutes)…"
  if [[ $RUNTIME == podman ]]; then
    # The docker image format keeps the Dockerfile HEALTHCHECK.
    (cd "$ROOT_DIR" && podman build --format docker -t bandcamp-feeder:local .)
  else
    (cd "$ROOT_DIR" && docker build -t bandcamp-feeder:local .)
  fi
  ok "Built bandcamp-feeder:local"

  local volume="$DATA_DIR:/data"
  if [[ $RUNTIME == podman ]]; then
    volume="$DATA_DIR:/data:Z"
  fi

  local -a identity=() network=()
  if [[ $(id -u) -eq 0 ]]; then
    # Rootful runtime: the image runs as UID 1000, so hand it the volume.
    chown -R 1000:1000 "$DATA_DIR" 2>/dev/null || true
  elif [[ $RUNTIME == podman ]]; then
    # Rootless podman: keep the invoking user's UID inside the container.
    identity+=(--userns=keep-id)
    if command -v pasta >/dev/null 2>&1; then
      # Bandcamp challenges some clients on its IPv6 edge. Restrict the
      # container network to IPv4; published ports and localhost still work.
      network+=(--network pasta:--ipv4-only)
    fi
  else
    identity+=(--user "$(id -u):$(id -g)")
  fi

  info "Validating the generated config inside the image…"
  if ! "$RUNTIME" run --rm -i "${identity[@]}" -v "$volume" bandcamp-feeder:local python - <<'PY'
from feeder.config import load_config

config = load_config("/data/config.toml")
print(
    "Container config valid:",
    f"{len(config.target_locations)} target location(s),",
    f"fake_upstream={config.fake_upstream}",
)
PY
  then
    die "The container could not load /data/config.toml"
  fi

  # Remove the new name and the pre-rename container so an upgrade does not
  # leave the old instance holding the published port.
  "$RUNTIME" rm -f bandcamp-feeder >/dev/null 2>&1 || true
  "$RUNTIME" rm -f feeder >/dev/null 2>&1 || true

  "$RUNTIME" run -d \
    --name bandcamp-feeder \
    --restart unless-stopped \
    --security-opt no-new-privileges \
    -p "$PORT:8000" \
    -v "$volume" \
    "${identity[@]}" \
    "${network[@]}" \
    bandcamp-feeder:local
  STARTED=1
  ok "Container started on port $PORT"
}

stage_verify() {
  step "Verification"

  if [[ $STARTED != 1 ]]; then
    warn "Bandcamp Feeder is not running, so the health check was skipped."
    return 0
  fi

  local base="http://127.0.0.1:$PORT"
  local url="$base/healthz"
  local attempt body=""
  for attempt in $(seq 1 30); do
    if body=$(curl -fsS --max-time 2 "$url" 2>/dev/null); then
      ok "Health endpoint: $body"
      break
    fi
    sleep 1
  done
  if [[ -z $body ]]; then
    VERIFY_FAILED=1
    warn "Health check did not pass after 30 seconds."
    if [[ $MODE == container ]]; then
      "$RUNTIME" ps -a --filter name=bandcamp-feeder || true
      "$RUNTIME" logs --tail 40 bandcamp-feeder || true
    elif [[ ${INSTALL_SYSTEMD:-no} == yes ]]; then
      systemctl --user status bandcamp-feeder.service --no-pager || true
      journalctl --user -u bandcamp-feeder.service -n 40 --no-pager || true
    else
      tail -n 40 "$DATA_DIR/bandcamp-feeder.out" 2>/dev/null || true
      tail -n 40 "$DATA_DIR/bandcamp-feeder.log" 2>/dev/null || true
    fi
    return 0
  fi

  # The summary advertises localhost. On rootless Podman, pasta used to bind
  # IPv6 and reset those connections; the container now pins pasta to IPv4.
  if [[ $HOST == 0.0.0.0 || $HOST == :: ]]; then
    if curl -fsS --max-time 3 "http://localhost:$PORT/healthz" >/dev/null 2>&1; then
      ok "localhost URL responds"
    else
      warn "http://localhost:$PORT did not respond; use http://127.0.0.1:$PORT instead."
    fi
  fi

  if curl -fsS --max-time 3 "$base/" 2>/dev/null | grep -q 'Bandcamp Feeder'; then
    ok "Management console is served"
  else
    warn "Management console did not respond as expected."
    VERIFY_FAILED=1
  fi

  local ping
  if ping=$(curl -fsS --get \
    --data-urlencode "u=$SUBSONIC_USER" \
    --data-urlencode "p=$SUBSONIC_PASSWORD" \
    --data-urlencode "f=json" \
    "$base/rest/ping.view" 2>/dev/null); then
    if [[ $ping == *'"status":"ok"'* ]]; then
      ok "OpenSubsonic ping succeeded"
    else
      warn "OpenSubsonic ping returned: $ping"
      VERIFY_FAILED=1
    fi
  else
    warn "OpenSubsonic ping failed."
    VERIFY_FAILED=1
  fi
}

stage_summary() {
  step "Summary"

  local display_host=$HOST
  if [[ $display_host == 0.0.0.0 || $display_host == :: ]]; then
    display_host=localhost
  fi

  cat <<EOF

  ${C_BOLD}Bandcamp Feeder is ready${C_RESET}
  ──────────────────────────────────────────────────────────────
  Console:       http://${display_host}:${PORT}/
  REST API:      http://${display_host}:${PORT}/api/v1/
  Subsonic:      http://${display_host}:${PORT}/rest/
  API docs:      http://${display_host}:${PORT}/docs
  Data:          ${DATA_DIR}
  Config:        ${CONFIG_PATH}
  Mode:          ${MODE}
  Upstream:      $( [[ $FAKE_UPSTREAM == yes ]] && echo "offline demo dataset" || echo "Bandcamp + Songkick" )
  Subsonic user: ${SUBSONIC_USER}
  Subsonic pass: <redacted in log>
  ──────────────────────────────────────────────────────────────
EOF

  # Show the password on the real terminal only, never in the log.
  if ( : >/dev/tty ) 2>/dev/null; then
    printf '  Subsonic pass: %s\n' "$SUBSONIC_PASSWORD" >/dev/tty
    if [[ ${GENERATED_PASSWORD:-0} == 1 ]]; then
      printf '  (generated; also stored in %s)\n' "$CONFIG_PATH" >/dev/tty
    fi
  else
    printf '  Password file: %s (mode 600)\n' "$CONFIG_PATH"
  fi

  if [[ $MODE == local && ${INSTALL_SYSTEMD:-no} == yes ]]; then
    cat <<EOF

  Service:       systemctl --user status bandcamp-feeder
  Logs:          journalctl --user -u bandcamp-feeder -f
  Restart:       systemctl --user restart bandcamp-feeder
  Stop:          systemctl --user stop bandcamp-feeder
EOF
  elif [[ $MODE == local ]]; then
    cat <<EOF

  Start:         ${DATA_DIR}/run-bandcamp-feeder.sh
  Logs:          tail -f ${DATA_DIR}/bandcamp-feeder.log
  Process output: ${DATA_DIR}/bandcamp-feeder.out
EOF
  else
    cat <<EOF

  Logs:          ${RUNTIME} logs -f bandcamp-feeder
  Restart:       ${RUNTIME} restart bandcamp-feeder
  Stop:          ${RUNTIME} stop bandcamp-feeder
EOF
  fi

  cat <<EOF

  Next: open the console and run ${C_BOLD}Sync → Everything${C_RESET},
  or:   curl -X POST http://${display_host}:${PORT}/api/v1/sync/all

  $( [[ $FAKE_UPSTREAM == yes ]] && echo "The demo dataset is enabled. Set fake_upstream=false in the config for real data." || echo "Add a Bandcamp identity token later via the config or BANDCAMP_IDENTITY_TOKEN." )
EOF

  if [[ $VERIFY_FAILED == 1 ]]; then
    warn "One or more verification checks failed. Inspect the logs above."
    exit 1
  fi
  ok "Installation complete"
}
