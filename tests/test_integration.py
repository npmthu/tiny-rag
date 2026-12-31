"""Use the real SDK value types and pager with mocked network methods."""

import json
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from google.genai import errors, pagers, types

import main
from chunker import chunk_article
from executor import execute_sync
from gemini_store import STORE_LABEL, GeminiStore, make_client
from metadata import NAMESPACE, build_metadata, parse_metadata
from scraper import ScrapeOutcome, ScrapeStatus
from sync import LocalArticle

STORE = "fileSearchStores/help-123"
PREFIX = STORE + "/documents/"
TARGET = types.FileSearchStore(name=STORE, display_name=STORE_LABEL)


def article(i=1, body="Set up your player."):
    url = f"https://support.optisigns.com/hc/en-us/articles/{i}-guide"
    result = chunk_article(f"# Guide\n\nArticle URL: {url}\n\n{body}\n")
    return LocalArticle(
        ScrapeOutcome(i, url, ScrapeStatus.FRESH, sha256=result.source_sha256), result
    )


def document(article, name="new", state="ACTIVE", index=0):
    meta = build_metadata(article.result, article.result.chunks[index])
    return types.Document(
        name=PREFIX + name,
        state="STATE_" + state,
        custom_metadata=[
            types.CustomMetadata(key=k, string_value=v)
            for k, v in meta.as_strings().items()
        ],
    )


def operation(name="new", *, done=True, error=None):
    return types.UploadToFileSearchStoreOperation(
        name=STORE + "/upload/operations/test",
        done=done,
        error=error,
        response={"parent": STORE, "document_name": PREFIX + name}
        if done and not error
        else None,
    )


def pages(*parts, stores=False):
    kind = "file_search_stores" if stores else "documents"
    model = (
        types.ListFileSearchStoresResponse if stores else types.ListDocumentsResponse
    )

    def response(i):
        if isinstance(parts[i], Exception):
            raise parts[i]
        token = str(i + 1) if i + 1 < len(parts) else None
        return model(**{kind: parts[i]}, next_page_token=token)

    def fetch(*, config):
        assert config["page_size"] == 20
        return response(int(config["page_token"]))

    return pagers.Pager(kind, fetch, response(0), {"page_size": 20})


@pytest.fixture
def client(monkeypatch):
    sdk = MagicMock()
    sdk.__enter__.return_value = sdk
    sdk.file_search_stores.list.side_effect = lambda **kwargs: pages(
        [TARGET], stores=True
    )
    sdk.file_search_stores.upload_to_file_search_store.return_value = operation()
    monkeypatch.setattr("gemini_store.genai.Client", Mock(return_value=sdk))
    monkeypatch.setattr("gemini_store.time.sleep", lambda _: None)
    return sdk


def test_auth_and_single_attempt(client):
    from google import genai

    assert make_client("fake-key") is client
    kwargs = genai.Client.call_args.kwargs
    assert kwargs["api_key"] == "fake-key"
    assert kwargs["http_options"].retry_options.attempts == 1
    assert kwargs["http_options"].timeout > 0


def test_pagination_across_empty_pages_and_metadata_round_trip(client):
    stores = client.file_search_stores
    stores.list.side_effect = [pages([], [TARGET], stores=True)]
    local = article()
    stores.documents.list.return_value = pages(
        [document(local, "a")], [], [document(local, "b")]
    )
    records = GeminiStore(client).inventory()
    stores.list.assert_called_once_with(config={"page_size": 20})
    stores.documents.list.assert_called_once_with(
        parent=STORE, config={"page_size": 20}
    )
    assert [d.name for d in records] == [PREFIX + "a", PREFIX + "b"]
    assert parse_metadata(records[1].custom_metadata) == build_metadata(
        local.result, local.result.chunks[0]
    )
    stores.create.assert_not_called()


def test_store_created_once_and_reused(client):
    stores = client.file_search_stores
    stores.list.side_effect = [
        pages([], stores=True),
        pages([TARGET], stores=True),
        pages([TARGET], stores=True),
    ]
    stores.create.return_value = TARGET
    assert GeminiStore(client).name == GeminiStore(client).name == STORE
    stores.create.assert_called_once_with(config={"display_name": STORE_LABEL})


