# OptiBot Mini-Clone — Architecture Decisions

## 1. Warm-up and feasibility

- Try OptiBot and verify Zendesk access.
- Verify free Gemini File Search access. Upload one article, verify that listing documents returns its metadata, then test citations in AI Studio.

## 2. Scrape and clean quality (25 pts)

- Fetch 30+ English articles through Zendesk with HTTPX. If an article fails validation, try its public HTML page. Keep the last good version if both fail.
- Use Beautiful Soup and markdownify to remove navigation and ads. Save deterministic Markdown by article ID, preserving headings, lists, code, relative links, images and source URLs.

## 3. API-based vector-store upload (20 pts)

- Split at headings and procedure boundaries. Keep each Markdown file under 450 words including title, heading path and `Article URL:`. Upload one file per chunk via Python’s `google-genai`. Set Gemini’s [whitespace chunker](https://aistudio.google.com/api-reference/file-search/file-search-stores/upload-to-file-search-store) to 512 words with zero overlap.
- Use [document metadata](https://aistudio.google.com/api-reference/file-search/documents/list-documents) (`custom_metadata`) as the sole sync state. Store article ID, SHA-256 fingerprint of normalized content and indexing settings, chunk index, expected count and chunk hash.
- Use managed retrieval and the exact prompt in AI Studio. Capture the cited answer to “How do I add a YouTube video?”

## 4. Daily job deployment and logs (15 pts)

- GitHub Actions tests, builds, publishes to GHCR and deploys over SSH. A daily systemd timer runs Docker under `flock` on the Ubuntu VPS.
- Re-scrape and paginate through Gemini documents. Skip complete, active matches. Upload missing chunks for new or changed articles. Reconcile duplicates. Delete old versions only after verifying every replacement chunk.
- Publish sanitized `last-run.json` at a stable public HTTPS URL. Include timestamp, status, added/updated/skipped/failed counts, generated chunks and verified indexed files. Label one embedded chunk per indexed file as an estimate.

## 5. Code clarity and README (10 pts)

- Use a cryptic repo name, clear commits, modular Python, pinned dependencies and a secret-free `.env.sample`.
- With only `API_KEY`, `main.py` finds or creates the dedicated store, runs once and exits 0 on success.
- Include setup, local execution, chunking, the screenshot and the public log link in a one-page README. Verify access while signed out.

## 6. Bonus tests (+5 pts)

- Run Ruff and pytest. Test fallback, word limits, unchanged reruns, updates and crash recovery. Document cuts at eight hours.
