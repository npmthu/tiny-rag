"""End-to-end CLI tests using in-memory Zendesk pages and a mocked Gemini SDK."""

import json
from unittest.mock import MagicMock

import httpx
import pytest
from google.genai import types
from google.genai.pagers import Pager

import main
from gemini_store import STORE_LABEL

STORE = "fileSearchStores/pilot"
URL = "https://support.optisigns.com/hc/en-us/articles/"


def article(number):
    return {
        "id": number,
        "html_url": URL + str(number),
        "title": f"Guide {number}",
        "body": "<p>Follow these steps.</p>",
    }


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("API_KEY", "synthetic-secret")
    records = [article(i) for i in range(1, 36)]

    def zendesk(request):
        if request.url.path.endswith("/articles.json"):
            assert request.url.params["per_page"] == "30"
            return httpx.Response(200, json={"articles": records, "next_page": None})
        number = int(request.url.path.split("/")[-1].split(".")[0])
        return httpx.Response(200, json={"article": records[number - 1]})

    http = httpx.Client
    monkeypatch.setattr(
        main.httpx,
        "Client",
        lambda **kwargs: http(transport=httpx.MockTransport(zendesk)),
    )
    sdk = MagicMock()
    monkeypatch.setattr(main, "make_client", lambda key: sdk)
    stores = sdk.__enter__.return_value.file_search_stores
    remote = []
    dedicated = types.FileSearchStore(name=STORE, display_name=STORE_LABEL)
    stores.list.side_effect = lambda config: Pager(
        "file_search_stores",
        None,
        types.ListFileSearchStoresResponse(file_search_stores=[dedicated]),
        config,
    )

    def inventory(*, parent, config):
        assert parent == STORE and config["page_size"] == 20

        def page(config):
            offset = int(config.get("page_token") or 0)
            end = offset + config["page_size"]
            return types.ListDocumentsResponse(
                documents=remote[offset:end],
                next_page_token=str(end) if end < len(remote) else None,
            )

        return Pager("documents", page, page(config), config)

    def upload(*, file_search_store_name, file, config):
        assert file_search_store_name == STORE
        assert config.mime_type == "text/markdown"
        assert len(config.custom_metadata) == 8
        assert config.chunking_config.white_space_config == types.WhiteSpaceConfig(
            max_tokens_per_chunk=512, max_overlap_tokens=0
        )
        assert b"Article URL: " in file.read()
        name = f"{STORE}/documents/doc-{len(remote)}"
        remote.append(
            types.Document(
                name=name, state="STATE_ACTIVE", custom_metadata=config.custom_metadata
            )
        )
        return types.UploadToFileSearchStoreOperation(
            done=True, response={"document_name": name}
        )

    stores.documents.list.side_effect = inventory
    stores.upload_to_file_search_store.side_effect = upload
    return records, stores, remote


def test_limited_pilot_paginates_and_preserves_out_of_scope_documents(pilot):
    _, stores, remote = pilot
    assert main.main(["--article-id", "35"]) == 0
    stores.reset_mock()
    assert main.main(["--limit", "30"]) == 0
    report = json.loads(main.REPORT.read_text())
    assert report["articles_discovered"] == report["added"] == 30
    assert (
        report["files_indexed_this_run"]
        == report["estimated_embedded_chunks_this_run"]
        == 30
    )
    assert len(remote) == 31 and stores.documents.list.call_count == 2
    assert not (main.CACHE / "31.md").exists()
    stores.reset_mock()
    assert main.main(["--limit", "30"]) == 0
    assert json.loads(main.REPORT.read_text())["skipped"] == 30
    assert stores.documents.list.call_count == 1
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()
    stores.create.assert_not_called()


def test_single_preview_leaves_cache_and_store_untouched(pilot):
    _, stores, remote = pilot
    assert main.main(["--dry-run", "--article-id", "7"]) == 0
    report = json.loads(main.REPORT.read_text())
    assert report["fresh"] == report["planned_uploads"] == 1
    assert report["files_indexed_this_run"] == 0
    assert not main.CACHE.exists() and not remote
    stores.create.assert_not_called()
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


def test_protected_overflow_blocks_single_article(pilot):
    records, stores, remote = pilot
    assert main.main(["--article-id", "1"]) == 0
    original = list(remote)
    stores.reset_mock()
    records[0]["body"] = "<pre>" + "word " * 500 + "</pre>"
    assert main.main(["--article-id", "1"]) == 1
    report = json.loads(main.REPORT.read_text())
    assert report["blocked"] == 1
    assert report["application_chunks_generated"] == 0
    assert report["oversized_protected_blocks"] == 1
    assert remote == original
    stores.upload_to_file_search_store.assert_not_called()
    stores.documents.delete.assert_not_called()


def test_transport_error_is_sanitized_and_not_retried(pilot, capsys):
    _, stores, _ = pilot
    stores.upload_to_file_search_store.side_effect = httpx.ReadTimeout(
        "synthetic-secret request detail"
    )
    assert main.main(["--article-id", "1"]) == 1
    output = main.REPORT.read_text()
    assert "synthetic-secret" not in output + capsys.readouterr().out
    assert json.loads(output)["pending"] == 1
    stores.upload_to_file_search_store.assert_called_once()
    stores.documents.delete.assert_not_called()


def test_interrupted_multichunk_update_resumes_from_inventory(pilot):
    records, stores, remote = pilot
    args = ["--article-id", "1"]
    assert main.main(args) == 0
    old = remote[0]
    stores.reset_mock()
    records[0]["body"] = "<p>" + "step " * 700 + "</p>"
    upload = stores.upload_to_file_search_store.side_effect

    def interrupted(**kwargs):
        if len(remote) == 2:
            raise TimeoutError("missing acknowledgement")
        return upload(**kwargs)

    stores.upload_to_file_search_store.side_effect = interrupted
    assert main.main(args) == 1
    assert len(remote) == 2
    assert json.loads(main.REPORT.read_text())["files_indexed_this_run"] == 1
    stores.documents.delete.assert_not_called()
    stores.reset_mock()
    stores.upload_to_file_search_store.side_effect = upload

    def cleanup(*, name, config):
        assert name == old.name and config["force"]
        assert stores.documents.list.call_count == 2
        assert len(remote) == 3
        remote.remove(old)

    stores.documents.delete.side_effect = cleanup
    assert main.main(args) == 0
    report = json.loads(main.REPORT.read_text())
    assert (
        report["repaired"]
        == report["files_indexed_this_run"]
        == report["documents_deleted"]
        == 1
    )
    assert len(remote) == 2 and old not in remote
    stores.upload_to_file_search_store.assert_called_once()
    stores.documents.delete.assert_called_once()
