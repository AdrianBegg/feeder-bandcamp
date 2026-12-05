#!/usr/bin/env bash
# Redacts secrets from installer logs and terminal output.
#
# The installer writes a full transcript to logs/install-*.log. Everything that
# could identify the user upstream must be masked there, while the terminal
# still shows the interactive prompts.
#
# This runs in a pipeline, so it must not block-buffer: `sed -u` is used where
# available, otherwise log lines would only appear when sed's buffer fills.

redact_stream() {
  local -a rules=(
    -e 's/(identity_token[[:space:]]*=[[:space:]]*)"[^"]*"/\1"<redacted>"/g'
    -e 's/(identity_token[[:space:]]*=[[:space:]]*)[^[:space:]]+/\1<redacted>/g'
    -e 's/(password[[:space:]]*=[[:space:]]*)"[^"]*"/\1"<redacted>"/g'
    -e 's/(password[[:space:]]*=[[:space:]]*)[^[:space:]]+/\1<redacted>/g'
    -e 's/(BANDCAMP_IDENTITY_TOKEN[=:][[:space:]]*)[^[:space:]]+/\1<redacted>/g'
    -e 's/(SUBSONIC_PASSWORD[=:][[:space:]]*)[^[:space:]]+/\1<redacted>/g'
    -e 's/(Subsonic pass:).*/\1 <redacted>/g'
    -e 's/(Cookie:[[:space:]]*identity=)[^[:space:]]+/\1<redacted>/g'
  )

  if printf '' | sed -u -e 's/x/x/' >/dev/null 2>&1; then
    sed -u -E "${rules[@]}"
  else
    sed -E "${rules[@]}"
  fi
}
