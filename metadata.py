"""String fields stored in Gemini custom_metadata. No SDK dependency."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from chunker import Chunk, ChunkingResult

NAMESPACE = "optisigns-help-en-us"
SCHEMA_VERSION = "1"
# Accept raw pairs so duplicate keys can be detected before converting to a dict.
Fields = Mapping[str, object] | Sequence[tuple[str, object]] | None


class MetadataError(ValueError):
    """An owned record cannot safely participate in reconciliation."""

    article_id: str | None = None


@dataclass(frozen=True)
class ChunkMetadata:
    article_id: str
    index_fingerprint: str
    chunk_index: str
    chunk_count: str
    chunk_hash: str
    source_url: str
    namespace: str
    schema_version: str

    def __post_init__(self):
        if any(not isinstance(value, str) for value in vars(self).values()):
            raise MetadataError("metadata values must be strings")
        if self.namespace != NAMESPACE or self.schema_version != SCHEMA_VERSION:
            raise MetadataError("unsupported namespace or schema")
        if not re.fullmatch(r"[1-9][0-9]*", self.article_id):
            raise MetadataError("invalid article ID")
        if not re.fullmatch(
            rf"https://support\.optisigns\.com/hc/en-us/articles/{self.article_id}(?:[-/?#]\S*)?",
            self.source_url,
        ):
            raise MetadataError("source URL does not match article ID")
        if not all(
            re.fullmatch(r"[0-9a-f]{64}", h)
            for h in (self.index_fingerprint, self.chunk_hash)
        ):
            raise MetadataError("invalid SHA-256 digest")
        if not re.fullmatch(r"[1-9][0-9]{0,8}", self.chunk_count):
            raise MetadataError("invalid chunk count")
        if not re.fullmatch(r"0|[1-9][0-9]{0,8}", self.chunk_index) or int(
            self.chunk_index
        ) >= int(self.chunk_count):
            raise MetadataError("invalid zero-based chunk index")

    def as_strings(self) -> dict[str, str]:
        return asdict(self)


def build_metadata(article: ChunkingResult, chunk: Chunk) -> ChunkMetadata:
    return ChunkMetadata(
        namespace=NAMESPACE,
        schema_version=SCHEMA_VERSION,
        article_id=article.article_id,
        index_fingerprint=article.index_fingerprint,
        chunk_index=str(chunk.index),
        chunk_count=str(len(article.chunks)),
        chunk_hash=chunk.sha256,
        source_url=article.url,
    )


def parse_metadata(fields: Fields) -> ChunkMetadata | None:
    """Return None for foreign documents. Reject ambiguous owned records."""
    try:
        pairs = (
            list(fields.items()) if isinstance(fields, Mapping) else list(fields or ())
        )
        values = dict(pairs)
    except (TypeError, ValueError) as exc:
        raise MetadataError("unreadable metadata fields") from exc
    if not any(key == "namespace" and value == NAMESPACE for key, value in pairs):
        return None
    try:
        if len(values) != len(pairs):
            raise MetadataError("duplicate metadata key")
        return ChunkMetadata(**values)
    except (TypeError, MetadataError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, MetadataError)
            else "missing or unexpected metadata fields"
        )
        error = MetadataError(reason)
        ids = [v for k, v in pairs if k == "article_id"]
        if (
            len(ids) == 1
            and isinstance(ids[0], str)
            and re.fullmatch(r"[1-9][0-9]*", ids[0])
        ):
            error.article_id = ids[0]
        raise error from exc
