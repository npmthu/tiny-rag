"""Structure-aware Markdown chunking for Gemini File Search uploads."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from normalization import (
    CHUNKER_VERSION,
    PROVIDER_CHUNKING,
    content_fingerprint,
    next_fence,
    normalize_markdown,
)

MAX_CHUNK_WORDS = 449  # strictly under the 450-word project limit
MERGED_VERSION = "adjacent-sections-v1"
PREFERRED_MIN = 100
TARGET = (250, 350)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")


class InvalidArticle(ValueError):
    """The Markdown file lacks required article identity fields."""


@dataclass(frozen=True)
class Chunk:
    index: int
    text: str
    word_count: int
    sha256: str
    context_length: int

    @property
    def content(self) -> str:
        """Original payload without prefixed attribution and repeated ancestors."""
        return self.text[self.context_length :]


@dataclass(frozen=True)
class OversizedBlock:
    kind: str
    word_count: int
    heading_path: tuple[str, ...]


@dataclass(frozen=True)
class ChunkingResult:
    article_id: str
    title: str
    url: str
    chunks: tuple[Chunk, ...]
    oversized_blocks: tuple[OversizedBlock, ...]
    index_fingerprint: str
    source_sha256: str  # In-memory check against a fresh ScrapeOutcome only.


@dataclass(frozen=True)
class _Block:
    text: str
    path: tuple[tuple[int, str], ...]
    protected: bool
    kind: str


def _word_count(text: str) -> int:
    return len(text.split())


def _parse_blocks(body: str) -> list[_Block]:
    lines = body.splitlines()
    blocks: list[_Block] = []
    headings: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        match = _HEADING.match(line)
        if match:
            level, label = len(match.group(1)), match.group(2).strip()
            headings = [h for h in headings if h[0] < level]
            headings.append((level, label))
            i += 1
            continue
        if re.match(r"^\s*(`{3,}|~{3,})", line):
            marker_match = re.match(r"^\s*(`{3,}|~{3,})", line)
            marker = marker_match.group(1)
            block_lines = [line]
            i += 1
            while i < len(lines):
                block_lines.append(lines[i])
                close = re.match(r"^\s*(`{3,}|~{3,})\s*$", lines[i])
                i += 1
                if (
                    close
                    and close.group(1)[0] == marker[0]
                    and len(close.group(1)) >= len(marker)
                ):
                    break
            blocks.append(_Block("\n".join(block_lines), tuple(headings), True, "code"))
            continue
        if _TABLE_ROW.match(line):
            block_lines = []
            while i < len(lines) and (
                _TABLE_ROW.match(lines[i]) or not lines[i].strip()
            ):
                if lines[i].strip():
                    block_lines.append(lines[i])
                i += 1
            blocks.append(
                _Block("\n".join(block_lines), tuple(headings), True, "table")
            )
            continue
        if _LIST_ITEM.match(line):
            block_lines = []
            while (
                i < len(lines)
                and lines[i].strip()
                and (_LIST_ITEM.match(lines[i]) or lines[i][:1].isspace())
            ):
                block_lines.append(lines[i])
                i += 1
            blocks.append(_Block("\n".join(block_lines), tuple(headings), True, "list"))
            continue
        block_lines = [line]
        i += 1
        while i < len(lines) and lines[i].strip() and not _HEADING.match(lines[i]):
            if (
                re.match(r"^\s*(`{3,}|~{3,})", lines[i])
                or _TABLE_ROW.match(lines[i])
                or _LIST_ITEM.match(lines[i])
            ):
                break
            block_lines.append(lines[i])
            i += 1
        blocks.append(
            _Block("\n".join(block_lines), tuple(headings), False, "paragraph")
        )
    return blocks


def _render(title: str, url: str, path: tuple[tuple[int, str], ...], body: str) -> str:
    parts = [f"# {title}", f"Article URL: {url}"]
    parts.extend("#" * min(level + 1, 6) + " " + label for level, label in path)
    if body.strip():
        parts.append(body)
    return "\n\n".join(parts).strip() + "\n"


def _split_unprotected(text: str, capacity: int) -> list[str]:
    """Split prose at whitespace without losing source whitespace or words."""
    if capacity < 1:
        return [text]
    tokens = re.findall(r"\S+|\s+", text)
    result: list[str] = []
    current: list[str] = []
    words = 0
    for token in tokens:
        if token.isspace():
            current.append(token)
            continue
        if words >= capacity:
            result.append("".join(current).rstrip())
            current = []
            words = 0
        current.append(token)
        words += 1
    if current:
        result.append("".join(current).strip())
    return result


def _chunk(index: int, context: str, content: str) -> Chunk:
    text = context + content
    return Chunk(
        index,
        text,
        _word_count(text),
        hashlib.sha256(text.encode()).hexdigest(),
        len(context),
    )


def _hierarchy(title: str, url: str, body: str, max_words: int):
    """Original one-path-at-a-time strategy, retained for comparison."""
    blocks = _parse_blocks(body.strip())

    emitted: list[tuple[str, tuple[tuple[int, str], ...], str | None]] = []
    pending_path: tuple[tuple[int, str], ...] | None = None
    pending: list[str] = []
    oversized: list[OversizedBlock] = []

    def flush() -> None:
        nonlocal pending, pending_path
        if pending_path is not None and pending:
            emitted.append(("\n\n".join(pending), pending_path, None))
        pending, pending_path = [], None

    for block in blocks:
        path = block.path
        candidate = "\n\n".join([*pending, block.text])
        if pending_path != path:
            flush()
            pending_path = path
            candidate = block.text
        if _word_count(_render(title, url, path, candidate)) <= max_words:
            pending.append(block.text)
            continue
        flush()
        standalone_words = _word_count(_render(title, url, path, block.text))
        if standalone_words <= max_words:
            pending_path, pending = path, [block.text]
            continue
        base_words = _word_count(_render(title, url, path, ""))
        capacity = max_words - base_words
        if block.protected:
            oversized.append(
                OversizedBlock(
                    block.kind, standalone_words, tuple(label for _, label in path)
                )
            )
            emitted.append((block.text, path, block.kind))
            continue
        pieces = _split_unprotected(block.text, capacity)
        for piece in pieces:
            emitted.append((piece, path, None))

    flush()
    if not emitted:
        emitted.append(("", (), None))

    chunks: list[Chunk] = []
    for index, (content, path, _kind) in enumerate(emitted):
        context = _render(title, url, path, "") + "\n"
        chunks.append(_chunk(index, context, content.rstrip() + "\n"))
    return chunks, oversized


@dataclass(frozen=True)
class _Span:
    text: str
    parents: tuple[str, ...]
    level: int = 0  # Nonzero for a heading.


def _spans(body: str) -> list[_Span]:
    """Keep exact source slices. Only headings and gaps outside code can start a span."""
    spans = []
    parents = []
    fence = ""
    lines = body.split("\n")
    start = 0
    level = 0
    context = ()
    for i, line in enumerate(lines):
        previous = fence
        fence = next_fence(line, fence)
        if previous or not line.strip():
            continue
        heading = _HEADING.match(line)
        if not heading and (
            i == 0 or (lines[i - 1].strip() and not (level and i == start + 1))
        ):
            continue
        if line.startswith(("    ", "\t")) and lines[start].startswith(("    ", "\t")):
            continue  # Blank lines can also be part of an indented code block.
        if i > start:
            spans.append(_Span("\n".join(lines[start:i]) + "\n", context, level))
        start = i
        level = len(heading[1]) if heading else 0
        if heading:
            parents = [(n, h) for n, h in parents if n < level]
        context = tuple(h for _, h in parents)
        if heading:
            parents.append((level, line))
    if fence:
        raise InvalidArticle("unclosed code fence")
    spans.append(_Span("\n".join(lines[start:]), context, level))
    return spans


def _prefix(header: str, span: _Span) -> str:
    return header + "".join(heading + "\n\n" for heading in span.parents)


def _units(spans: list[_Span], header: str, limit: int):
    """Keep a heading and its entire subtree together when it fits."""
    units, oversized = [], []
    i = 0
    while i < len(spans):
        span = spans[i]
        capacity = limit - _word_count(_prefix(header, span))
        end = i + 1
        if span.level:
            while end < len(spans) and not 0 < spans[end].level <= span.level:
                end += 1
            section = "".join(s.text for s in spans[i:end])
            if _word_count(section) <= capacity:
                units.append(_Span(section, span.parents, span.level))
                i = end
                continue
        i += 1
        words = _word_count(span.text)
        if words <= capacity:
            units.append(span)
            continue
        # A long plain paragraph is splittable. Refuse to cut through markup.
        text = span.text
        if span.level or capacity < 1:
            kind = "heading"
        elif re.search(r"(?m)^(?: {4}|\t|\s*(?:~~~|`{3}))", text):
            kind = "code"
        elif "|" in text:
            kind = "table"
        elif _LIST_ITEM.match(text):
            kind = "list"
        elif any(char in text for char in "[`*_>"):
            kind = "markup"
        else:
            starts = [m.start() for m in re.finditer(r"\S+", text)]
            cuts = [0, *starts[capacity::capacity], len(text)]
            units.extend(_Span(text[a:b], span.parents) for a, b in pairwise(cuts))
            continue
        oversized.append(OversizedBlock(kind, words + limit - capacity, span.parents))
    return units, oversized


def _merged(header: str, body: str, limit: int):
    units, oversized = _units(_spans(body), header, limit)
    if oversized:
        return [], oversized  # An incomplete article must never look ready to index.

    # Find the least costly contiguous partition. Prefer a heading boundary over
    # breaking a procedure, and account for the prefix at each possible start.
    count = len(units)
    costs = [float("inf")] * count + [0]
    ends = [0] * count
    for i in reversed(range(count)):
        words = _word_count(_prefix(header, units[i]))
        crosses_topic = False
        for j in range(i, count):
            if (
                j > i
                and units[j].level
                and not units[j].parents
                and words >= PREFERRED_MIN
            ):
                crosses_topic = True
            words += _word_count(units[j].text)
            if words > limit:
                break
            distance = max(TARGET[0] - words, words - TARGET[1], 0)
            cost = 1 + (distance / 100) ** 2 + costs[j + 1]
            if crosses_topic and words > TARGET[1]:
                cost += 2  # Prefer a new top-level topic to start its own chunk.
            if words < PREFERRED_MIN:
                cost += 6
            if j + 1 < count:
                following = units[j + 1]
                if not following.level:
                    cost += 3
                    if following.text.lstrip().startswith(("![", "**![", "---")):
                        cost += 8
                elif following.parents:
                    cost += 0.5
                if units[j].level and len(units[j].text.strip().splitlines()) == 1:
                    cost += 8
            if cost < costs[i]:
                costs[i], ends[i] = cost, j + 1

    chunks = []
    start = 0
    while start < count:
        end = ends[start]
        context = _prefix(header, units[start])
        content = "".join(s.text for s in units[start:end])
        chunks.append(_chunk(len(chunks), context, content))
        start = end
    return chunks, []


def chunk_article(
    markdown: str, *, max_words: int = MAX_CHUNK_WORDS, strategy: str = "merged"
) -> ChunkingResult:
    """Use 'hierarchy' for the baseline or 'merged' for adjacent sections."""
    if not 1 <= max_words <= MAX_CHUNK_WORDS:
        raise ValueError(f"max_words must be between 1 and {MAX_CHUNK_WORDS}")
    normalized = normalize_markdown(markdown)
    match = re.match(r"# ([^\n]+)\n\nArticle URL: (https?://\S+)\n\n", normalized)
    if not match:
        raise InvalidArticle("expected an H1 title, Article URL and body")
    title, url = match.groups()
    identity = re.search(r"/articles/(\d+)(?:[-/?#]|$)", url)
    body = normalized[match.end() :]
    if not identity or not title.strip() or not body.strip():
        raise InvalidArticle("invalid article identity or empty content")
    header = match[0]
    if _word_count(header) >= max_words:
        raise InvalidArticle("no room for content after title and Article URL")

    config = {"max_words": max_words, "strategy": strategy}
    if strategy == "hierarchy":
        version = CHUNKER_VERSION
        chunks, oversized = _hierarchy(title, url, body, max_words)
    elif strategy == "merged":
        version = MERGED_VERSION
        config.update(preferred_min=PREFERRED_MIN, target=TARGET)
        chunks, oversized = _merged(header, body, max_words)
    else:
        raise ValueError(f"unknown chunking strategy: {strategy}")
    fingerprint = content_fingerprint(
        markdown,
        chunking_config=config,
        chunker_version=version,
        indexing_config={
            "white_space_config": PROVIDER_CHUNKING,
            "mime_type": "text/markdown",
        },
    )
    return ChunkingResult(
        identity[1],
        title,
        url,
        tuple(chunks),
        tuple(oversized),
        fingerprint,
        hashlib.sha256(markdown.encode()).hexdigest(),
    )


def chunk_file(
    path: Path, *, max_words: int = MAX_CHUNK_WORDS, strategy: str = "merged"
) -> ChunkingResult:
    return chunk_article(
        path.read_text(encoding="utf-8"), max_words=max_words, strategy=strategy
    )
