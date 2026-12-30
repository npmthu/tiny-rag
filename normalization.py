"""Deterministic Markdown normalization and indexing fingerprints."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping

NORMALIZATION_VERSION = "markdown-normalization-v2"
CHUNKER_VERSION = "markdown-hierarchy-v1"
PROVIDER_CHUNKING = {"max_tokens_per_chunk": 512, "max_overlap_tokens": 0}

_BAD_ARTICLE_LINK = re.compile(
    r"(?<!!)\[([^\]]*)\]\((?:[^\s)]*/)?articles/undefined(?:[/?#][^\s)]*)?\)",
    re.IGNORECASE,
)


def next_fence(line: str, marker: str) -> str:
    """A closing fence must use the same character and at least the opener's length."""
    if marker:
        stripped = line.strip()
        if len(stripped) >= len(marker) and not stripped.strip(marker[0]):
            return ""
        return marker
    match = re.match(r"^\s*(`{3,}|~{3,})", line)
    return match[1] if match else ""


def normalize_markdown(markdown: str) -> str:
    """Canonicalize line endings and outer prose whitespace without reflowing code."""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output: list[str] = []
    fence = ""
    in_indented_code = False
    blank_count = 0
    for i, line in enumerate(lines):
        previous = fence
        fence = next_fence(line, fence)
        if previous or fence:
            output.append(line)
            in_indented_code = False
            blank_count = 0
        elif line.startswith(("    ", "\t")):
            in_indented_code = True
            output.append(line)
            blank_count = 0
        elif not line.strip() and in_indented_code:
            output.append(line)
        else:
            in_indented_code = False
            hard_break = (
                line.endswith("  ") and i + 1 < len(lines) and lines[i + 1].strip()
            )
            line = unicodedata.normalize("NFC", line.replace("\xa0", " ")).rstrip()
            line = _BAD_ARTICLE_LINK.sub(r"\1", line)
            if not line:
                blank_count += 1
                if blank_count <= 1:
                    output.append("")
            else:
                blank_count = 0
                output.append(line + ("  " if hard_break else ""))
    while output and not output[0].strip():
        output.pop(0)
    while output and not output[-1].strip():
        output.pop()
    return "\n".join(output) + "\n"


def content_fingerprint(
    markdown: str,
    *,
    chunking_config: Mapping[str, object],
    indexing_config: Mapping[str, object],
    chunker_version: str = CHUNKER_VERSION,
) -> str:
    """Hash canonical content and explicit algorithm/provider configuration."""
    payload = {
        "content": normalize_markdown(markdown),
        "normalization_version": NORMALIZATION_VERSION,
        "chunker_version": chunker_version,
        "chunking_config": dict(chunking_config),
        "indexing_config": dict(indexing_config),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