def test_duplicate_store_even_on_a_later_page_aborts(client):
    stores = client.file_search_stores
    other = types.FileSearchStore(
        name="fileSearchStores/other", display_name=STORE_LABEL
    )
    stores.list.side_effect = [pages([TARGET], [other], stores=True)]
    report = execute_sync(client, [article()])
    assert not report.complete and report.blocked == 1
    stores.create.assert_not_called()
    stores.documents.list.assert_not_called()
    stores.upload_to_file_search_store.assert_not_called()


def test_store_pagination_error_never_creates(client):
    stores = client.file_search_stores
    stores.list.side_effect = [pages([], TimeoutError(), stores=True)]
    assert not execute_sync(client, [article()]).complete
    stores.create.assert_not_called()


def test_partial_document_inventory_is_never_used(client):
    stores = client.file_search_stores
    stores.documents.list.return_value = pages([document(article())], TimeoutError())
    report = execute_sync(client, [article(), article(2)])
    assert not report.complete and report.error == "initial_inventory_failed"
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


def test_upload_configuration_polling_and_unchanged_rerun(client):
    stores = client.file_search_stores
    local = article()
    doc = document(local)
    stores.documents.list.side_effect = [pages([]), pages([doc]), pages([doc])]
    stores.upload_to_file_search_store.return_value = operation(done=False)
    client.operations.get.return_value = operation()
    report = execute_sync(client, [local])
    assert report.complete and report.added == 1
    assert (
        report.files_indexed_this_run
        == report.summary()["estimated_embedded_chunks_this_run"]
        == 1
    )
    client.operations.get.assert_called_once()
    kwargs = stores.upload_to_file_search_store.call_args.kwargs
    assert kwargs["file_search_store_name"] == STORE
    assert kwargs["file"].getvalue() == local.result.chunks[0].text.encode()
    config = kwargs["config"]
    assert config.mime_type == "text/markdown"
    assert config.display_name.endswith(".md")
    assert len(config.custom_metadata) == 8
    assert config.custom_metadata == doc.custom_metadata
    assert all(isinstance(m.string_value, str) for m in config.custom_metadata)
    whitespace = config.chunking_config.white_space_config
    assert (whitespace.max_tokens_per_chunk, whitespace.max_overlap_tokens) == (512, 0)
    rerun = execute_sync(client, [local])
    assert rerun.complete and rerun.skipped == 1
    assert rerun.planned_uploads == rerun.files_indexed_this_run == 0
    assert stores.documents.list.call_count == 3
    stores.upload_to_file_search_store.assert_called_once()
    stores.documents.delete.assert_not_called()


def test_multiple_articles_share_two_inventories(client):
    stores = client.file_search_stores
    articles = [article(i) for i in range(1, 22)]
    docs = [document(a, str(a.outcome.article_id)) for a in articles]
    stores.documents.list.side_effect = [pages([]), pages(docs[:20], docs[20:])]

    def upload(*, config, **kwargs):
        fields = {m.key: m.string_value for m in config.custom_metadata}
        return operation(fields["article_id"])

    stores.upload_to_file_search_store.side_effect = upload
    report = execute_sync(client, articles)
    assert report.complete and report.added == report.files_indexed_this_run == 21
    assert stores.documents.list.call_count == 2


@pytest.mark.parametrize("state", ["PENDING", "FAILED"])
def test_terminal_operation_still_requires_active_replacement(client, state):
    stores = client.file_search_stores
    old, local = document(article(body="old"), "old"), article()
    stores.documents.list.side_effect = [
        pages([old]),
        pages([old, document(local, state=state)]),
    ]
    report = execute_sync(client, [local])
    assert not report.complete and report.updated == report.files_indexed_this_run == 0
    assert (report.pending if state == "PENDING" else report.failed) == 1
    stores.documents.delete.assert_not_called()


def test_timeout_and_operation_failure_preserve_old_even_if_new_document_appears(
    client,
):
    stores = client.file_search_stores
    old, local = document(article(body="old"), "old"), article()
    stores.documents.list.side_effect = [pages([old]), pages([old, document(local)])]
    stores.upload_to_file_search_store.return_value = operation(done=False)
    report = execute_sync(client, [local], timeout=0)
    assert not report.complete and report.pending == 1 and report.cleanup_pending == 1
    client.operations.get.assert_not_called()
    stores.upload_to_file_search_store.assert_called_once()
    stores.documents.delete.assert_not_called()

    stores.documents.list.side_effect = [pages([old]), pages([old, document(local)])]
    stores.upload_to_file_search_store.return_value = operation(error={"code": 13})
    report = execute_sync(client, [local])
    assert not report.complete and report.failed == 1 and report.updated == 0
    stores.documents.delete.assert_not_called()


