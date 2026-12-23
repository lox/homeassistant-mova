#!/usr/bin/env bash
set +x
set -eu
unset email password NODE_DEBUG NODE_DEBUG_NATIVE
if [[ ! -t 0 ]]; then
  echo 'Run this in a private interactive terminal.' >&2
  exit 1
fi
IFS= read -rs -p 'MOVAhome email (hidden): ' email
printf '\n'
IFS= read -rs -p 'MOVAhome password (hidden): ' password
printf '\n'
printf '%s\n%s\n' "$email" "$password" | node status.mjs
