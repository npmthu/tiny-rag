"""Refresh OptiSigns help articles and synchronize the dedicated File Search store."""

import argparse
import json
import os
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from chunker import InvalidArticle, chunk_file
from executor import RunReport, execute_sync
from gemini_store import make_client
from scraper import (
    API_URL,
    MIN_ARTICLES,
    ScrapeOutcome,
    ScrapeStatus,
    get,
    save,
    scrape,
)
from sync import LocalArticle

CACHE = Path("articles")
REPORT = Path("last-run.json")


def _single(client: httpx.Client, directory: Path, article_id: int) -> ScrapeOutcome:
    url = f"{API_URL.rsplit('/', 1)[0]}/articles/{article_id}.json"
    try:
        record = get(client, url).json()["article"]
        if (
            record.get("id") == article_id
            and not record.get("draft")
            and record.get("locale", "en-us").lower() == "en-us"
        ):
            return save(record, directory, client)
    except (httpx.HTTPError, RuntimeError, ValueError, KeyError):
        pass
    return ScrapeOutcome(
        article_id, url, ScrapeStatus.FAILED, error="article refresh failed"
    )


def prepare_articles(
    article_id: int | None, *, dry_run: bool, limit: int | None = None
) -> list[LocalArticle]:
    articles = []
    with (
        TemporaryDirectory() as tmp,
        httpx.Client(timeout=30, follow_redirects=True) as client,
    ):
        directory = Path(tmp) if dry_run else CACHE
        directory.mkdir(parents=True, exist_ok=True)
        if dry_run:
            # Retain last-good behavior even when the preview must leave the cache untouched.
            for path in CACHE.glob(f"{article_id}.md" if article_id else "*.md"):
                shutil.copyfile(path, directory / path.name)
        outcomes = (
            [_single(client, directory, article_id)]
            if article_id is not None
            else scrape(directory, client, limit=limit)
        )
        for outcome in outcomes:
            result = None
            if outcome.status == ScrapeStatus.FRESH and outcome.path:
                try:
                    result = chunk_file(outcome.path)
                except (InvalidArticle, OSError, UnicodeError):
                    # A fresh outcome without a valid chunk set is BLOCKed by the planner.
                    pass
            articles.append(LocalArticle(outcome, result))
    return articles


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="Read the store and preview changes only"
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--article-id", type=int, help="Refresh only this Zendesk article"
    )
    scope.add_argument(
        "--limit", type=int, help="Refresh only the first N published English articles"
    )
    args = parser.parse_args(argv)
    if any(value is not None and value <= 0 for value in (args.article_id, args.limit)):
        parser.error("--article-id and --limit must be positive")
    started = time.monotonic()
    report = RunReport(dry_run=args.dry_run)
    key = os.environ.get("API_KEY", "").strip()
    if not key:
        report.error = "missing_api_key"
    else:
        stage = "scrape_failed"
        try:
            articles = prepare_articles(
                args.article_id, dry_run=args.dry_run, limit=args.limit
            )
            stage = "sync_failed"
            with make_client(key) as client:
                report = execute_sync(client, articles, dry_run=args.dry_run)
            minimum = min(args.limit or MIN_ARTICLES, MIN_ARTICLES)
            if args.article_id is None and report.fresh < minimum and not report.error:
                report.error = "insufficient_fresh_articles"
        except Exception:  # noqa: BLE001 - never print transport exceptions containing credentials
            report.error = stage

    summary = report.summary()
    summary["timestamp"] = datetime.now(UTC).isoformat()
    summary["duration_seconds"] = round(time.monotonic() - started, 3)
    output = json.dumps(summary, indent=2, sort_keys=True)
    print(output)
    try:
        temp = REPORT.with_suffix(".json.tmp")
        temp.write_text(output + "\n", encoding="utf-8")
        temp.replace(REPORT)
    except OSError:
        print("Could not write last-run.json", file=sys.stderr)
        return 1
    return 0 if report.complete else 1


if __name__ == "__main__":
    sys.exit(main())
