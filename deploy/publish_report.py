"""Publish only typed operational metrics from the private container output."""

import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

COUNTERS = (
    "articles_discovered",
    "fresh",
    "reused",
    "failed_scrapes",
    "added",
    "updated",
    "skipped",
    "repaired",
    "deferred",
    "blocked",
    "pending",
    "failed",
    "application_chunks_generated",
    "oversized_protected_blocks",
    "files_indexed_this_run",
    "estimated_embedded_chunks_this_run",
    "documents_deleted",
    "cleanup_pending",
    "planned_uploads",
)


def public_summary(report):
    if report["dry_run"] is not False or report["status"] not in (
        "success",
        "incomplete",
    ):
        raise ValueError
    timestamp = datetime.fromisoformat(report["timestamp"])
    if timestamp.tzinfo is None:
        raise ValueError
    duration = report["duration_seconds"]
    if (
        type(duration) not in (float, int)
        or not math.isfinite(duration)
        or duration < 0
    ):
        raise ValueError
    counters = {field: report[field] for field in COUNTERS}
    if any(type(value) is not int or value < 0 for value in counters.values()):
        raise ValueError
    return {
        "timestamp": timestamp.astimezone(UTC).isoformat(),
        "status": report["status"],
        "duration_seconds": duration,
        **counters,
    }


def publish():
    source = Path("artifacts/last-run.json")
    target = Path("public/last-run.json")
    summary = public_summary(json.loads(source.read_text(encoding="utf-8")))
    output = json.dumps(summary, separators=(",", ":"))
    with NamedTemporaryFile("w", dir=target.parent, delete=False) as tmp:
        tmp.write(output + "\n")
    staged = Path(tmp.name)
    try:
        staged.chmod(0o644)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    print(output, flush=True)


if __name__ == "__main__":
    try:
        publish()
    except (KeyError, OSError, TypeError, ValueError, OverflowError):
        sys.exit(1)