def test_uncertain_write_is_never_retried_and_reconciles_on_next_run(client):
    stores = client.file_search_stores
    old, local = document(article(body="old"), "old"), article()
    both = [old, document(local)]
    stores.documents.list.side_effect = [
        pages([old]),
        pages(both),
        pages(both),
        pages(both),
    ]
    stores.upload_to_file_search_store.side_effect = httpx.ReadTimeout(
        "request timed out"
    )
    report = execute_sync(client, [local])
    assert report.error == "upload_unconfirmed" and report.pending == 1
    stores.documents.delete.assert_not_called()
    rerun = execute_sync(client, [local])
    assert rerun.complete and rerun.repaired == 1 and rerun.documents_deleted == 1
    stores.upload_to_file_search_store.assert_called_once()
    stores.documents.delete.assert_called_once_with(
        name=old.name, config={"force": True}
    )


def test_interrupted_batch_logs_attempts_and_remote_acceptance(client, capsys):
    articles = [article(i) for i in range(100, 110)]
    stores = client.file_search_stores
    stores.documents.list.side_effect = [
        pages([]),
        pages([document(articles[0]), document(articles[1], "accepted")]),
    ]
    stores.upload_to_file_search_store.side_effect = [
        operation(),
        errors.ClientError(
            429, {"error": {"message": "private data", "status": "RESOURCE_EXHAUSTED"}}
        ),
    ]
    report = execute_sync(client, articles)
    assert report.error == "upload_unconfirmed"
    assert report.files_indexed_this_run == 1 and report.pending == 9
    assert stores.upload_to_file_search_store.call_count == 2
    stores.documents.delete.assert_not_called()
    stderr = capsys.readouterr().err
    assert "private data" not in stderr
    error, progress, observation = map(json.loads, stderr.splitlines())
    assert error["event"] == "upload_unconfirmed"
    assert error["article_id"] == "101" and error["chunk_index"] == 0
    assert error["http_status"] == 429 and error["retry_count"] == 0
    assert error["provider_status"] == "RESOURCE_EXHAUSTED"
    assert error["elapsed_upload_seconds"] >= 0
    assert error["elapsed_indexing_seconds"] is None
    assert progress["completed_uploads"] == 1
    assert progress["attempted_uploads"] == 2
    assert progress["unattempted_uploads"] == 8
    assert progress["remaining_uploads"] == 9
    assert progress["stopped"] and progress["estimated_completion_utc"] is None
    assert observation["event"] == "inventory_observation"
    assert observation["article_id"] == "101"
    assert observation["provider_state"] == "ACTIVE"


def test_upload_error_does_not_hide_poll_timeout(client, capsys):
    stores = client.file_search_stores
    stores.documents.list.side_effect = [pages([]), pages([])]
    stores.upload_to_file_search_store.side_effect = [
        operation(done=False),
        httpx.ReadTimeout("private data"),
    ]
    report = execute_sync(client, [article(), article(2)], timeout=0)
    assert report.error == "upload_unconfirmed"
    upload, poll, progress, *_ = map(json.loads, capsys.readouterr().err.splitlines())
    assert upload["error_type"] == "ReadTimeout"
    assert poll["error_type"] == "IndexingTimeout"
    assert poll["article_id"] == "1" and poll["event"] == "indexing_unconfirmed"
    assert poll["provider_state"] == "PENDING" and poll["timeout_seconds"] == 0
    assert poll["operation_name"] == STORE + "/upload/operations/test"
    assert poll["elapsed_indexing_seconds"] >= 0
    assert progress["completed_uploads"] == 0 and progress["eta_seconds"] is None


