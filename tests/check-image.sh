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
