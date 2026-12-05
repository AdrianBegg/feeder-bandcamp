#!/usr/bin/env bash
# Shared UI, validation, logging and state helpers for the Bandcamp Feeder installer.

if [[ -t 1 ]]; then
  C_RESET=$'\033[0m'
  C_BOLD=$'\033[1m'
  C_DIM=$'\033[2m'
  C_RED=$'\033[31m'
  C_GREEN=$'\033[32m'
  C_YELLOW=$'\033[33m'
  C_BLUE=$'\033[34m'
else
  C_RESET=""; C_BOLD=""; C_DIM=""; C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""
fi

STEP=0
CONFIG_BASE="${XDG_CONFIG_HOME:-${HOME:-/tmp}/.config}"
DATA_BASE="${XDG_DATA_HOME:-${HOME:-/tmp}/.local/share}"
STATE_DIR="$CONFIG_BASE/bandcamp-feeder"
if [[ -d $CONFIG_BASE/feeder && ! -d $STATE_DIR ]]; then
  # Preserve answers from pre-rename installs.
  STATE_DIR="$CONFIG_BASE/feeder"
fi
STATE_FILE="${STATE_FILE:-$STATE_DIR/installer.env}"
DEFAULT_DATA_DIR="/data"
if [[ -d /data ]]; then
  [[ -w /data ]] || DEFAULT_DATA_DIR="$DATA_BASE/bandcamp-feeder"
elif [[ ! -w / ]]; then
  # The user cannot create /data, so keep the database under their home.
  DEFAULT_DATA_DIR="$DATA_BASE/bandcamp-feeder"
fi
if [[ ! -e $DEFAULT_DATA_DIR && -d $DATA_BASE/feeder ]]; then
  # Preserve the pre-rename data directory.
  DEFAULT_DATA_DIR="$DATA_BASE/feeder"
fi

banner() {
  cat <<'BANNER'
──────────────────────────────────────────────────────────────
  Bandcamp Feeder — guided installer
  Bandcamp discovery feeds + OpenSubsonic mixtape
──────────────────────────────────────────────────────────────
BANNER
}

step() {
  STEP=$((STEP + 1))
  printf '\n%s[%d] %s%s\n' "$C_BOLD$C_BLUE" "$STEP" "$*" "$C_RESET"
}

