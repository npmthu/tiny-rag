"""Execute one plan, then verify against a complete, refreshed snapshot."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from time import monotonic

import diagnostics
from gemini_store import (
    SDK_ERRORS,
    AmbiguousStore,
    GeminiStore,
    IndexingFailed,
    IndexingTimeout,
)
from metadata import MetadataError, parse_metadata
from scraper import ScrapeStatus
from sync import Action, LocalArticle, build_sync_plan

BATCH_SIZE = 8


@dataclass
class RunReport:
    dry_run: bool = False
    articles_discovered: int = 0
    fresh: int = 0
    reused: int = 0
    failed_scrapes: int = 0
    added: int = 0
    updated: int = 0
    skipped: int = 0
    repaired: int = 0
    deferred: int = 0
    blocked: int = 0
    pending: int = 0
    failed: int = 0
    application_chunks_generated: int = 0
    oversized_protected_blocks: int = 0
    files_indexed_this_run: int = 0
    documents_deleted: int = 0
    cleanup_pending: int = 0
    planned_uploads: int = 0
    planned_articles: dict[str, int] = field(default_factory=dict)
    error: str | None = None

    @property
    def complete(self):
        return not (
            self.error
            or self.failed
            or self.deferred
            or self.blocked
            or self.pending
            or (self.cleanup_pending and not self.dry_run)
        )

    def summary(self):
        return {
            **asdict(self),
            "status": ("dry_run" if self.dry_run else "success")
            if self.complete
            else "incomplete",
            "estimated_embedded_chunks_this_run": self.files_indexed_this_run,
        }


def _managed(snapshot):
    """Index parseable records only. The planner owns all blocking decisions."""
    records = {}
    for doc in snapshot:
        try:
            meta = parse_metadata(doc.custom_metadata)
        except MetadataError:
            continue
        if meta:
            records[doc.name] = meta
    return records


def _upload_batches(store, articles, uploads, report):
    """Overlap indexing latency, with no retries or additional inventory scans."""
    results = {str(a.outcome.article_id): a.result for a in articles}
    receipts = {}
    failed, uncertain = set(), set()
    started = monotonic()
    attempted = 0
    for start in range(0, len(uploads), BATCH_SIZE):
        batch = []
        for meta in uploads[start : start + BATCH_SIZE]:
            chunk = results[meta.article_id].chunks[int(meta.chunk_index)]
            attempted += 1
            sent = monotonic()
            try:
                operation = store.upload(meta, chunk.text)
            except SDK_ERRORS as exc:
                # A timeout can occur after acceptance. Finish polling outstanding
                # operations and let the next run reconcile any unconfirmed writes.
                uncertain.add(meta.article_id)
                report.error = "upload_unconfirmed"
                diagnostics.failure(
                    report.error, exc, meta=meta, upload_seconds=monotonic() - sent
                )
                break
            batch.append((meta, operation, monotonic()))
        for meta, operation, submitted in batch:
            try:
                receipts[meta] = store.wait(
                    operation, deadline=submitted + store.timeout
                )
            except SDK_ERRORS as exc:
                if isinstance(exc, IndexingFailed):
                    failed.add(meta.article_id)
                    event, state = "indexing_failed", "FAILED"
                else:
                    uncertain.add(meta.article_id)
                    event = "indexing_unconfirmed"
                    state = "PENDING" if isinstance(exc, IndexingTimeout) else "UNKNOWN"
                    report.error = report.error or event
                diagnostics.failure(
                    event,
                    exc,
                    meta=meta,
                    operation=operation,
                    state=state,
                    indexing_seconds=monotonic() - submitted,
                    timeout_seconds=store.timeout,
                )
        diagnostics.batch_progress(
            batch=start // BATCH_SIZE + 1,
            total=len(uploads),
            attempted=attempted,
            completed=len(receipts),
            elapsed=monotonic() - started,
            stopped=bool(uncertain or failed),
        )
        if uncertain or failed:
            break
    return receipts, failed, uncertain, attempted


def execute_sync(
    client, articles: list[LocalArticle], *, dry_run=False, timeout=180
) -> RunReport:
    counts = Counter(a.outcome.status for a in articles)
    report = RunReport(
        dry_run=dry_run,
        articles_discovered=len(articles),
        fresh=counts[ScrapeStatus.FRESH],
        reused=counts[ScrapeStatus.REUSED],
        failed_scrapes=counts[ScrapeStatus.FAILED],
        application_chunks_generated=sum(
            len(a.result.chunks) for a in articles if a.result
        ),
        oversized_protected_blocks=sum(
            len(a.result.oversized_blocks) for a in articles if a.result
        ),
    )
    if not articles:
        report.error = "empty_scrape"
        return report
    try:
        store = GeminiStore(
            client, dry_run=dry_run or not report.fresh, timeout=timeout
        )
    except AmbiguousStore:
        report.blocked = len(articles)
        report.error = "ambiguous_store"
        return report
    except SDK_ERRORS as exc:
        report.error = "store_selection_failed"
        diagnostics.failure(report.error, exc)
        return report

    try:
        initial = store.inventory()
    except SDK_ERRORS as exc:
        report.error = "initial_inventory_failed"
        diagnostics.failure(report.error, exc)
        return report
    plan = build_sync_plan(articles, initial)
    report.planned_articles = dict(Counter(d.action.value for d in plan.decisions))
    report.planned_uploads = len(plan.uploads)
    report.cleanup_pending = len(plan.cleanup_candidates)
    report.skipped = report.planned_articles.get(Action.SKIP, 0)
    report.deferred = report.planned_articles.get(Action.DEFER, 0)
    report.blocked = report.planned_articles.get(Action.BLOCK, 0)
    report.pending = report.planned_articles.get(Action.WAIT, 0)
    if dry_run or not (plan.uploads or plan.cleanup_candidates):
        return report

    work = {
        d.article_id: d.action
        for d in plan.decisions
        if d.action in {Action.ADD, Action.UPDATE, Action.REPAIR}
    }
    receipts, failed, uncertain, attempted = _upload_batches(
        store, articles, plan.uploads, report
    )
    uncertain.update(m.article_id for m in plan.uploads if m not in receipts)

    try:
        refreshed = store.inventory()
    except SDK_ERRORS as exc:
        report.error = "verification_inventory_failed"
        diagnostics.failure(report.error, exc)
        report.failed = len(failed)
        report.pending += len(work) - len(failed)
        return report

    verified = build_sync_plan(articles, refreshed)
    if any(
        d.action == Action.BLOCK and d.article_id is None for d in verified.decisions
    ):
        report.blocked += len(work)
        report.error = "ambiguous_inventory"
        return report

    before = _managed(initial)
    existing_names = {doc.name for doc in initial}
    after = _managed(refreshed)
    by_name = {doc.name: doc for doc in refreshed}
    active = defaultdict(list)
    # Observations for attempted but unverified uploads never authorize cleanup.
    unconfirmed = {m: [] for m in plan.uploads[:attempted]}
    for name, meta in after.items():
        if meta in unconfirmed:
            unconfirmed[meta].append(by_name[name].state.removeprefix("STATE_"))
        if (
            name not in existing_names
            and by_name[name].state.removeprefix("STATE_") == "ACTIVE"
        ):
            active[meta].append(name)
    for meta, name in receipts.items():
        matches = active[meta]
        if (name and name in matches) or (not name and len(matches) == 1):
            report.files_indexed_this_run += 1
            del unconfirmed[meta]
        elif name in by_name and by_name[name].state.removeprefix("STATE_") == "FAILED":
            failed.add(meta.article_id)
        else:
            uncertain.add(meta.article_id)
    for meta, states in unconfirmed.items():
        diagnostics.observed(meta, states)

    # Never act on new work discovered by the second listing. Require both a
    # complete ACTIVE set and a verified receipt for every upload in this run.
    actions = {d.article_id: d.action for d in verified.decisions}
    # A previously skipped document can change while other uploads are pending.
    # Report newly discovered work, but leave it to the next plan to act on it.
    for decision in plan.decisions:
        if (
            decision.action == Action.SKIP
            and actions.get(decision.article_id) != Action.SKIP
        ):
            report.skipped -= 1
            if actions.get(decision.article_id) == Action.BLOCK:
                report.blocked += 1
            else:
                report.pending += 1
    missing = {m.article_id for m in verified.uploads}
    cleanup = defaultdict(list)
    for name in verified.cleanup_candidates:
        meta = after[name]
        if meta.article_id in work:
            cleanup[meta.article_id].append(name)
    report.cleanup_pending = len(verified.cleanup_candidates)
    for article_id, action in work.items():
        current = actions.get(article_id)
        if current == Action.BLOCK:
            report.blocked += 1
            continue
        if article_id in failed:
            report.failed += 1
            continue
        if (
            article_id in uncertain
            or article_id in missing
            or current not in {Action.SKIP, Action.REPAIR}
        ):
            report.pending += 1
            continue
        if any(before.get(name) != after[name] for name in cleanup[article_id]):
            report.pending += 1
            continue
        for name in cleanup[article_id]:
            try:
                store.delete(by_name[name])
            except SDK_ERRORS as exc:
                report.error = "cleanup_unconfirmed"
                diagnostics.failure(report.error, exc, meta=after[name])
                report.failed += 1
                break
            report.documents_deleted += 1
            report.cleanup_pending -= 1
        else:
            if action == Action.ADD:
                report.added += 1
            elif action == Action.UPDATE:
                report.updated += 1
            else:
                report.repaired += 1
    return report
