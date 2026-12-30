from dataclasses import replace

import pytest

from chunker import chunk_article
from metadata import NAMESPACE, build_metadata, parse_metadata
from scraper import ScrapeOutcome, ScrapeStatus
from sync import Action, LocalArticle, RemoteDocument, build_sync_plan


def local(i=1, text="original", **options):
    url = f"https://support.optisigns.com/hc/en-us/articles/{i}-title"
    source = f"# Title\n\nArticle URL: {url}\n\n## One\n\n{text}\n\n## Two\n\nEnd.\n"
    options.setdefault("strategy", "hierarchy")  # two small chunks for planner fixtures
    result = chunk_article(source, **options)
    return LocalArticle(ScrapeOutcome(i, url, ScrapeStatus.FRESH), result)


def inventory(article, prefix="doc"):
    return [
        RemoteDocument(
            f"{prefix}-{chunk.index}",
            "ACTIVE",
            build_metadata(article.result, chunk).as_strings(),
        )
        for chunk in article.result.chunks
    ]


def check(plan, action, uploads=(), cleanup=()):
    assert [d.action for d in plan.decisions] == [action]
    assert tuple(int(m.chunk_index) for m in plan.uploads) == uploads
    assert plan.cleanup_candidates == cleanup


def test_empty_store_and_string_metadata_round_trip():
    article = local()
    plan = build_sync_plan([article], [])
    check(plan, Action.ADD, (0, 1))
    for meta in plan.uploads:
        fields = meta.as_strings()
        assert set(fields) == {
            "namespace",
            "schema_version",
            "article_id",
            "index_fingerprint",
            "chunk_index",
            "chunk_count",
            "chunk_hash",
            "source_url",
        }
        assert all(isinstance(v, str) for v in fields.values())
        assert parse_metadata(list(fields.items())) == meta
        assert fields["chunk_count"] == "2"
        assert fields["source_url"] == article.outcome.url


def test_unchanged_rerun_uses_normalized_text_and_is_order_independent():
    docs = inventory(local(text="A\nB"))
    article = local(text="A\r\nB")
    plan = build_sync_plan([article], docs)
    check(plan, Action.SKIP)
    assert plan == build_sync_plan([article], reversed(docs))
    assert docs == inventory(local(text="A\nB"))


def test_update_keeps_old_version_until_replacement_is_complete_and_active():
    old, other = local(), local(2)
    changed = local(text="changed")
    before = inventory(old, "old")
    replacement = inventory(changed, "new")
    plan = build_sync_plan([other, changed], before + inventory(other, "other"))
    assert [d.action for d in plan.decisions] == [Action.UPDATE, Action.SKIP]
    assert [m.article_id for m in plan.uploads] == ["1", "1"]
    assert not plan.cleanup_candidates
    check(build_sync_plan([changed], before + replacement[:1]), Action.REPAIR, (1,))
    pending = replace(replacement[1], state="STATE_PENDING")
    check(build_sync_plan([changed], [*before, replacement[0], pending]), Action.WAIT)
    check(
        build_sync_plan([changed], before + replacement),
        Action.REPAIR,
        cleanup=("old-0", "old-1"),
    )
    check(build_sync_plan([changed], replacement), Action.SKIP)


def test_duplicate_does_not_mask_missing_index():
    article = local()
    first, second = inventory(article)
    duplicate = replace(first, name="extra")
    check(build_sync_plan([article], [first, duplicate]), Action.REPAIR, (1,))
    check(
        build_sync_plan([article], [duplicate, second, first]),
        Action.REPAIR,
        cleanup=("extra",),
    )


def test_failed_index_is_retried_and_only_cleaned_after_verification():
    article = local()
    first, second = inventory(article)
    failed = replace(second, state="FAILED", name="bad")
    check(build_sync_plan([article], [first, failed]), Action.REPAIR, (1,))
    check(
        build_sync_plan([article], [failed, first, second]),
        Action.REPAIR,
        cleanup=("bad",),
    )


def test_pending_with_a_gap_waits_without_reuploading():
    article = local()
    check(
        build_sync_plan([article], [replace(inventory(article)[0], state="PENDING")]),
        Action.WAIT,
    )


@pytest.mark.parametrize("status", [ScrapeStatus.REUSED, ScrapeStatus.FAILED])
def test_refresh_failure_never_plans_stale_content(status):
    article = local()
    stale = replace(article, outcome=replace(article.outcome, status=status))
    check(build_sync_plan([stale], []), Action.DEFER)
    check(build_sync_plan([stale], inventory(local(text="newer remote"))), Action.DEFER)


