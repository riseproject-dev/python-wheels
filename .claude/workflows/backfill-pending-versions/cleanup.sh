#!/usr/bin/env bash
set -euo pipefail

ROOT=$(git rev-parse --show-toplevel)
MODE=${1:?usage: cleanup.sh measure|iteration|pressure RUN_ID [PACKAGE ITERATION]}
RUN_ID=${2:-}
STATE_ROOT="$ROOT/.git/pw-scratch/backfill/$RUN_ID"
LOCK_ROOT="$ROOT/.git/pw-locks/backfill-$RUN_ID"
mkdir -p "$LOCK_ROOT"

measure() {
  local available used scratch worktrees
  available=$(df -PB1 "$ROOT" | awk 'NR==2 {print $4}')
  used=$(df -P "$ROOT" | awk 'NR==2 {gsub(/%/, "", $5); print $5}')
  scratch=$(du -sb "$STATE_ROOT" 2>/dev/null | awk '{print $1}' || true)
  worktrees=$(du -sb "$ROOT/.claude/worktrees/backfill/$RUN_ID" 2>/dev/null | awk '{print $1}' || true)
  printf '{"availableBytes":%s,"usedPercent":%s,"scratchBytes":%s,"worktreeBytes":%s}\n' \
    "$available" "$used" "${scratch:-0}" "${worktrees:-0}"
  (( used < 85 && available >= 107374182400 ))
}

cleanup_manifest() {
  local manifest=$1 package iteration worktree scratch image
  package=$(jq -r '.package' "$manifest")
  iteration=$(jq -r '.iteration' "$manifest")
  worktree=$(jq -r '.worktree // empty' "$manifest")
  scratch=$(dirname "$manifest")

  docker ps -aq --filter "label=pw.backfill.run=$RUN_ID" \
    --filter "label=pw.backfill.package=$package" \
    --filter "label=pw.backfill.iteration=$iteration" | xargs -r docker rm -f >/dev/null
  docker volume ls -q --filter "label=pw.backfill.run=$RUN_ID" \
    --filter "label=pw.backfill.package=$package" \
    --filter "label=pw.backfill.iteration=$iteration" | xargs -r docker volume rm >/dev/null
  docker image ls -q --filter "label=pw.backfill.run=$RUN_ID" \
    --filter "label=pw.backfill.package=$package" \
    --filter "label=pw.backfill.iteration=$iteration" | sort -u | xargs -r docker image rm >/dev/null || true
  while IFS= read -r image; do docker image rm "$image" >/dev/null 2>&1 || true; done \
    < <(jq -r '.resources.images[]? | select(.owned == true) | .ref // .id' "$manifest")

  if [[ -n $worktree ]]; then
    case "$worktree" in "$ROOT/.claude/worktrees/backfill/$RUN_ID/"*) git -C "$ROOT" worktree remove --force "$worktree" 2>/dev/null || rm -rf -- "$worktree" ;; esac
  fi
  rm -rf -- "$scratch"
  git -C "$ROOT" worktree prune
}

case "$MODE" in
  measure)
    measure
    ;;
  iteration)
    package=${3:?package required}
    iteration=${4:?iteration required}
    manifest="$STATE_ROOT/$package/$iteration/manifest.json"
    [[ -f $manifest ]] && cleanup_manifest "$manifest"
    measure || true
    ;;
  pressure)
    exec 9>"$LOCK_ROOT/disk-cleanup.lock"
    flock 9
    now=$(date +%s)
    while IFS= read -r manifest; do
      state=$(jq -r '.state // "active"' "$manifest" 2>/dev/null || echo active)
      updated=$(jq -r '.updatedEpoch // 0' "$manifest" 2>/dev/null || echo 0)
      if [[ $state == complete || $state == failed || $state == cancelled ]] || ((updated > 0 && now - updated > 86400)); then
        cleanup_manifest "$manifest"
      fi
    done < <(find "$STATE_ROOT" -mindepth 3 -maxdepth 3 -name manifest.json -type f 2>/dev/null)
    docker system df
    measure
    ;;
  *)
    echo "unknown mode: $MODE" >&2
    exit 2
    ;;
esac
