# Knowledge Sync

## Overview

This one-shot Python job refreshes English OptiSigns help articles and syncs
them to the persistent Gemini File Search store `optisigns-help-en-us`. The
last full rerun skipped all 404 articles across 1,309 application chunks.

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
docker build -t knowledge-sync:local .
bash tests/check-image.sh knowledge-sync:local
```

The tests and container checks run without production credentials. For live
commands, export `API_KEY` from the Gemini project that owns the existing store.
Keep the key out of Git. The CLI reads the environment directly.

## Run locally

| Command | Effect |
| --- | --- |
| `python main.py --all --dry-run` | Scrape and read the store, then print the full plan |
| `python main.py` | Sync 30 articles by default, including the YouTube guide |
| `python main.py --all` | Sync the entire corpus |
| `docker run --rm -e API_KEY knowledge-sync:local --all` | Run the full job once in Docker |

The Python CLI replaces local `last-run.json` even on previews. The standalone
Docker command prints the report and discards the container files. Exit zero
means the run completed. Progress and diagnostics go to stderr.

## Design decisions

HTTPX fetches Zendesk articles. Invalid bodies get an HTML fallback. Only
fresh content is eligible for upload. Markdown sections are merged under a
449-word cap including source context. Gemini uses 512 words and zero overlap.
Embedded chunk counts are estimates.

Gemini document `custom_metadata` holds all synchronization state. Fingerprints
cover normalized content and indexing settings. The job compares complete
inventories, repairs missing chunks and verifies ACTIVE replacements before
cleanup. A missing article alone never triggers deletion.

## Deployment

Follow the [Ubuntu deployment guide](deploy/README.md). Successful CI on
`main` publishes a commit-tagged image to GHCR. SSH selects its digest for
the next run. On the VPS, set `ARTICLE_LIMIT=all`, run the offline check and
review a preview before enabling the 01:17 Asia/Ho_Chi_Minh timer. Avoid
running local and VPS jobs concurrently.

## Evidence

- [OptiBot answer with retrieved sources](evidences/image.png)
- [Sanitized unchanged-run report](evidences/unchanged-run.json)
- [HTTPS report setup](deploy/README.md#serve-only-the-public-report) for the
  live `/last-run.json` endpoint once a VPS hostname is configured
- Run `python -m pytest -q`, `ruff check .` and `ruff format --check .` to verify locally.

## Limitations

Managed indexing exposes document status. Image references are preserved in
Markdown, and the scraper does not perform OCR. An uncertain write stops further
batches until the next run reconciles the remote inventory.