def test_operation_failure_only_logs_safe_fields(client, capsys):
    stores = client.file_search_stores
    stores.documents.list.side_effect = [pages([]), pages([])]
    failed = operation(error={"code": 13, "message": "private"})
    failed.name += "?key=private"
    stores.upload_to_file_search_store.return_value = failed
    assert execute_sync(client, [article()]).failed == 1
    stderr = capsys.readouterr().err
    assert "private" not in stderr
    event = json.loads(stderr.splitlines()[0])
    assert event["operation_name"] is None and event["http_status"] is None
    assert event["operation_error_code"] == 13
    assert event["provider_state"] == "FAILED"


def test_progress_after_each_batch_including_final_partial_batch(
    client, capsys, monkeypatch
):
    stores = client.file_search_stores
    articles = [article(i) for i in range(100, 110)]
    stores.documents.list.side_effect = [
        pages([]),
        pages([document(a, str(a.outcome.article_id)) for a in articles]),
    ]
    elapsed = 0
    monkeypatch.setattr("executor.monotonic", lambda: elapsed)

    def upload(**kwargs):
        nonlocal elapsed
        elapsed += 2
        return operation(kwargs["config"].display_name.split("-")[0])

    stores.upload_to_file_search_store.side_effect = upload
    report = execute_sync(client, articles)
    assert report.complete and report.files_indexed_this_run == 10
    first, last = map(json.loads, capsys.readouterr().err.splitlines())
    assert first["event"] == last["event"] == "batch_progress"
    assert first["batch"] == 1 and first["completed_uploads"] == 8
    assert first["remaining_uploads"] == 2 and first["uploads_per_minute"] == 30
    assert first["eta_seconds"] == 4 and first["estimated_completion_utc"]
    assert last["batch"] == 2 and last["completed_uploads"] == 10
    assert last["remaining_uploads"] == last["eta_seconds"] == 0
    assert stores.documents.list.call_count == 2


def test_verification_pagination_failure_cannot_authorize_cleanup(client):
    stores = client.file_search_stores
    old, local = document(article(body="old"), "old"), article()
    stores.documents.list.side_effect = [
        pages([old]),
        pages([old, document(local)], RuntimeError()),
    ]
    report = execute_sync(client, [local])
    assert report.error == "verification_inventory_failed" and not report.complete
    assert report.files_indexed_this_run == 0
    stores.documents.delete.assert_not_called()


def test_partial_replacement_never_deletes_previous_version(client):
    stores = client.file_search_stores
    old, local = document(article(), "old"), article(body="text " * 500)
    stores.documents.list.side_effect = [pages([old]), pages([old, document(local)])]
    stores.upload_to_file_search_store.side_effect = [operation(), operation("missing")]
    report = execute_sync(client, [local])
    assert report.pending == 1 and report.files_indexed_this_run == 1
    assert not report.complete and report.updated == 0
    stores.documents.delete.assert_not_called()


def test_cleanup_follows_verified_update_only_and_ignores_foreign_records(client):
    stores = client.file_search_stores
    old, local = document(article(body="old"), "old"), article()
    foreign = types.Document(name=PREFIX + "foreign", state="STATE_ACTIVE")
    initial = [old, foreign, document(article(3), "out-of-scope")]
    stores.documents.list.side_effect = [
        pages(initial),
        pages([*initial, document(local)]),
    ]
    report = execute_sync(client, [local])
    assert report.complete and report.updated == report.documents_deleted == 1
    assert not report.cleanup_pending
    stores.documents.delete.assert_called_once_with(
        name=old.name, config={"force": True}
    )
    assert [c[0] for c in stores.mock_calls] == [
        "list",
        "documents.list",
        "upload_to_file_search_store",
        "documents.list",
        "documents.delete",
    ]


def test_cleanup_only_duplicate_and_deletion_error(client):
    stores = client.file_search_stores
    local = article()
    duplicates = [document(local, "b"), document(local, "a")]
    stores.documents.list.side_effect = [pages(duplicates), pages(duplicates)]
    stores.documents.delete.side_effect = TimeoutError()
    report = execute_sync(client, [local])
    assert not report.complete and report.cleanup_pending == 1
    assert report.documents_deleted == report.repaired == 0
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_called_once_with(
        name=PREFIX + "b", config={"force": True}
    )


