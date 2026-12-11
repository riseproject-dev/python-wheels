#!/usr/bin/env bash
# Usage: run-status.sh <run-id>...
# Prints one JSON array of {"id", "status"} for GitHub Actions runs in
# riseproject-dev/python-wheels. A run whose status cannot be read gets the
# status "unknown".
set -u
first=1
printf '['
for id in "$@"; do
  case "$id" in ''|*[!0-9]*) continue ;; esac
  status=$(gh api "repos/riseproject-dev/python-wheels/actions/runs/$id" -q .status 2>/dev/null) || status=unknown
  [ -n "$status" ] || status=unknown
  [ $first = 1 ] || printf ','
  first=0
  printf '{"id":"%s","status":"%s"}' "$id" "$status"
done
printf ']\n'
