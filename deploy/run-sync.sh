#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname -- "$0")"
unset SYNC_IMAGE
if [[ $# -gt 1 || ( $# == 1 && $1 != --dry-run && $1 != --check ) ]]; then
    echo 'Usage: run-sync.sh [--check | --dry-run]' >&2
    exit 64
fi
exec 9>state/sync.lock
if ! flock -n 9; then
    echo '{"event":"sync_busy"}' >&2
    exit 75
fi

compose=(docker compose --env-file state/current.env -f compose.yaml)
if [[ ${1:-} == --check ]]; then
    # Exercise the selected image, actual mounts and resolved environment offline.
    # Never print Compose's resolved configuration or the contents of runtime.env.
    if [[ ! -w public || ! -w artifacts/logs ]] || ! "${compose[@]}" config --quiet 2>/dev/null; then
        echo 'Check the selected release, runtime.env and host directory permissions' >&2
        exit 1
    fi
    "${compose[@]}" -f - run --rm -T --no-deps --entrypoint python sync -c '
import json, os, sys, tempfile
from pathlib import Path

if os.getuid() != 10001 or Path.cwd() != Path("/data"):
    sys.exit("Unexpected container user or working directory")
if not os.getenv("API_KEY", "").strip():
    sys.exit("Missing API_KEY in runtime.env")
limit = os.getenv("ARTICLE_LIMIT", "").strip().lower()
try:
    if limit and limit != "all" and int(limit) <= 0:
        raise ValueError
except ValueError:
    sys.exit("Invalid ARTICLE_LIMIT in runtime.env")
for path in (".", "articles", "logs"):
    with tempfile.TemporaryFile(dir=path):
        pass
print(json.dumps({"event": "runtime_ready", "scope": "all" if limit == "all" else "limited"}))
' <<'YAML'
services:
  sync:
    network_mode: none
YAML
    exit 0
fi

job="knowledge-sync-job-$$"
trap 'docker stop --timeout 20 "$job" >/dev/null 2>&1 || true; exit 143' TERM INT
run=("${compose[@]}" run --rm -T --no-deps --name "$job")
if [[ ${1:-} == --dry-run ]]; then
    # Keep the preview report on tmpfs and give the scraper the same cache, read-only.
    "${run[@]}" --workdir /tmp -v "$PWD/artifacts/articles:/tmp/articles:ro" sync --dry-run
    exit 0
fi

# Never republish an earlier report when startup fails or the container is killed.
if [[ -f artifacts/last-run.json ]]; then
    mv -fT artifacts/last-run.json artifacts/logs/previous.json
fi
echo '{"event":"sync_started"}'
status=0
"${run[@]}" sync >artifacts/logs/last-run.log || status=$?
trap - TERM INT
if ! python3 publish_report.py; then
    echo '{"event":"report_unavailable"}' >&2
    if [[ $status == 0 ]]; then status=1; fi
fi
printf '{"event":"sync_finished","exit_code":%d}\n' "$status"
exit "$status"