def test_missing_from_scrape_preserves_every_version():
    check(
        build_sync_plan([], inventory(local()) + inventory(local(text="new"), "new")),
        Action.PRESERVE,
    )


def test_foreign_records_are_ignored():
    docs = [
        RemoteDocument("a", "unknown", {"namespace": "other"}),
        RemoteDocument("b", "ACTIVE", None),
    ]
    plan = build_sync_plan([local()], docs)
    assert [d.action for d in plan.decisions] == [
        Action.IGNORE,
        Action.IGNORE,
        Action.ADD,
    ]
    assert not plan.cleanup_candidates


@pytest.mark.parametrize(
    "key,value",
    [
        ("schema_version", "2"),
        ("chunk_count", "0"),
        ("chunk_index", "2"),
        ("chunk_index", 1),
        ("chunk_index", "01"),
        ("chunk_hash", "wrong"),
        ("index_fingerprint", "bad"),
        ("source_url", "https://support.optisigns.com/hc/en-us/articles/11"),
        ("chunk_hash", "0" * 64),
        ("chunk_count", "3"),
    ],
)
def test_bad_metadata_blocks_even_when_active_set_is_complete(key, value):
    article = local()
    docs = inventory(article)
    bad = replace(
        docs[0], name="bad", custom_metadata={**docs[0].custom_metadata, key: value}
    )
    check(build_sync_plan([article], [bad, *docs]), Action.BLOCK)


def test_missing_or_duplicate_field_is_blocked_for_its_article_only():
    article = local()
    fields = inventory(article)[0].custom_metadata
    no_schema = {k: v for k, v in fields.items() if k != "schema_version"}
    duplicate = [*fields.items(), ("namespace", "other")]
    for raw in (no_schema, duplicate):
        plan = build_sync_plan(
            [article, local(2)], [RemoteDocument("x", "ACTIVE", raw)]
        )
        assert [d.action for d in plan.decisions] == [Action.BLOCK, Action.ADD]
        assert {m.article_id for m in plan.uploads} == {"2"}
        assert not plan.cleanup_candidates


def test_unattributable_managed_record_blocks_entire_run():
    bad = RemoteDocument("x", "ACTIVE", {"namespace": NAMESPACE})
    check(build_sync_plan([local(), local(2)], [bad]), Action.BLOCK)


def test_unknown_state_and_ambiguous_document_names_are_blocked():
    article = local()
    first, second = inventory(article)
    check(
        build_sync_plan([article], [replace(first, state="UNKNOWN"), second]),
        Action.BLOCK,
    )
    check(
        build_sync_plan([article], [first, replace(second, name=first.name)]),
        Action.BLOCK,
    )


def test_config_change_with_identical_rendered_chunks_still_updates():
    article = local()
    changed = local(max_words=448)
    assert changed.result.chunks == article.result.chunks
    check(build_sync_plan([changed], inventory(article)), Action.UPDATE, (0, 1))
    check(
        build_sync_plan([local(strategy="merged")], inventory(article)),
        Action.UPDATE,
        (0,),
    )


def test_invalid_local_set_cannot_authorize_cleanup():
    article = local()
    docs = inventory(local(text="old"))
    for result in [
        None,
        replace(article.result, chunks=article.result.chunks[::-1]),
        local(2).result,
    ]:
        check(build_sync_plan([replace(article, result=result)], docs), Action.BLOCK)


def test_provider_configuration_is_part_of_the_fingerprint(monkeypatch):
    from chunker import PROVIDER_CHUNKING

    original = local(strategy="merged")
    assert PROVIDER_CHUNKING == {"max_tokens_per_chunk": 512, "max_overlap_tokens": 0}
    monkeypatch.setitem(PROVIDER_CHUNKING, "max_overlap_tokens", 1)
    changed = local(strategy="merged")
    assert changed.result.chunks == original.result.chunks
    check(build_sync_plan([changed], inventory(original)), Action.UPDATE, (0,))


def test_fresh_outcome_with_stale_chunks_is_blocked():
    article = local()
    outcome = replace(article.outcome, sha256=local(text="new").result.source_sha256)
    check(
        build_sync_plan([LocalArticle(outcome, article.result)], inventory(article)),
        Action.BLOCK,
    )


@pytest.mark.parametrize("strategy", ["hierarchy", "merged"])
def test_oversized_protected_content_never_reaches_the_upload_plan(strategy):
    article = local(text="\n```\n" + "word " * 450 + "\n```", strategy=strategy)
    check(build_sync_plan([article], inventory(local())), Action.BLOCK)
