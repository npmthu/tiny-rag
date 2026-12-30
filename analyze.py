"""Compare local chunkers. Add --dry-run to simulate indexing in memory."""

import argparse
import re
from collections import Counter
from math import ceil
from pathlib import Path
from statistics import median

from chunker import ChunkingResult, chunk_article
from normalization import next_fence, normalize_markdown
from scraper import ScrapeOutcome, ScrapeStatus
from sync import Action, LocalArticle, RemoteDocument, build_sync_plan

BANDS = [(1, 25), (26, 50), (51, 100), (101, 200), (201, 300), (301, 449)]
IMAGE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")


def body_text(content: str) -> str:
    """Exclude Markdown headings, keeping lines inside code fences."""
    lines = []
    fence = ""
    for line in content.splitlines():
        previous = fence
        fence = next_fence(line, fence)
        if previous or fence or not re.match(r"^#{1,6}(?:\s|$)", line):
            lines.append(line)
    return "\n".join(lines).strip()


def report(strategy: str, results: list[ChunkingResult]):
    chunks = [chunk for result in results for chunk in result.chunks]
    sizes = sorted(len(c.text.split()) for c in chunks)
    bodies = [body_text(c.content) for c in chunks]
    rules = sum(bool(re.fullmatch(r"[-_* \n]+", body)) for body in bodies)
    images = sum(
        bool(IMAGE.search(body)) and not IMAGE.sub("", body).strip(" \n\t*-_")
        for body in bodies
    )
    print(
        strategy, "articles", len(results), "chunks", len(chunks), "words", sum(sizes)
    )
    for low, high in BANDS:
        n = sum(low <= size <= high for size in sizes)
        print(f"  {low}-{high}: {n} ({n / len(sizes):.2%})")
    print(
        "min/median/p95/max",
        sizes[0],
        median(sizes),
        sizes[ceil(0.95 * len(sizes)) - 1],
        sizes[-1],
    )
    print(
        "payload median",
        median(len(c.content.split()) for c in chunks),
        "excluding all headings",
        median(len(body.split()) for body in bodies),
    )
    print("image only", images, "headings only", bodies.count(""), "rule only", rules)
    print(
        "below 100",
        sum(n < 100 for n in sizes),
        "250–350",
        sum(250 <= n <= 350 for n in sizes),
        "over 449",
        sum(n > 449 for n in sizes),
    )
    print("oversized", sum(len(r.oversized_blocks) for r in results))
    for r in sorted(results, key=lambda r: (-len(r.chunks), r.article_id))[:10]:
        print(len(r.chunks), r.article_id, r.title)


def simulate(results: list[ChunkingResult], sources: dict[str, str], strategy: str):
    # Synthetic fresh outcomes only. No fallback files or real store are consulted.
    def fresh(result):
        outcome = ScrapeOutcome(int(result.article_id), result.url, ScrapeStatus.FRESH)
        return LocalArticle(outcome, result)

    first = build_sync_plan(map(fresh, results), ())
    inventory = [
        RemoteDocument(f"doc-{i}", "ACTIVE", meta.as_strings())
        for i, meta in enumerate(first.uploads)
    ]
    rerun = (
        fresh(chunk_article(source, strategy=strategy)) for source in sources.values()
    )
    second = build_sync_plan(rerun, reversed(inventory))
    for label, plan in (("empty", first), ("unchanged", second)):
        print(
            label,
            dict(Counter(d.action.value for d in plan.decisions)),
            "uploads",
            len(plan.uploads),
            "cleanup",
            len(plan.cleanup_candidates),
        )
    if (
        len(first.uploads) != sum(len(r.chunks) for r in results)
        or len(second.decisions) != len(sources)
        or any(d.action != Action.ADD for d in first.decisions)
        or any(d.action != Action.SKIP for d in second.decisions)
        or first.cleanup_candidates
        or second.uploads
        or second.cleanup_candidates
    ):
        raise RuntimeError("dry run failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    sources = {
        p.stem: p.read_text(encoding="utf-8")
        for p in sorted(Path("articles").glob("*.md"))
    }
    if not sources:
        parser.error("no Markdown articles found")
    print("input words", sum(len(s.split()) for s in sources.values()))
    for strategy in ("hierarchy", "merged"):
        results = []
        for article_id, source in sources.items():
            result = chunk_article(source, strategy=strategy)
            if (
                article_id != result.article_id
                or not result.chunks
                or result.oversized_blocks
            ):
                raise ValueError(f"unusable {article_id}: {result.oversized_blocks}")
            if strategy == "merged":
                body = normalize_markdown(source).split("\n\n", 2)[2]
                if "".join(c.content for c in result.chunks) != body:
                    raise ValueError(f"content mismatch for {article_id}")
            results.append(result)
        report(strategy, results)
        if args.dry_run:
            simulate(results, sources, strategy)


if __name__ == "__main__":
    main()
