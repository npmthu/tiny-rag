"""Exercise the Ubuntu wrappers in a temporary installation with a fake Docker CLI."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.publish_report import public_summary
from executor import RunReport

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
FIRST = "a" * 40
SECOND = "b" * 40


def sample_report():
    return {
        **RunReport(failed=1).summary(),
        "timestamp": "2026-12-31T01:10:21+00:00",
        "duration_seconds": 7.5,
        "error": "private request details",
        "new_field": {"API_KEY": "private"},
    }


@pytest.fixture
def install(tmp_path):
    for name in ("deploy.sh", "run-sync.sh", "publish_report.py"):
        shutil.copy(DEPLOY / name, tmp_path)
    for name in ("artifacts/logs", "public", "state"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "repository").write_text("ghcr.io/example/project\n")
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/bash
set -eu
echo "$*" >> commands
case "$1" in
  pull) exit "${PULL_EXIT:-0}" ;;
  image) echo "$LABEL 10001:10001" ;;
  run) [[ "$*" == *"--network none"*"import main" ]] ;;
  compose)
    if [[ "$*" == *" config "* ]]; then exit "${CONFIG_EXIT:-0}"; fi
    [[ "$*" == *" run --rm "* ]]
    if [[ "$*" == *"--entrypoint python"* ]]; then
        grep -q 'network_mode: none'
        exit 0
    fi
    if [[ "$*" == *"--dry-run"* ]]; then
        [[ "$*" == *"--workdir /tmp"*"/tmp/articles:ro"* ]]
        cat fixture.json
        exit "${APP_EXIT:-0}"
    fi
    if [[ -f fixture.json ]]; then cp fixture.json artifacts/last-run.json; fi
    exit "${APP_EXIT:-0}" ;;
  *) exit 88 ;;
esac
"""
    )
    docker.chmod(0o755)

    def run(*args, line="", **env):
        return subprocess.run(
            ["bash", *args],
            cwd=tmp_path,
            env={
                "PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.defpath}",
                **env,
            },
            input=line,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    return run


def release(install, sha, **env):
    return install(
        "deploy.sh",
        line=f"{sha} sha256:{sha[0] * 64}\n",
        LABEL=env.pop("LABEL", sha),
        **env,
    )


def test_release_switch_and_rollback_never_launch_ingestion(install, tmp_path):
    current = tmp_path / "state/current.env"
    previous = tmp_path / "state/previous.env"
    assert release(install, FIRST).returncode == 0
    initial = current.read_text()
    assert "ghcr.io/example/project@sha256:" + "a" * 64 in initial
    assert release(install, SECOND).returncode == 0
    assert release(install, SECOND).returncode == 0
    assert previous.read_text() == initial
    assert install("deploy.sh", "--rollback", LABEL=FIRST).returncode == 0
    assert current.read_text() == initial and SECOND in previous.read_text()
    commands = (tmp_path / "commands").read_text()
    assert " run --rm " not in commands and "runtime.env" not in commands


@pytest.mark.parametrize(
    "failure", [{"PULL_EXIT": "1"}, {"LABEL": FIRST}, {"CONFIG_EXIT": "1"}]
)
def test_failed_validation_preserves_release(install, tmp_path, failure):
    assert release(install, FIRST).returncode == 0
    assert release(install, SECOND, **failure).returncode != 0
    assert FIRST in (tmp_path / "state/current.env").read_text()
    assert not (tmp_path / "state/previous.env").exists()


def test_malformed_release_input_rejected_before_docker(install, tmp_path):
    assert install("deploy.sh", line=f"{FIRST} latest\n").returncode != 0
    assert not (tmp_path / "commands").exists()


def test_busy_run_never_calls_compose(install, tmp_path):
    with (tmp_path / "state/sync.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert install("run-sync.sh").returncode == 75
    assert not (tmp_path / "commands").exists()


@pytest.mark.parametrize("code", [0, 1, 42])
def test_wrapper_preserves_exit_code_and_publishes_safe_json(install, tmp_path, code):
    report = sample_report()
    if code == 0:
        report.update(status="success", failed=0)
    (tmp_path / "fixture.json").write_text(json.dumps(report))
    result = install("run-sync.sh", APP_EXIT=str(code))
    assert result.returncode == code
    public = tmp_path / "public/last-run.json"
    assert public.stat().st_mode & 0o777 == 0o644
    assert "private" not in public.read_text() + result.stdout + result.stderr
    assert json.loads(public.read_text()) == public_summary(report)
    assert json.loads(result.stdout.splitlines()[1])["status"] == report["status"]


def test_preflight_checks_compose_without_ingestion_or_publication(install, tmp_path):
    assert install("run-sync.sh", "--check", CONFIG_EXIT="1").returncode == 1
    assert "run --rm" not in (tmp_path / "commands").read_text()
    assert install("run-sync.sh", "--check").returncode == 0
    assert "--entrypoint python" in (tmp_path / "commands").read_text()
    assert not (tmp_path / "public/last-run.json").exists()
    assert not (tmp_path / "artifacts/logs/last-run.log").exists()


@pytest.mark.parametrize("code", [0, 1])
def test_preview_displays_plan_and_preserves_production_files(install, tmp_path, code):
    files = (
        "public/last-run.json",
        "artifacts/last-run.json",
        "artifacts/logs/last-run.log",
    )
    for name in files:
        (tmp_path / name).write_text("prior run")
    preview = {"dry_run": True, "planned_uploads": 0}
    (tmp_path / "fixture.json").write_text(json.dumps(preview))
    result = install("run-sync.sh", "--dry-run", APP_EXIT=str(code))
    assert result.returncode == code
    assert json.loads(result.stdout) == preview
    assert all((tmp_path / name).read_text() == "prior run" for name in files)


def test_startup_failure_cannot_republish_old_report(install, tmp_path):
    public = tmp_path / "public/last-run.json"
    public.write_text("unchanged")
    (tmp_path / "artifacts/last-run.json").write_text(json.dumps(sample_report()))
    assert install("run-sync.sh", APP_EXIT="125").returncode == 125
    assert public.read_text() == "unchanged"


@pytest.mark.parametrize(
    "change",
    [
        {"timestamp": "private"},
        {"status": "private"},
        {"added": "private"},
        {"pending": True},
        {"duration_seconds": float("inf")},
        {"dry_run": True},
    ],
)
def test_invalid_operational_fields_are_rejected(change):
    with pytest.raises(ValueError):
        public_summary({**sample_report(), **change})
