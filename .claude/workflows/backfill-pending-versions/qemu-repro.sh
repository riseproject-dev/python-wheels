#!/usr/bin/env bash
# Run one bounded, package-scoped check in the pinned riscv64 porting image.
set -euo pipefail

image=${1:?usage: qemu-repro.sh IMAGE@sha256:DIGEST SCRIPT [--docker-socket]}
script=${2:?usage: qemu-repro.sh IMAGE@sha256:DIGEST SCRIPT [--docker-socket]}
socket_mode=${3:-}
case "$image" in *@sha256:*) ;; *) echo "image must be pinned by digest" >&2; exit 2 ;; esac
[[ $socket_mode == "" || $socket_mode == --docker-socket ]] || { echo "unknown option: $socket_mode" >&2; exit 2; }
[[ -f /proc/sys/fs/binfmt_misc/qemu-riscv64 ]] || { echo "qemu-riscv64 binfmt handler missing" >&2; exit 2; }
grep -q '^flags:.*F' /proc/sys/fs/binfmt_misc/qemu-riscv64 || { echo "qemu-riscv64 binfmt lacks the F flag" >&2; exit 2; }

root=$(git rev-parse --show-toplevel)
work=$(pwd -P)
scratch=${PW_SCRATCH:?PW_SCRATCH must be the iteration scratch directory}
out=${REPRO_OUT:?REPRO_OUT must be inside the iteration scratch directory}
[[ $scratch == /* ]] || { echo "PW_SCRATCH must be absolute" >&2; exit 2; }
case "$scratch" in "$root/.git/pw-scratch/backfill/"*) ;; *) echo "PW_SCRATCH is outside the backfill scratch root" >&2; exit 2 ;; esac
case "$out" in "$scratch"|"$scratch"/*) ;; *) echo "REPRO_OUT must be below PW_SCRATCH" >&2; exit 2 ;; esac
case "$script" in "$scratch"|"$scratch"/*) ;; *) echo "the reviewed script must be below PW_SCRATCH" >&2; exit 2 ;; esac
[[ -f $script ]] || { echo "reviewed script does not exist: $script" >&2; exit 2; }
mkdir -p "$out"

available=$(df -PB1 "$root" | awk 'NR==2 {print $4}')
used=$(df -P "$root" | awk 'NR==2 {gsub(/%/, "", $5); print $5}')
if ((used >= 85 || available < 107374182400)); then
  "$root/.claude/workflows/backfill-pending-versions/cleanup.sh" pressure "$PW_RUN_ID" || true
fi

container="pw-${PW_RUN_ID:?}-${PW_PACKAGE:?}-${PW_ITERATION:?}-repro"
docker_args=(
  --rm --init --platform linux/riscv64
  --name "$container"
  --label "pw.backfill.run=$PW_RUN_ID"
  --label "pw.backfill.package=$PW_PACKAGE"
  --label "pw.backfill.iteration=$PW_ITERATION"
  --memory "${REPRO_MEMORY:-8g}"
  --cpus "${REPRO_CPUS:-4}"
  --pids-limit "${REPRO_PIDS:-2048}"
  --mount "type=bind,src=$work,dst=$work"
  --mount "type=bind,src=$scratch,dst=$scratch"
  --workdir "$work"
  -e REPRO_OUT="$out"
)
if [[ $socket_mode == --docker-socket ]]; then
  [[ -S /var/run/docker.sock ]] || { echo "Docker socket is unavailable" >&2; exit 2; }
  docker_args+=(
    --mount "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock"
    --group-add "$(stat -c %g /var/run/docker.sock)"
  )
fi

{
  echo "source_sha=$(git -C "$work" rev-parse HEAD 2>/dev/null || echo unknown)"
  echo "image=$image"
  echo "qemu=$(sed -n 's/^interpreter //p' /proc/sys/fs/binfmt_misc/qemu-riscv64)"
  echo "script=$script sha256=$(sha256sum "$script" | cut -d' ' -f1)"
  echo "docker_socket=$([[ $socket_mode == --docker-socket ]] && echo true || echo false)"
  echo "started=$(date -u +%FT%TZ)"
} > "$out/provenance.txt"

set +e
timeout "${REPRO_TIMEOUT_SECONDS:-7200}" docker run "${docker_args[@]}" \
  "$image" bash -lc "uname -m; python3 --version; bash '$script'"
rc=$?
set -e
echo "exit=$rc finished=$(date -u +%FT%TZ) evidence=emulated-local" >> "$out/provenance.txt"

docker ps -aq --filter "name=^/${container}$" | xargs -r docker rm -f >/dev/null
"$root/.claude/workflows/backfill-pending-versions/cleanup.sh" measure "$PW_RUN_ID" >/dev/null || \
  "$root/.claude/workflows/backfill-pending-versions/cleanup.sh" pressure "$PW_RUN_ID" || true
exit "$rc"