@pytest.mark.parametrize(
    "kind", ["wrong_hash", "duplicate_key", "bad_namespace", "wrong_name"]
)
def test_mismatched_receipt_or_metadata_prevents_cleanup(client, kind):
    stores = client.file_search_stores
    old, local = document(article(body="old"), "old"), article()
    new = document(local)
    if kind == "duplicate_key":
        new.custom_metadata.append(
            types.CustomMetadata(key="namespace", string_value=NAMESPACE)
        )
    elif kind == "wrong_hash":
        next(m for m in new.custom_metadata if m.key == "chunk_hash").string_value = (
            "0" * 64
        )
    elif kind == "bad_namespace":
        next(
            m for m in new.custom_metadata if m.key == "namespace"
        ).string_value = "foreign"
    else:
        stores.upload_to_file_search_store.return_value = operation("other")
    stores.documents.list.side_effect = [pages([old]), pages([old, new])]
    report = execute_sync(client, [local])
    assert not report.complete and report.updated == report.files_indexed_this_run == 0
    stores.documents.delete.assert_not_called()


def test_malformed_managed_record_blocks_mutations(client):
    stores = client.file_search_stores
    bad = document(article())
    bad.custom_metadata = [
        types.CustomMetadata(key="namespace", string_value=NAMESPACE)
    ]
    stores.documents.list.return_value = pages([bad])
    report = execute_sync(client, [article()])
    assert not report.complete and report.blocked == 1
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


def test_preview_with_no_store_or_with_cleanup_is_read_only(client):
    stores = client.file_search_stores
    stores.list.side_effect = [pages([], stores=True), pages([TARGET], stores=True)]
    local = article()
    absent = execute_sync(client, [local], dry_run=True)
    assert absent.complete and absent.planned_uploads == 1 and absent.added == 0
    stores.documents.list.assert_not_called()
    stores.documents.list.return_value = pages(
        [document(local, "a"), document(local, "b")]
    )
    duplicate = execute_sync(client, [local], dry_run=True)
    assert duplicate.complete and duplicate.cleanup_pending == 1
    stores.create.assert_not_called()
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


def test_missing_api_key_exits_nonzero_and_exports_report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("API_KEY", raising=False)
    assert main.main([]) == 1
    report = json.loads(main.REPORT.read_text())
    assert report["error"] == "missing_api_key"
    assert report["duration_seconds"] >= 0 and report["timestamp"]


def test_previously_skipped_article_changes_during_indexing(client):
    stores = client.file_search_stores
    unchanged, new = article(), article(2)
    initial = document(unchanged, "existing")
    stores.documents.list.side_effect = [pages([initial]), pages([document(new)])]
    report = execute_sync(client, [unchanged, new])
    assert not report.complete and report.pending == 1
    assert report.skipped == 0 and report.added == 1
    stores.upload_to_file_search_store.assert_called_once()
    stores.documents.delete.assert_not_called()


def test_duplicate_with_changed_metadata_is_never_deleted(client):
    stores = client.file_search_stores
    local = article()
    first = [document(local, "a"), document(local, "b")]
    second = [first[0], document(article(body="other version"), "b")]
    stores.documents.list.side_effect = [pages(first), pages(second)]
    report = execute_sync(client, [local])
    assert not report.complete and report.cleanup_pending == 1
    stores.documents.delete.assert_not_called()


def test_managed_union_with_conflicting_types_is_blocked(client):
    stores = client.file_search_stores
    local = article()
    bad = document(local)
    bad.custom_metadata[0].numeric_value = 1
    stores.documents.list.return_value = pages([bad])
    report = execute_sync(client, [local])
    assert report.blocked and not report.complete
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


def test_repeated_inventory_token_aborts_before_planning(client):
    stores = client.file_search_stores
    pager = Mock(page=[], config={"page_token": "same"})
    stores.documents.list.return_value = pager
    report = execute_sync(client, [article()])
    assert report.error == "initial_inventory_failed"
    pager.next_page.assert_called_once()
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


@pytest.mark.parametrize("status", [ScrapeStatus.FAILED, ScrapeStatus.REUSED])
def test_ineligible_scrapes_cannot_create_a_store_or_upload_cached_chunks(
    client, status
):
    stores = client.file_search_stores
    stores.list.side_effect = [pages([], stores=True)]
    local = article()
    stale = LocalArticle(ScrapeOutcome(1, local.outcome.url, status), local.result)
    report = execute_sync(client, [stale])
    assert not report.complete and report.deferred == 1
    assert report.reused + report.failed_scrapes == 1
    stores.create.assert_not_called()
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()
