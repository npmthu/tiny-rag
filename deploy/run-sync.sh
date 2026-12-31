#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname -- "$0")"
unset SYNC_IMAGE
if [[ $# -gt 1 || ( $# == 1 && $1 != --dry-run ) ]]; then
    echo 'Usage: run-sync.sh [--dry-run]' >&2
    exit 64
fi
exec 9>state/sync.lock
if ! flock -n 9; then
    echo '{"event":"sync_busy"}' >&2
    exit 75
fi

# Never republish an earlier report when startup fails or the container is killed.
if [[ -f artifacts/last-run.json ]]; then
    mv -fT artifacts/last-run.json artifacts/logs/previous.json
fi
job="knowledge-sync-job-$$"
trap 'docker stop --timeout 20 "$job" >/dev/null 2>&1 || true; exit 143' TERM INT
echo '{"event":"sync_started"}'
status=0
docker compose --env-file state/current.env -f compose.yaml run \
    --rm -T --no-deps --name "$job" sync "$@" >artifacts/logs/last-run.log || status=$?
trap - TERM INT
if [[ $# == 0 ]] && ! python3 publish_report.py; then
    echo '{"event":"report_unavailable"}' >&2
    if [[ $status == 0 ]]; then status=1; fi
fi
printf '{"event":"sync_finished","exit_code":%d}\n' "$status"
exit "$status"
