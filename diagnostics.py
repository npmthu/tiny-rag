"""Private JSON events on stderr. Never serialize an SDK object or exception."""

import json
import re
import sys
from datetime import UTC, datetime, timedelta

from metadata import ChunkMetadata

_OPERATION = re.compile(
    r"(?:fileSearchStores/[a-zA-Z0-9_-]{1,128}/(?:upload/|import/)?)?"
    r"operations/[a-zA-Z0-9_.-]{1,256}"
)
_STATUSES = {
    "CANCELLED",
    "UNKNOWN",
    "INVALID_ARGUMENT",
    "DEADLINE_EXCEEDED",
    "NOT_FOUND",
    "ALREADY_EXISTS",
    "PERMISSION_DENIED",
    "RESOURCE_EXHAUSTED",
    "FAILED_PRECONDITION",
    "ABORTED",
    "OUT_OF_RANGE",
    "UNIMPLEMENTED",
    "INTERNAL",
    "UNAVAILABLE",
    "DATA_LOSS",
    "UNAUTHENTICATED",
}


def _emit(event, **fields):
    record = {"timestamp": datetime.now(UTC).isoformat(), "event": event, **fields}
    try:
        print(json.dumps(record, separators=(",", ":")), file=sys.stderr, flush=True)
    except OSError:
        # Losing the log stream must not interrupt an in-flight upload.
        pass


def failure(
    event: str,
    exc: Exception,
    *,
    meta: ChunkMetadata | None = None,
    operation=None,
    state="UNKNOWN",
    upload_seconds=None,
    indexing_seconds=None,
    timeout_seconds=None,
):
    name = getattr(operation, "name", None)
    status = getattr(exc, "status", None)
    http = getattr(getattr(exc, "response", None), "status_code", None)
    if http is None:
        http = getattr(exc, "code", None)
    code = getattr(exc, "operation_code", None)
    _emit(
        event,
        article_id=meta.article_id if meta else None,
        chunk_index=int(meta.chunk_index) if meta else None,
        operation_name=name
        if isinstance(name, str) and _OPERATION.fullmatch(name)
        else None,
        error_type=type(exc).__name__,
        provider_state=state,
        provider_status=status
        if isinstance(status, str) and status in _STATUSES
        else None,
        operation_error_code=code if type(code) is int else None,
        http_status=http if type(http) is int and 100 <= http <= 599 else None,
        retry_count=0,  # Application retries only. SDK internals are opaque.
        elapsed_upload_seconds=round(upload_seconds, 3)
        if upload_seconds is not None
        else None,
        elapsed_indexing_seconds=round(indexing_seconds, 3)
        if indexing_seconds is not None
        else None,
        timeout_seconds=timeout_seconds,
    )


def observed(meta: ChunkMetadata, states: list[str]):
    state = "AMBIGUOUS" if states else "MISSING"
    if len(states) == 1:
        state = states[0] if states[0] in {"ACTIVE", "PENDING", "FAILED"} else "UNKNOWN"
    _emit(
        "inventory_observation",
        article_id=meta.article_id,
        chunk_index=int(meta.chunk_index),
        matches=len(states),
        provider_state=state,
    )


def batch_progress(*, batch, total, attempted, completed, elapsed, stopped):
    remaining = total - completed
    rate = completed / elapsed if elapsed > 0 else 0
    eta = round(remaining / rate) if rate and not stopped else None
    _emit(
        "batch_progress",
        batch=batch,
        planned_uploads=total,
        attempted_uploads=attempted,
        completed_uploads=completed,
        remaining_uploads=remaining,
        unattempted_uploads=total - attempted,
        elapsed_seconds=round(elapsed, 3),
        uploads_per_minute=round(rate * 60, 2),
        eta_seconds=eta,
        estimated_completion_utc=(datetime.now(UTC) + timedelta(seconds=eta)).isoformat(
            timespec="seconds"
        )
        if eta is not None
        else None,
        stopped=stopped,
    )
