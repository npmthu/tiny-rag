"""Fetch OptiSigns help-center articles and save them as clean Markdown."""
import argparse
import hashlib
import logging
import re
import sys
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify

API_URL = "https://support.optisigns.com/api/v2/help_center/en-us/articles.json?per_page=100"
MIN_ARTICLES = 30
log = logging.getLogger("scraper")


@dataclass(frozen=True)
class Document:
    article_id: int
    url: str
    path: Path
    sha256: str


class ScrapeStatus(StrEnum):
    FRESH = "fresh"
    REUSED = "reused"
    FAILED = "failed"


@dataclass(frozen=True)
class ScrapeOutcome:
    """Result for one listed article; only FRESH is eligible for remote sync."""

    article_id: int
    url: str
    status: ScrapeStatus
    path: Path | None = None
    sha256: str | None = None
    error: str | None = None


def get(client: httpx.Client, url: str, attempts: int = 4) -> httpx.Response:
    for attempt in range(1, attempts + 1):
        try:
            response = client.get(url)
            if response.status_code != 429 and response.status_code < 500:
                response.raise_for_status()
                return response
            wait = response.headers.get("Retry-After", "")
            delay = int(wait) if wait.isdigit() else 2**attempt
        except httpx.TransportError:
            delay = 2**attempt
        if attempt < attempts:
            time.sleep(delay)
    raise RuntimeError(f"giving up after {attempts} attempts: {url}")


def fetch_articles(client: httpx.Client, limit: int | None = None):
    url, count = API_URL, 0
    if limit and 0 < limit < 100:
        url = str(httpx.URL(API_URL).copy_set_param("per_page", limit))
    while url:
        page = get(client, url).json()
        for article in page["articles"]:
            if article.get("draft"):
                continue
            yield article
            count += 1
            if limit and count >= limit:
                return
        url = page.get("next_page")


def code_language(pre) -> str:
    for node in (pre, pre.find("code")):
        for name in (node.get("class", []) if node else []):
            if name.startswith("language-"):
                return name.removeprefix("language-")
    return ""


def to_markdown(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "aside", "form", "noscript"]):
        tag.decompose()
    for frame in soup("iframe"):  # keep embedded videos as links
        src = frame.get("src")
        if src:
            link = soup.new_tag("a", href=src)
            link.string = "Embedded video"
            frame.replace_with(link)
        else:
            frame.decompose()
    for image in soup("img"):  # inline base64 images are noise for retrieval
        if image.get("src", "").startswith("data:"):
            image.decompose()
    for link in soup.find_all("a", href=True):
        if re.search(r"/articles/undefined(?:[/?#]|$)", link["href"], re.IGNORECASE):
            link.unwrap()  # retain the visible anchor text
    text = markdownify(str(soup), heading_style="ATX", bullets="-",
                       code_language_callback=code_language,
                       keep_inline_images_in=["a", "td", "th", "h1", "h2", "h3",
                                              "h4", "h5", "h6"])
    return tidy(text)


def tidy(text: str) -> str:
    """Collapse extra blank lines, leaving fenced code blocks untouched."""
    parts = re.split(r"(```.*?```)", text, flags=re.DOTALL)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"\n\s*\n(\s*\n)+", "\n\n", parts[i].replace("\xa0", " "))
    return "".join(parts).strip()


def html_body(client: httpx.Client, url: str) -> str:
    """Return the article body from the public page, or "" if unavailable."""
    try:
        page = BeautifulSoup(get(client, url).text, "html.parser")
    except (httpx.HTTPError, RuntimeError) as error:
        log.warning("HTML fallback failed for %s: %s", url, error)
        return ""
    node = page.select_one(".article-body")
    return node.decode_contents() if node else ""


def convert(html: str) -> str:
    """Markdown for a usable body; "" if it fails validation."""
    try:
        markdown = to_markdown(html)
    except (ValueError, RecursionError) as error:
        log.warning("conversion failed: %s", error)
        return ""
    return markdown if validate_body(markdown) else ""


def validate_body(markdown: str) -> bool:
    """Reject empty bodies and unmistakable whole-page error responses.

    Individual words such as "error", "Cloudflare", and "CAPTCHA" are valid
    support content and are deliberately not rejection signals.
    """
    body = markdown.strip()
    if not re.search(r"\w", body):
        return False
    compact = re.sub(r"[\s.!:]+", " ", body).strip().casefold()
    exact_errors = {
        "access denied", "403 forbidden", "404 not found", "page not found",
        "not found", "service unavailable", "temporarily unavailable",
        "just a moment cloudflare", "attention required cloudflare",
    }
    return compact not in exact_errors


def valid_source(article: dict) -> tuple[bool, str]:
    try:
        article_id = int(article["id"])
    except (KeyError, TypeError, ValueError):
        return False, "missing or invalid article id"
    title = article.get("title")
    url = article.get("html_url")
    parsed = urlparse(url or "")
    if not isinstance(title, str) or not title.strip():
        return False, "missing article title"
    if (parsed.scheme != "https" or parsed.netloc != "support.optisigns.com"
            or not re.match(rf"^/hc/en-us/articles/{article_id}(?:-|/|$)", parsed.path)):
        return False, "article URL does not match its id"
    return True, ""


def save(article: dict, out_dir: Path, client: httpx.Client) -> ScrapeOutcome:
    valid, error = valid_source(article)
    if not valid:
        try:
            article_id = int(article.get("id", -1))
        except (TypeError, ValueError):
            article_id = -1
        log.warning("invalid article source id=%s: %s", article_id, error)
        return ScrapeOutcome(article_id, str(article.get("html_url") or ""), ScrapeStatus.FAILED, error=error)
    article_id, url = int(article["id"]), article["html_url"]
    path = out_dir / f"{article_id}.md"
    title = (article.get("title") or "").strip()
    body = convert(article.get("body") or "") if title else ""
    if not body and title:
        body = convert(html_body(client, url))
    if body and validate_body(body):
        content = f"# {title}\n\nArticle URL: {url}\n\n{body}\n"
        temp = path.with_suffix(".tmp")
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)  # never leaves a half-written file
        digest = hashlib.sha256(content.encode()).hexdigest()
        return ScrapeOutcome(article_id, url, ScrapeStatus.FRESH, path, digest)
    elif path.exists():
        log.warning("refresh failed; keeping local last-good copy (not sync eligible): %s", url)
        return ScrapeOutcome(article_id, url, ScrapeStatus.REUSED, path,
                             hashlib.sha256(path.read_bytes()).hexdigest(), "source content failed validation")
    else:
        log.warning("no usable content: %s", url)
        return ScrapeOutcome(article_id, url, ScrapeStatus.FAILED, error="source content failed validation")


def scrape(out_dir: Path, client: httpx.Client, limit: int | None = None) -> list[ScrapeOutcome]:
    out_dir.mkdir(parents=True, exist_ok=True)
    return [save(a, out_dir, client) for a in fetch_articles(client, limit)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("articles"))
    parser.add_argument("--limit", type=int, help="for quick local runs")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        documents = scrape(args.out, client, args.limit)
    fresh = sum(d.status is ScrapeStatus.FRESH for d in documents)
    reused = sum(d.status is ScrapeStatus.REUSED for d in documents)
    failed = sum(d.status is ScrapeStatus.FAILED for d in documents)
    log.info("fresh=%d reused=%d failed=%d dir=%s", fresh, reused, failed, args.out)
    required = min(MIN_ARTICLES, args.limit or MIN_ARTICLES)
    return 0 if fresh >= required and failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
