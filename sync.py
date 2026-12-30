"""Pure delta planning from a scrape and one complete File Search inventory."""

import hashlib
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from chunker import MAX_CHUNK_WORDS, ChunkingResult
from metadata import (
    ChunkMetadata,
    Fields,
    MetadataError,
    build_metadata,
    parse_metadata,
)
from scraper import ScrapeOutcome, ScrapeStatus


class Action(StrEnum):
    ADD = "ADD"
    UPDATE = "UPDATE"
    SKIP = "SKIP"
    REPAIR = "REPAIR"
    WAIT = "WAIT"
    DEFER = "DEFER"
    PRESERVE = "PRESERVE"
    IGNORE = "IGNORE"
    BLOCK = "BLOCK"


@dataclass(frozen=True)
class LocalArticle:
    outcome: ScrapeOutcome
    result: ChunkingResult | None = None


@dataclass(frozen=True)
class RemoteDocument:
    name: str
    state: str
    custom_metadata: Fields


@dataclass(frozen=True)
class Decision:
    action: Action
    article_id: str | None
    reason: str


@dataclass(frozen=True)
class SyncPlan:
    decisions: tuple[Decision, ...]
    uploads: tuple[ChunkMetadata, ...] = ()
    cleanup_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Record:
    name: str
    state: str
    metadata: ChunkMetadata


def _expected(local: LocalArticle) -> tuple[ChunkMetadata, ...]:
    result = local.result
    if not result or not result.chunks or result.oversized_blocks:
        raise MetadataError("incomplete or oversized local article")
    if (
        result.article_id != str(local.outcome.article_id)
        or result.url != local.outcome.url
    ):
        raise MetadataError("scrape and chunk identities differ")
    if (
        local.outcome.sha256 is not None
        and result.source_sha256 != local.outcome.sha256
    ):
        raise MetadataError("chunks came from a different scrape")
    for i, chunk in enumerate(result.chunks):
        if chunk.index != i or not 0 < len(chunk.text.split()) <= MAX_CHUNK_WORDS:
            raise MetadataError("invalid local chunk order or size")
        if hashlib.sha256(chunk.text.encode()).hexdigest() != chunk.sha256:
            raise MetadataError("local chunk hash mismatch")
    return tuple(build_metadata(result, chunk) for chunk in result.chunks)


def _reconcile(expected: tuple[ChunkMetadata, ...], records: list[_Record]):
    """Return the article decision, missing chunks and safe cleanup candidates."""
    first = expected[0]
    versions = {}
    hashes = {}
    current = []
    for record in records:
        meta = record.metadata
        version = meta.index_fingerprint
        shape = (meta.chunk_count, meta.source_url)
        key = (version, meta.chunk_index)
        if (
            versions.setdefault(version, shape) != shape
            or hashes.setdefault(key, meta.chunk_hash) != meta.chunk_hash
        ):
            raise MetadataError("conflicting metadata for the same version")
        if version == first.index_fingerprint:
            index = int(meta.chunk_index)
            if index >= len(expected) or meta != expected[index]:
                raise MetadataError("metadata disagrees with expected fingerprint")
            current.append(record)

    if any(r.state == "PENDING" for r in records):
        return Action.WAIT, "indexing in progress", (), ()
    if not records:
        return Action.ADD, "new article", expected, ()
    if not current:
        return Action.UPDATE, "content or indexing configuration changed", expected, ()

    # Select one deterministic ACTIVE keeper per exact match, regardless of list order.
    keep = {}
    for record in sorted(current, key=lambda r: r.name):
        if record.state == "ACTIVE":
            keep.setdefault(record.metadata, record.name)
    missing = tuple(m for m in expected if m not in keep)
    if missing:
        return Action.REPAIR, "missing or failed chunks", missing, ()

    # Only this branch has a verified, complete replacement in the supplied inventory.
    extras = {r.name for r in records} - set(keep.values())
    if extras:
        return (
            Action.REPAIR,
            "verified set with redundant documents",
            (),
            sorted(extras),
        )
    return Action.SKIP, "complete active match", (), ()


def build_sync_plan(
    articles: Iterable[LocalArticle], inventory: Iterable[RemoteDocument]
) -> SyncPlan:
    """Plan against a complete snapshot. Never read files or mutate caller state."""
    local = {}
    remote = defaultdict(list)
    blocked = {}
    decisions = []
    uploads = []
    cleanup = []
    names = set()
    for article in articles:
        article_id = str(article.outcome.article_id)
        if article_id in local:
            blocked[article_id] = "duplicate scrape outcome"
        local[article_id] = article

    for doc in inventory:
        # A resource name shared by two rows cannot safely identify a cleanup target.
        has_name = isinstance(doc.name, str) and bool(doc.name.strip())
        if has_name:
            if doc.name in names:
                return SyncPlan(
                    (Decision(Action.BLOCK, None, "duplicate document name"),)
                )
            names.add(doc.name)
        try:
            meta = parse_metadata(doc.custom_metadata)
        except MetadataError as exc:
            if exc.article_id is None:
                return SyncPlan((Decision(Action.BLOCK, None, str(exc)),))
            blocked[exc.article_id] = str(exc)
            continue
        if meta is None:
            decisions.append(
                Decision(
                    Action.IGNORE, None, doc.name if has_name else "foreign document"
                )
            )
            continue
        if not has_name:
            blocked[meta.article_id] = "missing document name"
            continue
        state = doc.state.removeprefix("STATE_") if isinstance(doc.state, str) else ""
        if state not in {"PENDING", "ACTIVE", "FAILED"}:
            blocked[meta.article_id] = "unknown indexing state"
        remote[meta.article_id].append(_Record(doc.name, state, meta))

    for article_id in sorted(local.keys() | remote.keys() | blocked.keys()):
        article = local.get(article_id)
        if article_id in blocked:
            action, reason = Action.BLOCK, blocked[article_id]
        elif article is None:
            action, reason = Action.PRESERVE, "absent from scrape"
        elif article.outcome.status != ScrapeStatus.FRESH:
            action, reason = Action.DEFER, "refresh failed or reused last good copy"
        else:
            try:
                expected = _expected(article)
                action, reason, missing, extras = _reconcile(
                    expected, remote[article_id]
                )
                uploads.extend(missing)
                cleanup.extend(extras)
            except MetadataError as exc:
                action, reason = Action.BLOCK, str(exc)
        decisions.append(Decision(action, article_id, reason))

    decisions.sort(key=lambda d: (d.article_id or "", d.reason))
    return SyncPlan(tuple(decisions), tuple(uploads), tuple(cleanup))
