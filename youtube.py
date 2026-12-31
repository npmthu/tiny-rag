import argparse
import hashlib
import json
import os
import re
import time
from getpass import getpass
from pathlib import Path
from urllib.request import urlopen

from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from markdownify import markdownify

ID = "360051014713"
API = f"https://support.optisigns.com/api/v2/help_center/en-us/articles/{ID}.json"
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
QUESTION = "How do I add a YouTube video?"
PROMPT = """You are OptiBot, the customer-support bot for OptiSigns.com.
• Tone: helpful, factual, concise.
• Only answer using the uploaded docs.
• Max 5 bullet points; else link to the doc.
• Cite up to 3 "Article URL:" lines per reply."""
OUT = Path("youtube-check")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def prepare():
    with urlopen(API, timeout=30) as response:
        article = json.load(response)["article"]
    url = article["html_url"]
    if str(article["id"]) != ID or not url.startswith(
        f"https://support.optisigns.com/hc/en-us/articles/{ID}"
    ):
        raise ValueError("Unexpected article. Check the public Zendesk URL.")
    soup = BeautifulSoup(article["body"], "html.parser")
    for tag in soup.select("script,style,nav,iframe"):
        tag.decompose()
    body = markdownify(str(soup), heading_style="ATX").strip()
    if not body or "youtube" not in body.lower():
        raise ValueError("Missing YouTube article body.")
    header = f"# {article['title']}\n\nArticle URL: {url}\n\n"
    OUT.mkdir(exist_ok=True)
    (OUT / "article.md").write_text(header + body, encoding="utf-8")
    (OUT / "system-prompt.txt").write_text(PROMPT, encoding="utf-8")
    # Pack sections in order, splitting an oversized section at paragraph boundaries.
    chunks, current = [], ""
    for section in re.split(r"(?m)(?=^#{2,3} )", body):
        blocks = (
            [section]
            if len((header + section).split()) < 450
            else section.split("\n\n")
        )
        for block in blocks:
            block = block.strip()
            if not block:
                continue
            if len((header + block).split()) >= 450:
                raise ValueError("Oversized paragraph. Split it before uploading.")
            if current and len((header + current + "\n\n" + block).split()) >= 450:
                chunks.append(header + current)
                current = ""
            current = (current + "\n\n" + block).strip()
    if current:
        chunks.append(header + current)
    fingerprint = digest(json.dumps([chunks, 512, 0], ensure_ascii=False))
    folder = OUT / fingerprint[:16]
    folder.mkdir(exist_ok=True)
    parts = {}
    for i, chunk in enumerate(chunks):
        path = folder / f"youtube-{ID}-{i:02}.md"
        path.write_text(chunk, encoding="utf-8")
        parts[path] = {
            "article_id": ID,
            "index_fingerprint": fingerprint,
            "chunk_index": str(i),
            "chunk_count": str(len(chunks)),
            "chunk_hash": digest(chunk),
        }
    print(article["title"], url, sep="\n")
    print(
        f"1 article, {len(parts)} Markdown files. Words per file:",
        [len(c.split()) for c in chunks],
    )
    return url, fingerprint, parts


def inventory(stores, name, parts):
    found = {}
    for doc in stores.documents.list(parent=name):
        fields = {m.key: m.string_value for m in doc.custom_metadata or []}
        match = next((p for p, expected in parts.items() if expected == fields), None)
        if not match or match in found:
            raise RuntimeError(
                "Unexpected, duplicate or missing metadata in this test store. Inspect it before retrying."
            )
        if doc.state == types.DocumentState.STATE_FAILED:
            raise RuntimeError(f"Indexing failed for {doc.name}")
        found[match] = doc.state == types.DocumentState.STATE_ACTIVE
    return found


