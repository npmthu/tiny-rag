# Knowledge sync on Ubuntu

Deployment selects an image for the **next** run. It does not start ingestion or
enable systemd. Use the same Gemini project as the completed local ingestion.
The existing store is sufficient for recovery on a fresh VPS. There is no
article cache or synchronization database to transfer. Avoid concurrent local
and VPS runs because the host lock coordinates jobs on one machine only.

## Build and check locally

```bash
docker build -t knowledge-sync:local .
bash tests/check-image.sh knowledge-sync:local
SYNC_IMAGE=knowledge-sync:local docker compose --env-file /dev/null -f compose.yaml config --quiet --no-env-resolution
```

The smoke test uses disabled networking and no real credentials. It also
checks the Compose wrapper in a disposable directory. The image starts
`main.py` once. Its working directory is `/data`, writable by UID and GID 10001.
For a **live** standalone run on a configured host, Docker accepts
`docker run --rm -e API_KEY=... knowledge-sync:local`. Prefer
`docker run --rm -e API_KEY knowledge-sync:local` with the key already exported
to keep its value out of shell history. Both commands use the 30-article default
and discard the container's files. Use the locked service below for production.

## Bootstrap the VPS once

Use an amd64 Ubuntu 24.04 host with Python 3.12, Bash, util-linux (`flock`),
tzdata, systemd, OpenSSH, [Docker Engine and the Compose plugin](https://docs.docker.com/engine/install/ubuntu/).
Check `docker compose config --help` includes `--no-env-resolution`. Allow outbound
HTTPS to GHCR, the help center and Gemini. No additional listening port is needed.
Keep existing Docker, proxy, SSH and firewall settings intact.

Use an administrator account for installation. Stage only `compose.yaml` and
the files in `deploy/` on the host. Run these commands from that staging directory.
Check that UID and GID 10001 and the account name are available first. The
[Docker group grants root-level privileges](https://docs.docker.com/engine/install/linux-postinstall/).
Reserve this account and its SSH key for this job.

```bash
sudo groupadd --gid 10001 knowledge-sync
sudo useradd --create-home --uid 10001 --gid knowledge-sync --groups docker --shell /bin/bash knowledge-sync
base=/opt/knowledge-sync
sudo install -d -m 0755 "$base"
sudo install -m 0755 deploy/deploy.sh deploy/run-sync.sh "$base/"
sudo install -m 0644 compose.yaml deploy/publish_report.py "$base/"
sudo install -d -o knowledge-sync -g knowledge-sync -m 0700 "$base"/{state,artifacts,artifacts/articles,artifacts/logs}
sudo install -d -o knowledge-sync -g knowledge-sync -m 0755 "$base/public"
sudo touch "$base/runtime.env"
sudo chown root:knowledge-sync "$base/runtime.env"
sudo chmod 0640 "$base/runtime.env"
sudoedit "$base/runtime.env"
```

Set these entries in the VPS file. Supply the key for the same Gemini project
as the initial ingestion. Use `ARTICLE_LIMIT=30` for the pilot, or omit it for
the same default. The full daily corpus requires the explicit value below.

```dotenv
API_KEY=replace-on-the-vps
ARTICLE_LIMIT=all
```

Set the allowed registry repository in lowercase, replacing `owner/repo`.
For private images, sign in as the service account and paste a dedicated
[classic token with read:packages](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
at the password prompt. Grant its owner read access to the package. Protect
the account's Docker configuration or use a credential helper. Public images
can skip login.

```bash
printf '%s\n' ghcr.io/owner/repo | sudo tee /opt/knowledge-sync/repository
sudo -u knowledge-sync -H docker login ghcr.io --username GITHUB_USERNAME
```

## SSH and GitHub Actions

Generate a dedicated Ed25519 deploy key on a trusted administrator machine.
The workflow expects an unencrypted private key in a protected GitHub
`production` environment. Put only its public key on the VPS. Create
`/home/knowledge-sync/.ssh` with mode 0700 and `authorized_keys` with mode 0600,
owned by `knowledge-sync`. Append this restricted entry with the real public key.

```text
restrict,command="/opt/knowledge-sync/deploy.sh" ssh-ed25519 PUBLIC_KEY knowledge-sync
```

Read the host key through the trusted VPS provider console with
`sudo cat /etc/ssh/ssh_host_ed25519_key.pub`. Verify its fingerprint with
`sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. Build the known-hosts
line using that public key and the exact hostname used by the runner.
Never trust an unverified scan inside CI.

| Production setting | Kind | Value |
| --- | --- | --- |
| `VPS_HOST` | Variable | DNS hostname or IPv4 address |
| `VPS_PORT` | Optional variable | SSH port, defaults to 22 |
| `VPS_SSH_PRIVATE_KEY` | Secret | Complete dedicated private key including header and footer |
| `VPS_KNOWN_HOSTS` | Secret | `host.example ssh-ed25519 BASE64_KEY` or `[host.example]:2222 ssh-ed25519 BASE64_KEY` |

Restrict the environment to `main` and protect that branch. Allow the
repository's automatic `GITHUB_TOKEN` to write its GHCR package. Link the
repository or grant it Actions access if the package already exists.
Keep Gemini credentials out of GitHub and the Docker build.

**First release.** Check `git branch -vv` and the repository's default branch
in GitHub. A push to `master` runs CI only. The deployment workflow must be
present on the GitHub default branch. Establish `main` as the protected
production branch and merge the reviewed changes there for the first release.
Include `diagnostics.py`, which the image imports at startup.

CI runs on pushes and pull requests. A [successful CI run](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)
for a same-repository push to `main` publishes `ghcr.io/owner/repo:<full-commit-sha>`.
The SSH job checks that the commit is still current. It sends only the commit
and image digest. The VPS pulls by digest, verifies revision and runtime user,
imports the application offline, validates Compose and atomically replaces
`state/current.env`. The previous selection stays in `state/previous.env`.
Host scripts, units and Compose configuration are administered separately.
Reinstall changed host files from a reviewed revision before deploying an
image that needs them.

## Install systemd units without starting them

```bash
sudo install -m 0644 deploy/knowledge-sync.{service,timer} /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/knowledge-sync.{service,timer}
sudo systemctl daemon-reload
systemd-analyze calendar '*-*-* 01:17:00 Asia/Ho_Chi_Minh'
systemctl is-enabled knowledge-sync.timer
```

Expect `disabled` on a fresh installation. The service uses a four-hour
timeout for the one-shot command. To change it, use
`sudo systemctl edit knowledge-sync.service` with a drop-in like this.

```ini
[Service]
TimeoutStartSec=6h
```

## Run and inspect

After selecting a release, validate the actual image, environment and mounted
directories offline. The check runs Python with networking disabled, tests
non-root writes with temporary files and prints the scope. It never invokes
`main.py` or writes a run report.

```bash
cd /opt/knowledge-sync
sudo -u knowledge-sync -H cat state/current.env
sudo -u knowledge-sync -H ./run-sync.sh --check
```

Expect `runtime_ready` with scope `all` for production. A limited scope
indicates the pilot setting. This checks key presence only.

The **live preview** below makes read requests to Gemini and prints its JSON
plan. It writes its temporary report to tmpfs and reads the article cache
through a read-only mount. The last private and public reports are preserved.
Direct wrapper calls take the same lock but run outside systemd's timeout.

```bash
sudo -u knowledge-sync -H ./run-sync.sh --dry-run
```

With the original source content, expect 404 skips, 1,309 application chunks
and zero planned uploads or cleanup candidates. New or changed articles can
alter this plan. If the preview proposes uploading the entire corpus, verify
the project and dedicated store before proceeding. A live run can create a
store if the configured project has no matching store.

For a **live synchronization** after reviewing the plan, use the timed service.

```bash
sudo systemctl start --no-block knowledge-sync.service
sudo journalctl -fu knowledge-sync.service -o cat
```

Inspect a completed run with these commands.

```bash
systemctl show knowledge-sync.service -p Result -p ExecMainStatus
sudo journalctl -u knowledge-sync.service --since today -o cat
cat /opt/knowledge-sync/public/last-run.json
```

The wrapper uses a nonblocking host lock and exits 75 if busy. Compose passes
through the application exit code. A publication failure also fails an otherwise
successful run. Journald records start, batch progress, the compact JSON summary
and exit code. Locally, watch stderr for JSON events. Stdout and the public
report keep their existing formats.

Each `batch_progress` event counts completed indexing operations. Verification
against the refreshed ACTIVE inventory happens later. Remaining work includes
unconfirmed and unattempted uploads. Throughput and UTC completion estimates
cover the upload phase only. A stopped batch has no ETA. On errors, private
events include the exception type and available status, operation and timing
fields. Retry counts cover application attempts beyond the first. An
`inventory_observation` shows what the final inventory contained for an
attempted upload that could not be verified.

Private files remain in `artifacts/`, including the cache, original JSON and
`logs/last-run.log`.
If startup fails, the report is malformed or a run is killed, check the public
timestamp for staleness and inspect the journal before retrying.

**Activate only after a successful manual run and explicit approval.** The
persistent timer runs daily at 01:17 in Asia/Ho_Chi_Minh and can catch up
immediately after downtime.

```bash
sudo systemctl enable --now knowledge-sync.timer
systemctl list-timers knowledge-sync.timer
```

To pause future runs, use `sudo systemctl disable --now knowledge-sync.timer`.
Leave an in-progress service alone.

## Serve only the public report

In an existing HTTPS Nginx server block, use a single exact path. Check for
an existing route first. For a containerized proxy, mount only the `public`
directory read-only and adjust the alias to its path inside the proxy.

```nginx
location = /last-run.json {
    alias /opt/knowledge-sync/public/last-run.json;
    default_type application/json;
    add_header Cache-Control "no-store" always;
    limit_except GET { deny all; }
}
```

Keep the existing TLS configuration and security headers. Validate with
`sudo nginx -t` before a coordinated graceful reload. Verify with
`curl -fsS https://your-host.example/last-run.json` while signed out. Expect
404 before the first published report. Never serve the installation root,
raw logs, runtime configuration, Docker socket or an administration endpoint.
Only the normalized timestamp, status, duration and explicit counters are
published. Embedded chunk counts are estimates.

## Roll back

Keep the previous image available locally or in GHCR. After two distinct
releases, an administrator can revalidate and atomically swap the selections.

```bash
cd /opt/knowledge-sync
sudo -u knowledge-sync -H ./deploy.sh --rollback
sudo -u knowledge-sync -H cat state/current.env
```

This affects the next container only. It leaves active jobs, Gemini documents,
credentials and host configuration alone. Restore matching host files separately
if an infrastructure revision changed them.
