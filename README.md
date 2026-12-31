# OptiBot

OptiBot answers questions with citations from the OptiSigns Help Center. A Python job keeps Google Gemini File Search in sync with the English articles as they change.

**[Live daily report](https://optibot.npmthu.tech/last-run.json)** · In production, 404 articles yielded 1,309 chunks. A [full rerun](evidences/unchanged-run.json) skipped all 404 with zero uploads.

## Quick start

In the repository root, copy [`.env.sample`](.env.sample) to `.env` and set `API_KEY` to a key from [Google AI Studio](https://aistudio.google.com/api-keys). Export the settings in Bash, then choose **Python 3.12** or **Docker**.

```bash
source .env && export API_KEY ARTICLE_LIMIT
```

```bash
python3.12 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q
python main.py
```

```bash
docker build -t optibot . && docker run --rm -e API_KEY optibot
```

Both default to 30 articles including the YouTube guide. Add `--all` for all articles or `--dry-run` for a preview.

## How it works

- The scraper pages through Zendesk, removes navigation and keeps headings, links and code blocks in Markdown.
- The chunker merges adjacent sections. Each chunk repeats the title, URL and relevant headings within a 449-word limit. Gemini’s whitespace chunker allows 512 words with zero overlap.
- SHA-256 fingerprints cover normalized Markdown and indexing settings. Gemini document `custom_metadata` holds all sync state without a database.
- The job skips complete matches and uploads new or changed articles via the Gemini API, one Markdown file per chunk. It verifies replacements are `ACTIVE` before deleting older versions.
- Reports count added, updated and skipped articles, generated chunks and newly indexed files. The embedding estimate assumes one chunk per indexed file.

**[Production](deploy/README.md)** · GitHub Actions tests and publishes the Docker image to GHCR. A systemd timer runs it daily on an Ubuntu VPS at **01:17 Asia/Ho_Chi_Minh**.

**How do I add a YouTube video?** OptiBot cites the [video](https://support.optisigns.com/hc/en-us/articles/360051014713-How-to-Use-YouTube-with-OptiSigns), [playlist](https://support.optisigns.com/hc/en-us/articles/360059386254-How-to-Use-the-YouTube-Playlist-App-with-OptiSigns) and [channel](https://support.optisigns.com/hc/en-us/articles/360060202914-How-to-use-YouTube-Channel-with-OptiSigns) guides.

![OptiBot answers “How do I add a YouTube video?” with five steps and three citations](evidences/assistant-answer.png)
