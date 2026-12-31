"""Gemini File Search adapter. Only this layer needs the provider SDK."""

import hashlib
import io
import re
import time

import httpx
import httpx2
from google import genai
from google.genai import errors, types

from metadata import NAMESPACE, ChunkMetadata, parse_metadata
from normalization import PROVIDER_CHUNKING
from sync import RemoteDocument

STORE_LABEL = NAMESPACE
PAGE_SIZE = 20
REQUEST_MS = 30_000
# Both HTTP transports are supported by the pinned SDK.
SDK_ERRORS = (
    errors.APIError,
    httpx.HTTPError,
    httpx2.HTTPError,
    OSError,
    RuntimeError,
    ValueError,
    LookupError,
)


class AmbiguousStore(RuntimeError):
    """Store ownership could not be established."""


class IndexingFailed(RuntimeError):
    """The provider explicitly reported a failed operation."""

    def __init__(self, operation_error):
        super().__init__("provider rejected indexing")
        code = (
            operation_error.get("code") if isinstance(operation_error, dict) else None
        )
        self.operation_code = code if type(code) is int else None


class IndexingTimeout(TimeoutError):
    """The application polling deadline elapsed, independently of HTTP timeouts."""


def make_client(api_key: str) -> genai.Client:
    if not api_key.strip():
        raise ValueError("API_KEY is required")
    return genai.Client(
        api_key=api_key.strip(),
        enterprise=False,
        http_options=types.HttpOptions(
            api_version="v1beta",
            timeout=REQUEST_MS,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _pages(pager):
    """Follow SDK continuation tokens even through short or empty pages."""
    seen = set()
    while True:
        yield from pager.page
        token = pager.config.get("page_token")
        if not token:
            return
        if token in seen:
            raise RuntimeError("repeated page token")
        seen.add(token)
        pager.next_page()


class GeminiStore:
    def __init__(
        self, client: genai.Client, *, dry_run: bool = False, timeout: float = 180
    ):
        self.client = client
        self.stores = client.file_search_stores
        self.dry_run = dry_run
        self.timeout = timeout
        self.name = self._select()

    def _find(self) -> str | None:
        pager = self.stores.list(config={"page_size": PAGE_SIZE})
        matches = [s.name for s in _pages(pager) if s.display_name == STORE_LABEL]
        if not matches:
            return None
        if len(matches) != 1 or not re.fullmatch(
            r"fileSearchStores/[\w-]+", matches[0] or ""
        ):
            raise AmbiguousStore("expected one identifiable dedicated store")
        return matches[0]

    def _select(self) -> str | None:
        existing = self._find()
        if existing or self.dry_run:
            return existing
        created = self.stores.create(config={"display_name": STORE_LABEL})
        # A concurrent creator or a not-yet-visible store must not receive writes.
        if not created.name or self._find() != created.name:
            raise AmbiguousStore("could not verify newly created store")
        return created.name

    def _check_name(self, name: str) -> str:
        prefix = f"{self.name}/documents/"
        if (
            not name
            or not name.startswith(prefix)
            or not re.fullmatch(r"[\w-]+", name[len(prefix) :])
        ):
            raise ValueError("document outside dedicated store")
        return name

    def inventory(self) -> tuple[RemoteDocument, ...]:
        if self.name is None:
            return ()
        pager = self.stores.documents.list(
            parent=self.name, config={"page_size": PAGE_SIZE}
        )
        records = []
        for doc in _pages(pager):
            # Preserve duplicates and non-string fields for the planner's validation.
            fields = []
            for field in doc.custom_metadata or ():
                fields.append((field.key, field.string_value))
                if field.string_value is not None and (
                    field.numeric_value is not None
                    or field.string_list_value is not None
                ):
                    # A union with two values is as ambiguous as a duplicated key.
                    fields.append((field.key, None))
            state = getattr(doc.state, "value", doc.state) or ""
            records.append(
                RemoteDocument(self._check_name(doc.name), state, tuple(fields))
            )
        return tuple(records)

    def upload(
        self, meta: ChunkMetadata, text: str
    ) -> types.UploadToFileSearchStoreOperation:
        if self.dry_run or not self.name:
            raise RuntimeError("writes disabled")
        data = text.encode("utf-8")
        if hashlib.sha256(data).hexdigest() != meta.chunk_hash:
            raise ValueError("upload content changed")
        config = types.UploadToFileSearchStoreConfig(
            display_name=f"{meta.article_id}-{meta.index_fingerprint[:12]}-{meta.chunk_index}.md",
            mime_type="text/markdown",
            custom_metadata=[
                types.CustomMetadata(key=key, string_value=value)
                for key, value in meta.as_strings().items()
            ],
            chunking_config=types.ChunkingConfig(
                white_space_config=types.WhiteSpaceConfig(**PROVIDER_CHUNKING)
            ),
        )
        return self.stores.upload_to_file_search_store(
            file_search_store_name=self.name, file=io.BytesIO(data), config=config
        )

    def wait(
        self, operation: types.UploadToFileSearchStoreOperation, *, deadline: float
    ) -> str | None:
        """Bound polling. Successful completion still requires inventory verification."""
        while not operation.done:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IndexingTimeout("indexing still pending")
            time.sleep(min(2, remaining))
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                raise IndexingTimeout("indexing still pending")
            operation = self.client.operations.get(
                operation,
                config={"http_options": {"timeout": min(REQUEST_MS, remaining_ms)}},
            )
        if operation.error is not None:
            raise IndexingFailed(operation.error)
        response = operation.response
        if response and response.parent and response.parent != self.name:
            raise ValueError("unexpected upload parent")
        name = response.document_name if response else None
        if name and "/" not in name:
            name = f"{self.name}/documents/{name}"
        return self._check_name(name) if name else None

    def delete(self, document: RemoteDocument) -> None:
        if self.dry_run or not self.name:
            raise RuntimeError("writes disabled")
        if parse_metadata(
            document.custom_metadata
        ) is None or document.state.removeprefix("STATE_") not in {"ACTIVE", "FAILED"}:
            raise ValueError("unsafe cleanup target")
        self.stores.documents.delete(
            name=self._check_name(document.name), config={"force": True}
        )