info()  { printf '%s→%s %s\n' "$C_BLUE" "$C_RESET" "$*"; }
ok()    { printf '%s✓%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn()  { printf '%s!%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
error() { printf '%s✗%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; }

die() {
  error "$*"
  exit 1
}

require_tty() {
  [[ -t 0 ]] || die "This installer is interactive. Run it from a terminal (or pass all options)."
}

init_log() {
  LOG_DIR="${FEEDER_LOG_DIR:-$ROOT_DIR/logs}"
  if ! mkdir -p "$LOG_DIR" 2>/dev/null; then
    LOG_DIR="${XDG_STATE_HOME:-${HOME:-/tmp}/.local/state}/bandcamp-feeder/logs"
    mkdir -p "$LOG_DIR"
  fi
  LOG_FILE="$LOG_DIR/install-$(date +%Y%m%d-%H%M%S).log"
  (umask 077 && : > "$LOG_FILE")
  # Redact first, then tee: the file on disk must never contain a secret.
  # Prompts bypass this pipe and go straight to /dev/tty (see below), so they
  # stay visible even though stdout is no longer a terminal.
  exec > >(redact_stream | tee -a "$LOG_FILE") 2>&1
  info "Logging to $LOG_FILE"
}

on_error() {
  local code=$? line=${1:-?}
  set +e
  error "Installer failed at line $line (exit $code)."
  [[ -n ${LOG_FILE:-} ]] && error "Log: $LOG_FILE"
  error "Fix the cause and re-run ./install.sh — completed stages are safe to repeat."
  exit "$code"
}

cleanup() {
  return 0
}

# Prompts must not travel through the log pipe: sed would hold a prompt that
# has no trailing newline, which looks like a freeze. Write prompts straight to
# the controlling terminal and read the answer from stdin.
prompt_out() {
  if ( : >/dev/tty ) 2>/dev/null; then
    printf '%s' /dev/tty
  else
    printf '%s' /dev/stderr
  fi
}

# prompt VAR "Label" ["default"]
prompt() {
  local _prompt_var=$1 _prompt_label=$2 _prompt_default=${3-} _prompt_value
  local _prompt_dest
  _prompt_dest=$(prompt_out)
  if [[ -n $_prompt_default ]]; then
    printf '%s%s%s [%s]: ' "$C_BOLD" "$_prompt_label" "$C_RESET" "$_prompt_default" >"$_prompt_dest"
    read -r _prompt_value || die "Input closed"
    # Pasted values often carry a CR from a CRLF clipboard; it is never part
    # of a host, port, city, or username.
    _prompt_value=${_prompt_value//$'\r'/}
    _prompt_value=${_prompt_value:-$_prompt_default}
  else
    printf '%s%s%s: ' "$C_BOLD" "$_prompt_label" "$C_RESET" >"$_prompt_dest"
    read -r _prompt_value || die "Input closed"
    _prompt_value=${_prompt_value//$'\r'/}
  fi
  printf -v "$_prompt_var" '%s' "$_prompt_value"
}

prompt_required() {
  local _req_var=$1 _req_label=$2 _req_value=""
  while [[ -z $_req_value ]]; do
    prompt _req_value "$_req_label"
    [[ -n $_req_value ]] || warn "This value is required."
  done
  printf -v "$_req_var" '%s' "$_req_value"
}

# prompt_secret VAR "Label" — empty input is allowed.
prompt_secret() {
  local _secret_var=$1 _secret_label=$2 _secret_value
  local _secret_dest
  _secret_dest=$(prompt_out)
  printf '%s%s%s: ' "$C_BOLD" "$_secret_label" "$C_RESET" >"$_secret_dest"
  read -r -s _secret_value || die "Input closed"
  # A pasted cookie can end with CRLF; the CR must not reach config.toml.
  _secret_value=${_secret_value//$'\r'/}
  printf '\n' >"$_secret_dest"
  printf -v "$_secret_var" '%s' "$_secret_value"
}

confirm() {
  local answer _confirm_dest
  _confirm_dest=$(prompt_out)
  printf '%s%s%s [y/N]: ' "$C_BOLD" "$1" "$C_RESET" >"$_confirm_dest"
  read -r answer || return 1
  answer=${answer//$'\r'/}
  [[ ${answer,,} == y || ${answer,,} == yes ]]
}

validate_host() {
  [[ $1 =~ ^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$ ]]
}

validate_port() {
  [[ $1 =~ ^[0-9]+$ ]] && ((10#$1 >= 1 && 10#$1 <= 65535))
}

validate_abs_path() {
  [[ $1 =~ ^/[A-Za-z0-9._/-]+$ ]] && [[ $1 != / ]]
}

random_password() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 16
  else
    python3 -c 'import secrets; print(secrets.token_hex(16))'
  fi
}

port_in_use() {
  local port=$1
  if command -v ss >/dev/null 2>&1; then
    ss -ltn 2>/dev/null | awk -v p=":${port}$" '$4 ~ p {found=1} END {exit found?0:1}'
  else
    python3 - "$port" <<'PY'
import socket, sys
s = socket.socket()
s.settimeout(0.3)
try:
    s.bind(("127.0.0.1", int(sys.argv[1])))
except OSError:
    sys.exit(0)
finally:
    s.close()
sys.exit(1)
PY
  fi
}

toml_escape() {
  local value=$1
  # A CRLF paste or a Windows-edited state file can leave a carriage return in
  # a value. TOML forbids bare control characters, so strip CR and any other
  # C0 controls (tab and newline are escaped below).
  value=${value//$'\r'/}
  value=${value//\\/\\\\}
  value=${value//\"/\\\"}
  value=${value//$'\n'/\\n}
  value=${value//$'\t'/\\t}
  value=$(printf '%s' "$value" | LC_ALL=C tr -d '\000-\010\013\014\016-\037\177')
  printf '%s' "$value"
}

save_state() {
  local old_umask
  old_umask=$(umask)
  umask 077
  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  {
    _save_kv MODE
    _save_kv DATA_DIR
    _save_kv HOST
    _save_kv PORT
    _save_kv CITY
    _save_kv COUNTRY
    _save_kv SUBSONIC_USER
    _save_kv INSTALL_SYSTEMD
    _save_kv FAKE_UPSTREAM
  } >"$STATE_FILE"
  umask "$old_umask"
  chmod 600 "$STATE_FILE"
  ok "Cached non-secret answers in $STATE_FILE"
}

_save_kv() {
  local key=$1 value=${!1-}
  value=${value//$'\r'/}
  if [[ -n $value ]]; then
    printf '%s=%s\n' "$key" "$value"
  fi
  return 0
}

load_state() {
  [[ -f ${STATE_FILE:-} ]] || return 0
  local key value
  while IFS='=' read -r key value || [[ -n $key ]]; do
    key=${key//$'\r'/}
    value=${value//$'\r'/}
    case $key in
      MODE | DATA_DIR | HOST | PORT | CITY | COUNTRY | SUBSONIC_USER | INSTALL_SYSTEMD | FAKE_UPSTREAM)
        [[ -n ${!key:-} ]] || printf -v "$key" '%s' "$value"
        ;;
    esac
  done <"$STATE_FILE"
  return 0
}
