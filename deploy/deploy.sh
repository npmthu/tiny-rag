#!/usr/bin/env bash
# Install alongside compose.yaml. The forced SSH command only reads SHA + digest.
set -euo pipefail
umask 077
cd "$(dirname -- "$0")"
unset SYNC_IMAGE
exec 9>state/deploy.lock
flock -w 60 9

repository=$(<repository)
[[ $repository =~ ^ghcr\.io/[a-z0-9._-]+/[a-z0-9._-]+$ ]] || exit 64
if [[ $# == 1 && $1 == --rollback ]]; then
    revision=$(sed -n 's/^SYNC_REVISION=//p' state/previous.env)
    image=$(sed -n 's/^SYNC_IMAGE=//p' state/previous.env)
    digest=${image#*@}
    [[ $image == "$repository@$digest" ]] || exit 64
elif [[ $# == 0 ]]; then
    read -r revision digest
else
    exit 64
fi
[[ $revision =~ ^[0-9a-f]{40}$ && $digest =~ ^sha256:[0-9a-f]{64}$ ]] || exit 64
image="$repository@$digest"

if [[ $# == 0 ]] || ! docker image inspect "$image" >/dev/null 2>&1; then
    docker pull "$image"
fi
actual=$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }} {{.Config.User}}' "$image")
if [[ $actual != "$revision 10001:10001" ]]; then
    echo 'Unexpected image revision or runtime user' >&2
    exit 1
fi
# Import dependencies without running the CLI, mounting data or supplying secrets.
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --workdir /app --entrypoint python "$image" -c 'import main'

candidate=$(mktemp state/candidate.XXXXXXXX)
trap 'rm -f -- "$candidate" state/previous.tmp' EXIT
printf 'SYNC_IMAGE=%s\nSYNC_REVISION=%s\n' "$image" "$revision" >"$candidate"
docker compose --env-file "$candidate" -f compose.yaml config --quiet --no-env-resolution
if cmp -s "$candidate" state/current.env; then
    echo 'Release already selected'
    exit 0
fi
if [[ -f state/current.env ]]; then
    cp state/current.env state/previous.tmp
    mv -fT state/previous.tmp state/previous.env
fi
mv -fT "$candidate" state/current.env
printf 'Selected %s for the next run\n' "$revision"
