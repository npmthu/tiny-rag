#!/usr/bin/env bash
# Exercise the real entry point with neither a key nor network access.
set -euo pipefail
image=${1:?Supply a local image tag}
docker run --rm --network none --read-only "$image" --help
docker run --rm --network none --entrypoint python "$image" -c '
import os, sys
from pathlib import Path
assert sys.version_info[:2] == (3, 12)
assert os.getuid() == 10001
assert "API_KEY" not in os.environ
assert not Path("/app/.env").exists()
for name in (".", "articles", "logs"):
    (Path(name) / "write-test").touch()
'
status=0
report=$(docker run --rm --network none "$image") || status=$?
[[ $status == 1 ]]
python3 -c '
import json, sys
result = json.load(sys.stdin)
assert result["status"] == "incomplete" and result["error"] == "missing_api_key"
' <<<"$report"
echo 'Offline image checks passed'

# Rehearse the VPS wrapper in a private, disposable installation. Only its
# empty bind mount needs to be writable by container UID 10001.
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage"/{public,state}
install -d -m 0777 "$stage"/artifacts{,/articles,/logs}
cp deploy/run-sync.sh "$stage/"
sed -e 's/^name: knowledge-sync$/name: knowledge-sync-smoke-'"$$"'/' \
    -e '/^  sync:$/a\    network_mode: none' \
    -e '/create_host_path: false/a\          selinux: Z' compose.yaml >"$stage/compose.yaml"
printf 'SYNC_IMAGE=%s\n' "$image" >"$stage/state/current.env"
printf 'API_KEY=offline-test\nARTICLE_LIMIT=all\n' >"$stage/runtime.env"
printf 'prior run\n' >"$stage/artifacts/last-run.json"
ready=$(bash "$stage/run-sync.sh" --check)
python3 -c 'import json, sys; assert json.load(sys.stdin)["scope"] == "all"' <<<"$ready"

# Force a local validation failure before any discovery or SDK initialization.
printf 'API_KEY=\n' >"$stage/runtime.env"
status=0
preview=$(bash "$stage/run-sync.sh" --dry-run) || status=$?
[[ $status == 1 ]]
python3 -c '
import json, sys
result = json.load(sys.stdin)
assert result["dry_run"] and result["error"] == "missing_api_key"
' <<<"$preview"
grep -qx 'prior run' "$stage/artifacts/last-run.json"
[[ ! -e "$stage/public/last-run.json" ]]
echo 'Offline Compose checks passed'
