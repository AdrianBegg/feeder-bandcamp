#!/usr/bin/env bash
# Guided installer for Bandcamp Feeder.
#
# Interactive by default. Every answer that is not a secret is cached in
# ${XDG_CONFIG_HOME:-~/.config}/bandcamp-feeder/installer.env so a re-run only needs the
# secrets that are not already stored in the generated config.
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
export ROOT_DIR

# Secrets may come from the environment, but they are captured separately so an
# explicit flag always wins and the values never end up in the state file.
SUBSONIC_PASSWORD_ENV="${SUBSONIC_PASSWORD:-}"
BANDCAMP_IDENTITY_TOKEN_ENV="${BANDCAMP_IDENTITY_TOKEN:-}"

# shellcheck source=lib/common.sh
source "$ROOT_DIR/lib/common.sh"
# shellcheck source=lib/redact.sh
source "$ROOT_DIR/lib/redact.sh"
# shellcheck source=lib/stages.sh
source "$ROOT_DIR/lib/stages.sh"

trap 'on_error $LINENO' ERR
trap cleanup EXIT

main() {
  parse_args "$@"

  if [[ ${RECONFIGURE:-0} != 1 ]]; then
    load_state
    if [[ -n ${MODE:-} ]]; then MODE_SET=1; fi
    if [[ -n ${FAKE_UPSTREAM:-} ]]; then FAKE_SET=1; fi
    if [[ -n ${CITY:-} ]]; then CITY_SET=1; fi
    if [[ -n ${COUNTRY:-} ]]; then COUNTRY_SET=1; fi
  fi

  init_log
  banner
  collect_inputs
  save_state
  stage_preflight
  if [[ $MODE == local ]]; then
    stage_uv
  fi
  stage_config
  if [[ $MODE == local ]]; then
    stage_local
  else
    stage_container
  fi
  stage_verify
  stage_summary
}

main "$@"