def index(client, fingerprint, parts):
    stores = client.file_search_stores
    label = "youtube-check-" + fingerprint[:16]
    existing = [s for s in stores.list() if s.display_name == label]
    if len(existing) > 1:
        raise RuntimeError(
            "Multiple matching test stores. Inspect them before continuing."
        )
    store = existing[0] if existing else stores.create(config={"display_name": label})
    name = store.name
    print("Store:", name, flush=True)
    found = inventory(stores, name, parts)
    for path, fields in parts.items():
        if path in found:
            continue
        print("Uploading", path.name, flush=True)
        op = stores.upload_to_file_search_store(
            file_search_store_name=name,
            file=str(path),
            config=types.UploadToFileSearchStoreConfig(
                display_name=path.name,
                mime_type="text/markdown",
                custom_metadata=[
                    {"key": k, "string_value": v} for k, v in fields.items()
                ],
                chunking_config={
                    "white_space_config": {
                        "max_tokens_per_chunk": 512,
                        "max_overlap_tokens": 0,
                    }
                },
            ),
        )
        deadline = time.monotonic() + 180
        while not op.done:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    "Upload pending. Wait and inspect the store before retrying."
                )
            time.sleep(3)
            op = client.operations.get(op)
        if op.error:
            raise RuntimeError(str(op.error))
    deadline = time.monotonic() + 90
    while True:
        found = inventory(stores, name, parts)
        if len(found) == len(parts) and all(found.values()):
            print(
                f"Metadata verified. Active files: {len(found)}. Estimated embedded chunks: {len(found)}."
            )
            return name
        if time.monotonic() > deadline:
            raise TimeoutError(
                "Some files are missing or still pending. Recheck later."
            )
        time.sleep(3)


def ask(client, name, url):
    # Only the question and the required prompt go to the model. The answer and
    # expected URL are not supplied in the query.
    result = client.models.generate_content(
        model=MODEL,
        contents=QUESTION,
        config=types.GenerateContentConfig(
            system_instruction=PROMPT,
            tools=[
                types.Tool(file_search=types.FileSearch(file_search_store_names=[name]))
            ],
        ),
    )
    answer = result.text or ""
    print("\n" + QUESTION + "\n" + answer)
    meta = result.candidates[0].grounding_metadata if result.candidates else None
    refs = (
        [
            g.retrieved_context
            for g in (meta.grounding_chunks or [])
            if g.retrieved_context
        ]
        if meta
        else []
    )
    print("Retrieved contexts:", len(refs))
    print("Source titles:", [r.title for r in refs])
    if not refs or not any(
        "Article URL:" in line and url in line for line in answer.splitlines()
    ):
        raise SystemExit(
            "Review required. Missing retrieval evidence or exact cited URL. Do not submit yet."
        )
    print(
        "Retrieval and citation checks passed. Verify the steps manually in AI Studio."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch-only", action="store_true")
    args = parser.parse_args()
    url, fingerprint, parts = prepare()
    if args.fetch_only:
        return
    key = (
        os.getenv("API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or getpass("Gemini API key (hidden): ")
    ).strip()
    if not key:
        raise SystemExit("No key supplied.")
    with genai.Client(api_key=key) as client:
        name = index(client, fingerprint, parts)
        instructions = f"""Build a minimal chat in AI Studio Preview. Call @google/genai on the server
with the project's server-side Gemini key. Never expose the key in browser code.
Use ai.models.generateContent with model {MODEL}, contents set to the user's message,
and config.tools set to [{{fileSearch: {{fileSearchStoreNames: ["{name}"]}}}}].
Use only this existing File Search store. No direct attachments or web search.
Show the user's question, the actual model answer including source URLs,
and a separate retrieval indicator based on candidates[0].groundingMetadata.groundingChunks.
If retrieval is absent show a warning. Never mock an answer or add citations yourself.
Set config.systemInstruction to the following text verbatim:

{PROMPT}"""
        (OUT / "build-prompt.txt").write_text(instructions, encoding="utf-8")
        ask(client, name, url)


if __name__ == "__main__":
    main()
