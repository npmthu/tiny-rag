import pytest

from chunker import MERGED_VERSION, InvalidArticle, chunk_article, chunk_file
from normalization import NORMALIZATION_VERSION


def article(body: str) -> str:
    return (
        "# Guide\n\nArticle URL: https://support.optisigns.com/hc/en-us/articles/123-guide\n\n"
        + body
    )


def test_preserves_hierarchy_and_protected_markdown():
    result = chunk_article(
        article(
            "## Setup\n\n### Step 1\n\n- First\n- Second\n\n```bash\nkeep  spacing\n```\n\n| A | B |\n| --- | --- |\n| x | y |"
        )
    )
    joined = "\n".join(chunk.text for chunk in result.chunks)
    assert "## Setup" in joined and "### Step 1" in joined
    assert "- First\n- Second" in joined
    assert "```bash\nkeep  spacing\n```" in joined
    assert "| x | y |" in joined
    assert all(c.word_count < 450 for c in result.chunks)


def test_splits_long_prose_and_repeats_required_context():
    body = "## Details\n\n" + " ".join(f"word{i}" for i in range(1000))
    result = chunk_article(article(body))
    assert len(result.chunks) > 2
    assert all(c.word_count < 450 for c in result.chunks)
    assert all(
        "# Guide" in c.text and "Article URL:" in c.text and "## Details" in c.text
        for c in result.chunks
    )
    assert (
        " ".join(" ".join(c.text.splitlines()[-1:]) for c in result.chunks).count(
            "word"
        )
        >= 1
    )


def test_oversized_protected_block_is_reported_and_kept():
    code = "```text\n" + "line\n" * 470 + "```"
    result = chunk_article(article("## Code\n\n" + code), strategy="hierarchy")
    assert len(result.oversized_blocks) == 1
    assert result.oversized_blocks[0].kind == "code"
    assert code in result.chunks[0].text
    assert result.chunks[0].word_count >= 450


@pytest.mark.parametrize(
    "source",
    ["", "No title\nArticle URL: https://support.optisigns.com/hc/en-us/articles/1"],
)
def test_rejects_invalid_article(source):
    with pytest.raises(InvalidArticle):
        chunk_article(source)


def test_merge_preserves_adjacent_headings_images_and_their_exact_order():
    body = (
        "## Gallery\n\n### Monthly ![chart](monthly.png)\n\n### Weekly\n\n"
        "![chart](weekly.png)\n\n## Steps\n\n1. Launch\n2. Save\n\n"
        "| A | B |\n| --- | --- |\n| x | y |\n"
    )
    original = article(body)
    result = chunk_article(original, strategy="merged")
    assert len(result.chunks) == 1
    assert result.chunks[0].text == original
    assert result.chunks[0].content == body
    assert len(chunk_article(original, strategy="hierarchy").chunks) > 1


def test_frozen_production_defaults(tmp_path):
    source = article("## Steps\n\n1. Start\n2. Save\n")
    path = tmp_path / "123.md"
    path.write_text(source, encoding="utf-8")
    assert NORMALIZATION_VERSION == "markdown-normalization-v2"
    assert MERGED_VERSION == "adjacent-sections-v1"
    result = chunk_article(source, strategy="merged")
    assert chunk_article(source) == chunk_file(path) == result
    assert (
        result.index_fingerprint
        == "932fc2d39f77c2565e78130ae67ec264bef3e1041df34f94c2743f1c396c8587"
    )


def test_merge_repeats_ancestors_and_keeps_a_complete_procedure_together():
    first = "### First\n\n" + "work " * 300 + "done\n\n"
    second = "### Second\n\n1. Connect\n2. Pair\n\n" + "complete " * 200 + "done\n"
    body = "## Parent\n\n" + first + second
    result = chunk_article(article(body), strategy="merged")
    assert len(result.chunks) == 2
    assert all("## Parent\n\n### " in c.text for c in result.chunks)
    assert second in result.chunks[1].text
    assert "".join(c.content for c in result.chunks) == body


def test_merge_keeps_fenced_code_together_and_ignores_fake_headings():
    code = "````md\n## Fake\n\n```\n\n[x](/articles/undefined)\n\n   x  \n````\n"
    body = "## Example\n\n" + "one " * 430 + "done\n\n" + code
    result = chunk_article(article(body), strategy="merged")
    assert any(code in c.text for c in result.chunks)
    assert "".join(c.content for c in result.chunks) == body
    assert all(c.word_count < 450 for c in result.chunks)


@pytest.mark.parametrize(
    "block,kind",
    [
        ("```\n" + "word\n" * 450 + "```", "code"),
        ("| name |\n| --- |\n" + "| row |\n" * 160, "table"),
        ("1. Item\n" * 250, "list"),
    ],
)
def test_oversized_protected_blocks_withhold_the_entire_merged_article(block, kind):
    result = chunk_article(
        article("Intro\n\n## Details\n\n" + block), strategy="merged"
    )
    assert not result.chunks
    assert [b.kind for b in result.oversized_blocks] == [kind]


def test_merge_splits_oversized_plain_prose_losslessly():
    body = "## Details\n\n" + " ".join(f"word{i}" for i in range(1000)) + "\n"
    result = chunk_article(article(body), strategy="merged")
    assert "".join(c.content for c in result.chunks) == body
    assert all(0 < len(c.text.split()) <= 449 for c in result.chunks)
    assert all("## Details\n" in c.text for c in result.chunks)


def test_invalid_merge_fence():
    with pytest.raises(InvalidArticle):
        chunk_article(article("~~~sh\ncommand\n"), strategy="merged")
